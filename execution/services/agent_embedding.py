# -*- coding: utf-8 -*-
"""Agent Profile Embedding Service.

Generates and stores vector embeddings for Agent profiles, enabling
semantic similarity search for agent recommendation and matching.

Uses SiliconFlow embedding API (OpenAI-compatible) and PgVectorStore
for storage with collection ``__agent_profiles__``.
"""
import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

# Collection name for agent profile embeddings (fixed)
AGENT_PROFILE_COLLECTION = "__agent_profiles__"

# Default embedding dimensions (matches DashScope text-embedding-v4 default)
DEFAULT_EMBEDDING_DIMENSIONS = 2048


def _get_embedding_config() -> dict[str, str]:
    """Get embedding configuration (DB-first, env fallback).

    Lookup precedence: ``LLMConfig`` row for ``agent_embedding`` →
    ``DASHSCOPE_*`` env vars.

    Phase B (2026-05-17): default switched from SiliconFlow
    ``BAAI/bge-large-zh-v1.5`` (1024d) to DashScope ``text-embedding-v4``
    (2048d qwen). The ``knowledge_embeddings`` table dimension is global,
    so this switch is atomic.

    Returns:
        `dict[str, str]`:
            Dict with keys: api_key, base_url, model.

    Raises:
        ValueError: If neither DB row nor env provides an api_key.
    """
    from agentscope.scripts._llm_config import get_embedding_config

    cfg = get_embedding_config()
    api_key = cfg.get("api_key") or os.getenv("API_KEY", "")
    if not api_key:
        raise ValueError(
            "Embedding api_key not configured. "
            "Set LLMConfig 'agent_embedding' or DASHSCOPE_API_KEY env."
        )
    base_url = cfg.get("base_url") or "https://dashscope.aliyuncs.com/compatible-mode/v1"
    model = (
        cfg.get("model")
        or os.getenv("DASHSCOPE_EMBED_MODEL")
        or "text-embedding-v4"
    )
    return {
        "api_key": api_key,
        "base_url": base_url,
        "model": model,
    }


def _get_vector_db_url() -> str:
    """Get the vector database connection URL.

    Returns:
        `str`: PostgreSQL connection string for pgvector.

    Raises:
        ValueError: If VECTOR_DATABASE_URL is not configured.
    """
    from django.conf import settings

    url = getattr(settings, "VECTOR_DATABASE_URL", "") or os.getenv("VECTOR_DATABASE_URL", "")
    if not url:
        raise ValueError(
            "VECTOR_DATABASE_URL not configured. "
            "Agent profile vector storage requires a pgvector database."
        )
    return url


def build_agent_profile_text(agent) -> str:
    """Build a single text string from an Agent's profile for embedding.

    Concatenates relevant agent fields into a unified text representation.

    Args:
        agent: Django Agent model instance.

    Returns:
        `str`: Concatenated profile text for embedding.
    """
    parts = []

    # Name
    if agent.name:
        parts.append(f"名称: {agent.name}")

    # Duty / role
    if agent.duty:
        parts.append(f"职责: {agent.duty}")

    # Tags / skills
    tags = agent.tags or []
    if tags:
        parts.append(f"技能: {', '.join(str(t) for t in tags)}")

    # Domains
    domains = agent.domains or []
    if domains:
        parts.append(f"领域: {', '.join(str(d) for d in domains)}")

    # Detail / description
    if agent.detail:
        parts.append(f"描述: {agent.detail}")

    # System prompt (from profile_json)
    system_prompt = (agent.profile_json or {}).get("system_prompt", "")
    if system_prompt:
        # Truncate long prompts to avoid token overflow
        parts.append(f"系统提示: {system_prompt[:500]}")

    # Accumulated knowledge from successful executions
    base_skills = getattr(agent, "base_skills_md", "") or ""
    if base_skills:
        parts.append(f"经验知识: {base_skills[:500]}")

    return "\n".join(parts)


def _embed_texts_sync(texts: list[str]) -> list[list[float]]:
    """Generate embeddings for a list of texts using SiliconFlow API.

    Synchronous version using requests for compatibility with Django.

    Args:
        texts (`list[str]`):
            List of text strings to embed.

    Returns:
        `list[list[float]]`:
            List of embedding vectors.
    """
    import requests as http_requests

    config = _get_embedding_config()
    url = config["base_url"].rstrip("/") + "/embeddings"
    headers = {
        "Authorization": f"Bearer {config['api_key']}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    payload = {
        "model": config["model"],
        "input": texts,
        "encoding_format": "float",
    }

    resp = http_requests.post(url, headers=headers, json=payload, timeout=5)
    resp.raise_for_status()
    data = resp.json()

    embeddings = []
    for item in sorted(data.get("data", []), key=lambda x: x.get("index", 0)):
        embeddings.append(item.get("embedding", []))

    return embeddings


