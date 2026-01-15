# -*- coding: utf-8 -*-
"""Agent loader service for Celery workers.

This module provides the AgentLoader service that:
1. Loads Agent configurations from the database
2. Builds knowledge bases on first execution (lazy initialization)
3. Creates lightweight Agent instances for task execution

The key design principle is that Agent instances are stateless and created
on-demand. Knowledge bases are stored in pgvector and queried as needed.
"""
import asyncio
import logging
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.utils import timezone

if TYPE_CHECKING:
    from api.models import Agent

logger = logging.getLogger(__name__)


class AgentLoader:
    """Agent loader for Celery workers.

    This service loads Agent configurations from the database and creates
    lightweight Agent instances for task execution. Knowledge bases are
    built lazily on first execution and stored in pgvector.

    Attributes:
        vector_connection: PostgreSQL connection string for pgvector.
        llm: LLM model instance for agent inference.
    """

    def __init__(
        self,
        vector_connection: str | None = None,
        llm: Any | None = None,
    ) -> None:
        """Initialize the agent loader.

        Args:
            vector_connection: PostgreSQL connection string for pgvector.
                If not provided, uses settings.VECTOR_DATABASE_URL.
            llm: LLM model instance. If not provided, will be initialized
                when needed.
        """
        self.vector_connection = vector_connection or getattr(
            settings, 'VECTOR_DATABASE_URL', None
        )
        self._llm = llm

    @property
    def llm(self) -> Any:
        """Get or initialize the LLM model."""
        if self._llm is None:
            from agentscope.scripts._llm_utils import initialize_llm
            self._llm, _ = initialize_llm("auto")
        return self._llm

    def load_agent(self, agent: "Agent") -> dict[str, Any]:
        """Load an Agent and return its configuration for execution.

        This method:
        1. Checks if the agent's knowledge base needs initialization
        2. Builds the knowledge base if needed (for Metaso agents)
        3. Returns agent configuration dict for use in execution

        Args:
            agent: Django Agent model instance.

        Returns:
            Dict with agent configuration including:
            - agent_id: Unique identifier
            - name: Display name
            - system_prompt: Agent's system prompt
            - skills: List of skills
            - domains: List of domains
            - knowledge_collection: Collection name in pgvector
            - knowledge_initialized: Whether KB is ready
        """
        from api.models import Agent

        # For Metaso agents, check if knowledge base needs initialization
        if agent.source_type == Agent.SourceType.METASO:
            if not agent.knowledge_initialized:
                logger.info(f"Building knowledge base for agent {agent.id}: {agent.name}")
                self._build_knowledge_base(agent)

        # Return agent configuration
        profile = agent.profile_json or {}
        return {
            "agent_id": agent.runtime_agent_id or str(agent.id),
            "db_agent_id": agent.id,
            "name": agent.name,
            "source_type": agent.source_type,
            "system_prompt": profile.get("system_prompt", ""),
            "skills": agent.skills or [],
            "domains": agent.domains or [],
            "knowledge_collection": agent.knowledge_collection,
            "knowledge_initialized": agent.knowledge_initialized,
            "profile": profile,
        }

    def load_agents_for_project(self, project_id: int) -> list[dict[str, Any]]:
        """Load all agents for a project.

        Args:
            project_id: Project ID.

        Returns:
            List of agent configuration dicts.
        """
        from api.models import Project

        project = Project.objects.get(id=project_id)
        team_members = project.team_members.select_related('agent').all()

        agents = []
        for member in team_members:
            agent_config = self.load_agent(member.agent)
            agent_config["role"] = member.role
            agent_config["team_member_id"] = member.id
            agents.append(agent_config)

        return agents

    def _build_knowledge_base(self, agent: "Agent") -> None:
        """Build knowledge base for a Metaso agent.

        This method:
        1. Calls Metaso search API with the agent's search_query
        2. Embeds the search results
        3. Stores embeddings in pgvector

        Args:
            agent: Django Agent model instance with source_type='metaso'.
        """
        profile = agent.profile_json or {}
        search_query = profile.get("search_query", "")

        if not search_query:
            logger.warning(
                f"Agent {agent.id} has no search_query, skipping knowledge base build"
            )
            # Mark as initialized anyway to avoid repeated attempts
            agent.knowledge_initialized = True
            agent.knowledge_initialized_at = timezone.now()
            agent.save(update_fields=["knowledge_initialized", "knowledge_initialized_at"])
            return

        if not self.vector_connection:
            logger.warning(
                f"No vector_connection configured, skipping knowledge base build for agent {agent.id}"
            )
            return

        logger.info(f"Building knowledge base for agent {agent.id}: query={search_query}")

        try:
            # 1. Call Metaso search
            docs = self._search_metaso(search_query)

            if not docs:
                logger.warning(f"No documents found for query: {search_query}")
                agent.knowledge_initialized = True
                agent.knowledge_initialized_at = timezone.now()
                agent.save(update_fields=["knowledge_initialized", "knowledge_initialized_at"])
                return

            # 2. Embed documents
            embeddings = self._embed_documents(docs)

            # 3. Store in pgvector
            asyncio.run(self._store_embeddings(agent, docs, embeddings))

            # 4. Update agent state
            agent.knowledge_initialized = True
            agent.knowledge_initialized_at = timezone.now()
            agent.save(update_fields=["knowledge_initialized", "knowledge_initialized_at"])

            logger.info(
                f"Knowledge base built for agent {agent.id}: {len(docs)} documents"
            )

        except Exception as e:
            logger.error(f"Failed to build knowledge base for agent {agent.id}: {e}")
            raise

    def _search_metaso(self, query: str, size: int = 5) -> list[dict[str, Any]]:
        """Search Metaso for relevant documents.

        Args:
            query: Search query string.
            size: Number of results to return.

        Returns:
            List of document dicts with 'doc_id', 'title', 'content', 'url'.
        """
        try:
            from agentscope.tools.metaso import metaso_search, metaso_read
        except ImportError:
            logger.warning("Metaso tools not available, using fallback")
            return []

        try:
            # Search
            resp = metaso_search(
                query,
                scope="webpage",
                size=size,
                include_summary=True,
            )

            docs = []
            hits = resp.metadata.get("hits", []) if resp.metadata else []

            for hit in hits:
                url = hit.get("url", "")
                doc_id = hit.get("id", url)
                title = hit.get("title", "")

                # Try to get full content
                content = hit.get("snippet", "")
                if url:
                    try:
                        full_content = metaso_read(url)
                        if full_content:
                            content = full_content
                    except Exception as e:
                        logger.debug(f"Failed to read URL {url}: {e}")

                docs.append({
                    "doc_id": doc_id,
                    "title": title,
                    "content": content,
                    "url": url,
                })

            return docs

        except Exception as e:
            logger.error(f"Metaso search failed: {e}")
            return []

    def _embed_documents(self, docs: list[dict[str, Any]]) -> list[list[float]]:
        """Embed documents using the configured embedding model.

        Args:
            docs: List of document dicts with 'content' field.

        Returns:
            List of embedding vectors.
        """
        try:
            from agentscope.tools.metaso import _embed_texts
        except ImportError:
            logger.warning("Metaso embedding not available, using fallback")
            # Return zero vectors as fallback
            return [[0.0] * 1536 for _ in docs]

        try:
            texts = [doc.get("content", "") for doc in docs]
            return _embed_texts(texts)
        except Exception as e:
            logger.error(f"Embedding failed: {e}")
            return [[0.0] * 1536 for _ in docs]

    async def _store_embeddings(
        self,
        agent: "Agent",
        docs: list[dict[str, Any]],
        embeddings: list[list[float]],
    ) -> None:
        """Store embeddings in pgvector.

        Args:
            agent: Agent model instance.
            docs: List of document dicts.
            embeddings: List of embedding vectors.
        """
        from agentscope.rag._store import PgVectorStore
        from agentscope.rag._document import DocMetadata
        from agentscope.rag import Document

        # Get tenant_id for RLS isolation
        tenant_id = str(agent.tenant_id) if agent.tenant_id else None

        store = PgVectorStore(
            connection_string=self.vector_connection,
            collection_name=agent.knowledge_collection,
            dimensions=len(embeddings[0]) if embeddings and embeddings[0] else 1536,
            tenant_id=tenant_id,
        )

        documents = []
        for doc, embedding in zip(docs, embeddings):
            metadata = DocMetadata(
                doc_id=doc.get("doc_id", ""),
                chunk_id="0",  # Single chunk per document for now
                content=doc.get("content", ""),
                title=doc.get("title", ""),
                url=doc.get("url", ""),
            )
            documents.append(Document(embedding=embedding, metadata=metadata))

        await store.add(documents)
        await store.close()

    async def search_knowledge(
        self,
        agent: "Agent",
        query: str,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        """Search agent's knowledge base.

        Args:
            agent: Agent model instance.
            query: Search query.
            limit: Maximum results.

        Returns:
            List of relevant document dicts.
        """
        if not agent.knowledge_initialized or not self.vector_connection:
            return []

        from agentscope.rag._store import PgVectorStore

        # Embed query
        try:
            from agentscope.tools.metaso import _embed_texts
            query_embedding = _embed_texts([query])[0]
        except Exception as e:
            logger.error(f"Query embedding failed: {e}")
            return []

        # Get tenant_id for RLS isolation
        tenant_id = str(agent.tenant_id) if agent.tenant_id else None

        store = PgVectorStore(
            connection_string=self.vector_connection,
            collection_name=agent.knowledge_collection,
            tenant_id=tenant_id,
        )

        try:
            results = await store.search(query_embedding, limit=limit)
            return [
                {
                    "content": r.metadata.content,
                    "title": getattr(r.metadata, "title", ""),
                    "url": getattr(r.metadata, "url", ""),
                    "score": r.score,
                }
                for r in results
            ]
        finally:
            await store.close()


# Global loader instance (lazy initialization)
_agent_loader: AgentLoader | None = None


def get_agent_loader() -> AgentLoader:
    """Get the global AgentLoader instance.

    Returns:
        AgentLoader instance.
    """
    global _agent_loader
    if _agent_loader is None:
        _agent_loader = AgentLoader()
    return _agent_loader
