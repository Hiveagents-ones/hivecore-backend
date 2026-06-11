# -*- coding: utf-8 -*-
"""PostgreSQL + pgvector vector store implementation.

This module provides a vector store implementation using PostgreSQL with the
pgvector extension. It's designed for multi-tenant, multi-worker environments
where centralized vector storage is required.

Example:
    >>> store = PgVectorStore(
    ...     connection_string="postgresql://user:pass@host:5432/db",
    ...     collection_name="agent_knowledge_abc123",
    ...     dimensions=1536,
    ... )
    >>> await store.add(documents)
    >>> results = await store.search(query_embedding, limit=5)
"""
import json
import logging
import uuid
from typing import Any, Literal, TYPE_CHECKING

from .._reader import Document
from ._store_base import VDBStoreBase
from .._document import DocMetadata
from ...types import Embedding

if TYPE_CHECKING:
    import asyncpg

logger = logging.getLogger(__name__)


class PgVectorStore(VDBStoreBase):
    """PostgreSQL + pgvector vector store implementation.

    This store uses PostgreSQL with the pgvector extension for vector similarity
    search. Each agent has its own collection (identified by collection_name),
    allowing for efficient multi-tenant isolation.

    The store uses a single table ``knowledge_embeddings`` with the following schema:
        - id: UUID primary key
        - collection_name: VARCHAR(100) - identifies the agent's knowledge base
        - doc_id: VARCHAR(200) - document identifier
        - chunk_id: VARCHAR(100) - chunk identifier within document
        - content: TEXT - original text content
        - embedding: vector(dimensions) - the embedding vector
        - metadata: JSONB - additional metadata
        - created_at: TIMESTAMP
        - updated_at: TIMESTAMP

    Attributes:
        connection_string: PostgreSQL connection string.
        collection_name: Name of the collection (typically agent's runtime_id).
        dimensions: Dimension of embedding vectors (default 1536 for OpenAI).
        distance: Distance metric for similarity search.
    """

    # SQL statements
    _CREATE_EXTENSION_SQL = "CREATE EXTENSION IF NOT EXISTS vector"

    _CREATE_TABLE_SQL = """
    CREATE TABLE IF NOT EXISTS knowledge_embeddings (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        collection_name VARCHAR(100) NOT NULL,
        doc_id VARCHAR(200) NOT NULL,
        chunk_id VARCHAR(100) NOT NULL,
        content TEXT NOT NULL,
        embedding vector({dimensions}) NOT NULL,
        metadata JSONB DEFAULT '{{}}',
        tenant_id BIGINT DEFAULT NULL,
        created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
        updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
        UNIQUE (collection_name, doc_id, chunk_id)
    )
    """

    _CREATE_HNSW_INDEX_SQL = """
    CREATE INDEX IF NOT EXISTS idx_embeddings_hnsw_{safe_collection}
    ON knowledge_embeddings
    USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 64)
    WHERE collection_name = '{collection_name}'
    """

    _CREATE_COLLECTION_INDEX_SQL = """
    CREATE INDEX IF NOT EXISTS idx_embeddings_collection
    ON knowledge_embeddings (collection_name)
    """

    _UPSERT_SQL = """
    INSERT INTO knowledge_embeddings
    (id, collection_name, doc_id, chunk_id, content, embedding, metadata, tenant_id, updated_at)
    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, NOW())
    ON CONFLICT (collection_name, doc_id, chunk_id)
    DO UPDATE SET
        content = EXCLUDED.content,
        embedding = EXCLUDED.embedding,
        metadata = EXCLUDED.metadata,
        tenant_id = EXCLUDED.tenant_id,
        updated_at = NOW()
    """

    _SEARCH_SQL_COSINE = """
    SELECT
        doc_id, chunk_id, content, embedding, metadata,
        1 - (embedding <=> $1::vector) AS score
    FROM knowledge_embeddings
    WHERE collection_name = $2
    {score_filter}
    ORDER BY embedding <=> $1::vector
    LIMIT $3
    """

    _SEARCH_SQL_L2 = """
    SELECT
        doc_id, chunk_id, content, embedding, metadata,
        -1 * (embedding <-> $1::vector) AS score
    FROM knowledge_embeddings
    WHERE collection_name = $2
    {score_filter}
    ORDER BY embedding <-> $1::vector
    LIMIT $3
    """

    _SEARCH_SQL_INNER = """
    SELECT
        doc_id, chunk_id, content, embedding, metadata,
        embedding <#> $1::vector AS score
    FROM knowledge_embeddings
    WHERE collection_name = $2
    {score_filter}
    ORDER BY embedding <#> $1::vector DESC
    LIMIT $3
    """

    _DELETE_COLLECTION_SQL = """
    DELETE FROM knowledge_embeddings WHERE collection_name = $1
    """

    _DELETE_DOCUMENT_SQL = """
    DELETE FROM knowledge_embeddings
    WHERE collection_name = $1 AND doc_id = $2
    """

    _COUNT_SQL = """
    SELECT COUNT(*) FROM knowledge_embeddings WHERE collection_name = $1
    """

    def __init__(
        self,
        connection_string: str,
        collection_name: str,
        dimensions: int = 1536,
        distance: Literal["cosine", "l2", "inner_product"] = "cosine",
        pool_min_size: int = 1,
        pool_max_size: int = 10,
        tenant_id: str | None = None,
    ) -> None:
        """Initialize the PgVector store.

        Args:
            connection_string (`str`):
                PostgreSQL connection string, e.g.,
                "postgresql://user:pass@host:5432/vector_db"
            collection_name (`str`):
                Name of the collection. Each agent should have a unique
                collection name (typically the agent's runtime_agent_id).
            dimensions (`int`, default 1536):
                Dimension of the embedding vectors. Default is 1536 for
                OpenAI's text-embedding-ada-002.
            distance (`Literal["cosine", "l2", "inner_product"]`, default "cosine"):
                Distance metric for similarity search.
                - "cosine": Cosine similarity (1 - cosine_distance)
                - "l2": Euclidean distance (negated for scoring)
                - "inner_product": Inner product similarity
            pool_min_size (`int`, default 1):
                Minimum number of connections in the pool.
            pool_max_size (`int`, default 10):
                Maximum number of connections in the pool.
            tenant_id (`str | None`, default None):
                Tenant ID for Row Level Security isolation. When set,
                all operations will be restricted to this tenant's data.
                This is enforced at the database level via RLS policies.
        """
        self.connection_string = connection_string
        self.collection_name = collection_name
        self.dimensions = dimensions
        self.distance = distance
        self.pool_min_size = pool_min_size
        self.pool_max_size = pool_max_size
        self.tenant_id = tenant_id

        self._pool: "asyncpg.Pool | None" = None
        self._initialized = False

    async def _get_pool(self) -> "asyncpg.Pool":
        """Get or create the connection pool.

        Returns:
            asyncpg.Pool: The connection pool.
        """
        if self._pool is None:
            try:
                import asyncpg
            except ImportError as e:
                raise ImportError(
                    "asyncpg is not installed. Please install it with "
                    "`pip install asyncpg`.",
                ) from e

            # Register vector type codec
            async def _init_connection(conn: asyncpg.Connection) -> None:
                # Register pgvector type
                await conn.execute("SELECT 1")  # Ensure connection is ready

            self._pool = await asyncpg.create_pool(
                self.connection_string,
                min_size=self.pool_min_size,
                max_size=self.pool_max_size,
                init=_init_connection,
            )

        return self._pool

    async def _set_tenant_context(self, conn: "asyncpg.Connection") -> None:
        """Set tenant context for Row Level Security.

        This sets the PostgreSQL session variable 'app.current_tenant' which
        is used by RLS policies to enforce tenant isolation. All subsequent
        queries on this connection will be restricted to the tenant's data.

        Args:
            conn: Database connection to set context on.
        """
        if self.tenant_id:
            await conn.execute(
                "SELECT set_config('app.current_tenant', $1, false)",
                self.tenant_id,
            )

    async def _ensure_schema(self) -> None:
        """Ensure the database schema exists (table, indexes)."""
        if self._initialized:
            return

        pool = await self._get_pool()
        async with pool.acquire() as conn:
            # Create extension
            await conn.execute(self._CREATE_EXTENSION_SQL)

            # Create table
            create_table_sql = self._CREATE_TABLE_SQL.format(
                dimensions=self.dimensions,
            )
            await conn.execute(create_table_sql)

            # Create collection index
            await conn.execute(self._CREATE_COLLECTION_INDEX_SQL)

            # Create HNSW index for this collection (partial index)
            safe_collection = self.collection_name.replace("-", "_").replace(".", "_")
            hnsw_sql = self._CREATE_HNSW_INDEX_SQL.format(
                safe_collection=safe_collection,
                collection_name=self.collection_name,
            )
            try:
                await conn.execute(hnsw_sql)
            except Exception as e:
                # Index creation might fail if it already exists with different params
                logger.warning(f"Failed to create HNSW index: {e}")

        self._initialized = True
        logger.info(f"PgVectorStore schema initialized for collection: {self.collection_name}")

    async def add(self, documents: list[Document], **kwargs: Any) -> None:
        """Add documents to the vector store.

        Args:
            documents (`list[Document]`):
                List of documents to add. Each document should have:
                - embedding: The vector embedding
                - metadata: DocMetadata with doc_id, chunk_id, content
        """
        await self._ensure_schema()

        pool = await self._get_pool()
        async with pool.acquire() as conn:
            # Set tenant context for RLS
            await self._set_tenant_context(conn)

            # Prepare batch insert
            records = []
            for doc in documents:
                meta = doc.metadata
                record = (
                    uuid.uuid4(),  # id
                    self.collection_name,
                    meta.doc_id,
                    meta.chunk_id,
                    meta.content,
                    self._format_vector(doc.embedding),
                    json.dumps(self._metadata_to_dict(meta), ensure_ascii=False),
                    self.tenant_id,  # tenant_id for RLS isolation
                )
                records.append(record)

            # Execute batch upsert
            await conn.executemany(self._UPSERT_SQL, records)

        logger.info(
            f"Added {len(documents)} documents to collection: {self.collection_name}"
        )

    async def search(
        self,
        query_embedding: Embedding,
        limit: int,
        score_threshold: float | None = None,
        **kwargs: Any,
    ) -> list[Document]:
        """Search for similar documents.

        Args:
            query_embedding (`Embedding`):
                The query vector embedding.
            limit (`int`):
                Maximum number of results to return.
            score_threshold (`float | None`, optional):
                Minimum score threshold. Documents below this score are filtered.

        Returns:
            list[Document]: List of similar documents with scores.
        """
        await self._ensure_schema()

        # Select SQL based on distance metric
        if self.distance == "cosine":
            sql_template = self._SEARCH_SQL_COSINE
        elif self.distance == "l2":
            sql_template = self._SEARCH_SQL_L2
        else:
            sql_template = self._SEARCH_SQL_INNER

        # Add score filter if threshold is provided
        if score_threshold is not None:
            score_filter = f"AND 1 - (embedding <=> $1::vector) >= {score_threshold}"
        else:
            score_filter = ""

        sql = sql_template.format(score_filter=score_filter)

        pool = await self._get_pool()
        async with pool.acquire() as conn:
            # Set tenant context for RLS
            await self._set_tenant_context(conn)

            rows = await conn.fetch(
                sql,
                self._format_vector(query_embedding),
                self.collection_name,
                limit,
            )

        results = []
        for row in rows:
            metadata_dict = json.loads(row["metadata"]) if row["metadata"] else {}
            # Ensure required fields are present
            metadata_dict.setdefault("doc_id", row["doc_id"])
            metadata_dict.setdefault("chunk_id", row["chunk_id"])
            metadata_dict.setdefault("content", row["content"])
            metadata_dict.setdefault("total_chunks", 1)

            doc = Document(
                embedding=self._parse_vector(row["embedding"]),
                score=float(row["score"]),
                metadata=DocMetadata(**metadata_dict),
            )
            results.append(doc)

        return results

    async def delete(self, *args: Any, **kwargs: Any) -> None:
        """Delete documents from the store.

        Supports two modes:
        1. Delete entire collection: delete()
        2. Delete specific document: delete(doc_id="xxx")

        Args:
            doc_id (`str`, optional): Specific document ID to delete.
        """
        await self._ensure_schema()

        doc_id = kwargs.get("doc_id")
        pool = await self._get_pool()

        async with pool.acquire() as conn:
            # Set tenant context for RLS
            await self._set_tenant_context(conn)

            if doc_id:
                # Delete specific document
                await conn.execute(
                    self._DELETE_DOCUMENT_SQL,
                    self.collection_name,
                    doc_id,
                )
                logger.info(
                    f"Deleted document {doc_id} from collection: {self.collection_name}"
                )
            else:
                # Delete entire collection
                await conn.execute(
                    self._DELETE_COLLECTION_SQL,
                    self.collection_name,
                )
                logger.info(f"Deleted entire collection: {self.collection_name}")

    async def delete_collection(self) -> None:
        """Delete all documents in this collection.

        This is a convenience method that calls delete() without arguments.
        """
        await self.delete()

    async def count(self) -> int:
        """Count documents in the collection.

        Returns:
            int: Number of documents in the collection.
        """
        await self._ensure_schema()

        pool = await self._get_pool()
        async with pool.acquire() as conn:
            # Set tenant context for RLS
            await self._set_tenant_context(conn)

            result = await conn.fetchval(self._COUNT_SQL, self.collection_name)
            return result or 0

    async def close(self) -> None:
        """Close the connection pool."""
        if self._pool:
            await self._pool.close()
            self._pool = None
            self._initialized = False

    def _format_vector(self, embedding: Embedding) -> str:
        """Format embedding as pgvector string.

        Args:
            embedding: The embedding vector (list of floats).

        Returns:
            str: Vector string in format "[0.1, 0.2, ...]"
        """
        if isinstance(embedding, str):
            return embedding
        return "[" + ",".join(str(x) for x in embedding) + "]"

    def _parse_vector(self, vector_str: Any) -> list[float]:
        """Parse pgvector string to list of floats.

        Args:
            vector_str: Vector string or already parsed list.

        Returns:
            list[float]: The embedding vector.
        """
        if isinstance(vector_str, list):
            return vector_str
        if isinstance(vector_str, str):
            # Remove brackets and split
            clean = vector_str.strip("[]")
            return [float(x) for x in clean.split(",")]
        return list(vector_str)

    def _metadata_to_dict(self, metadata: DocMetadata) -> dict[str, Any]:
        """Convert DocMetadata to dictionary.

        Args:
            metadata: The document metadata.

        Returns:
            dict: Metadata as dictionary.
        """
        # Handle content - extract text if it's a TextBlock
        content = metadata.content
        if hasattr(content, "text"):
            content = content.text
        elif not isinstance(content, str):
            content = str(content)

        result = {
            "doc_id": str(metadata.doc_id),
            "chunk_id": str(metadata.chunk_id),
            "content": content,
        }

        # Add optional fields if present (use getattr with default to avoid
        # KeyError from DictMixin's __getattr__)
        for field in ("title", "url", "source"):
            try:
                value = getattr(metadata, field, None)
                if value:
                    result[field] = value
            except (KeyError, AttributeError):
                pass

        return result

    def get_client(self) -> "asyncpg.Pool | None":
        """Get the underlying connection pool.

        Returns:
            asyncpg.Pool | None: The connection pool, or None if not initialized.
        """
        return self._pool