async def embed_agent_profile(agent) -> list[float]:
    """Generate embedding for an agent's profile.

    Args:
        agent: Django Agent model instance.

    Returns:
        `list[float]`: Embedding vector.
    """
    profile_text = build_agent_profile_text(agent)
    if not profile_text.strip():
        logger.warning(f"[AgentEmbedding] Empty profile text for {agent.agent_no}")
        return []

    embeddings = _embed_texts_sync([profile_text])
    if embeddings:
        return embeddings[0]
    return []


async def embed_requirement_text(text: str) -> list[float]:
    """Generate embedding for a requirement/query text.

    Args:
        text (`str`):
            Requirement or query text.

    Returns:
        `list[float]`: Embedding vector.
    """
    if not text.strip():
        return []

    embeddings = _embed_texts_sync([text])
    if embeddings:
        return embeddings[0]
    return []


async def store_agent_embedding(agent, embedding: list[float]) -> None:
    """Store an agent's profile embedding in PgVectorStore.

    Args:
        agent: Django Agent model instance.
        embedding (`list[float]`): Embedding vector to store.
    """
    from agentscope.rag._store._pgvector_store import PgVectorStore
    from agentscope.rag._document import DocMetadata, Document

    vector_url = _get_vector_db_url()
    agent_key = agent.runtime_agent_id or agent.agent_no

    store = PgVectorStore(
        connection_string=vector_url,
        collection_name=AGENT_PROFILE_COLLECTION,
        dimensions=len(embedding),
        distance="cosine",
    )

    try:
        profile_text = build_agent_profile_text(agent)

        doc = Document(
            embedding=embedding,
            metadata=DocMetadata(
                doc_id=agent_key,
                chunk_id="profile",
                content=profile_text,
                total_chunks=1,
            ),
        )

        await store.add([doc])
        logger.info(
            f"[AgentEmbedding] Stored embedding for {agent.agent_no} "
            f"(dim={len(embedding)})"
        )
    finally:
        await store.close()


async def search_similar_agents(
    requirement_text: str,
    limit: int = 10,
    score_threshold: float = 0.0,
) -> list[dict[str, Any]]:
    """Search for agents most similar to a requirement text.

    Args:
        requirement_text (`str`):
            The requirement or query text to match against.
        limit (`int`, optional):
            Maximum number of results. Defaults to 10.
        score_threshold (`float`, optional):
            Minimum similarity score. Defaults to 0.0.

    Returns:
        `list[dict[str, Any]]`:
            List of dicts with keys: agent_id, score, content.
    """
    import asyncio

    query_embedding = await embed_requirement_text(requirement_text)
    if not query_embedding:
        return []

    from agentscope.rag._store._pgvector_store import PgVectorStore

    vector_url = _get_vector_db_url()

    store = PgVectorStore(
        connection_string=vector_url,
        collection_name=AGENT_PROFILE_COLLECTION,
        dimensions=len(query_embedding),
        distance="cosine",
    )

    try:
        # Wrap search with a 4-second timeout to prevent hanging
        results = await asyncio.wait_for(
            store.search(
                query_embedding=query_embedding,
                limit=limit,
                score_threshold=score_threshold if score_threshold > 0 else None,
            ),
            timeout=4.0,
        )

        return [
            {
                "agent_id": doc.metadata.doc_id,
                "score": doc.score or 0.0,
                "content": doc.metadata.content if hasattr(doc.metadata, "content") else "",
            }
            for doc in results
        ]
    except asyncio.TimeoutError:
        logger.warning("[AgentEmbedding] PgVectorStore search timed out (4s)")
        return []
    finally:
        try:
            await asyncio.wait_for(store.close(), timeout=2.0)
        except (asyncio.TimeoutError, Exception):
            pass


async def embed_and_store_agent(agent) -> bool:
    """Generate embedding for an agent and store it.

    Convenience function combining embed + store.

    Args:
        agent: Django Agent model instance.

    Returns:
        `bool`: True if successful.
    """
    try:
        embedding = await embed_agent_profile(agent)
        if not embedding:
            logger.warning(
                f"[AgentEmbedding] Empty embedding for {agent.agent_no}, skipping store"
            )
            return False

        await store_agent_embedding(agent, embedding)
        return True
    except Exception as e:
        logger.warning(f"[AgentEmbedding] Failed to embed+store {agent.agent_no}: {e}")
        return False


def trigger_embed_agent(agent) -> None:
    """Trigger embedding generation for an agent (fire-and-forget).

    Runs the async embedding in a background thread to avoid blocking
    the Django request/response cycle.

    Args:
        agent: Django Agent model instance.
    """
    import threading

    def _run():
        import asyncio

        try:
            asyncio.run(embed_and_store_agent(agent))
        except Exception as e:
            logger.warning(f"[AgentEmbedding] Background embed failed for {agent.agent_no}: {e}")

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    logger.info(f"[AgentEmbedding] Triggered background embedding for {agent.agent_no}")
