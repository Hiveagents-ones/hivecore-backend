# backend/execution/services/skill_embedding.py
"""Skill profile embedding service (Phase B Track C, Section 4.4).

Sync-first API to avoid the async/sync boundary inside the synchronous
dedup pipeline (DRF view → composer.skill_dedup → here). Writes go
through PgVectorStore (async) wrapped in a daemon thread (mirrors
agent_embedding.trigger_embed_agent). Reads use raw psycopg2 SQL
against ``knowledge_embeddings`` to avoid async overhead on the dedup
hot path.

Per Phase B D6: embedding input text is ``name + description_short``
ONLY. Do NOT include hivecore_type / for_templates / tags in the text
(V3 finding 2: same-tag skills wrongly cluster).
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
from typing import Any

import psycopg2
import requests

logger = logging.getLogger(__name__)

# Collection name (single string of truth)
SKILL_PROFILE_COLLECTION = "__skill_profiles__"


def _get_embedding_endpoint() -> tuple[str, str, str]:
    """Returns (base_url, api_key, model). Reuses agent_embedding's config loader."""
    from execution.services.agent_embedding import _get_embedding_config
    c = _get_embedding_config()
    return c['base_url'].rstrip('/'), c['api_key'], c['model']


def build_skill_embedding_text(name: str, description_short: str) -> str:
    """Phase B D6: name + description_short ONLY."""
    return f"{name}\n{description_short}"


def embed_query_text_sync(*, name: str, description_short: str) -> list[float]:
    """Synchronous embedding of a single skill metadata text."""
    base, key, model = _get_embedding_endpoint()
    text = build_skill_embedding_text(name, description_short)
    r = requests.post(
        f"{base}/embeddings",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": model, "input": text},
        timeout=10,
    )
    r.raise_for_status()
    return r.json()["data"][0]["embedding"]


def search_similar_skills_sync(
    *,
    query_embedding: list[float],
    candidate_doc_ids: list[str],
    limit: int = 5,
    score_threshold: float = 0.55,
) -> list[dict[str, Any]]:
    """Synchronous cosine search against knowledge_embeddings.

    Filters to the candidate_doc_ids set (from categorical pre-filter) so
    we don't waste cosine on skills already ruled out by hivecore_type or
    for_templates mismatch.

    Returns:
        List of {'doc_id': str, 'score': float} sorted descending by score.
    """
    if not candidate_doc_ids:
        return []
    vector_url = os.environ['VECTOR_DATABASE_URL']
    sql = """
        SELECT doc_id,
               1 - (embedding <=> %s::vector) AS cosine
        FROM knowledge_embeddings
        WHERE collection_name = %s
          AND doc_id = ANY(%s)
          AND (1 - (embedding <=> %s::vector)) >= %s
        ORDER BY embedding <=> %s::vector
        LIMIT %s
    """
    vec_str = '[' + ','.join(str(x) for x in query_embedding) + ']'
    with psycopg2.connect(vector_url) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, [
                vec_str, SKILL_PROFILE_COLLECTION, candidate_doc_ids,
                vec_str, score_threshold,
                vec_str, limit,
            ])
            rows = cur.fetchall()
    return [{'doc_id': r[0], 'score': float(r[1])} for r in rows]


async def _store_skill_embedding_async(
    *, doc_id: str, content: str, embedding: list[float],
) -> None:
    from agentscope.rag._store._pgvector_store import PgVectorStore
    from agentscope.rag._document import DocMetadata, Document

    vector_url = os.environ['VECTOR_DATABASE_URL']
    store = PgVectorStore(
        connection_string=vector_url,
        collection_name=SKILL_PROFILE_COLLECTION,
        dimensions=len(embedding),
        distance="cosine",
    )
    try:
        doc = Document(
            embedding=embedding,
            metadata=DocMetadata(
                doc_id=doc_id,
                chunk_id='profile',
                content=content,
                total_chunks=1,
            ),
        )
        await store.add([doc])
    finally:
        await store.close()


def trigger_embed_skill(skill) -> None:
    """Fire-and-forget background embedding of a SkillRelease.

    Mirrors agent_embedding.trigger_embed_agent. Failures are logged
    but do not propagate — the next batch reembed_skills run will heal
    missing rows.
    """
    def _run() -> None:
        try:
            vec = embed_query_text_sync(
                name=skill.name,
                description_short=skill.description_short or skill.description[:500],
            )
            doc_id = f"{skill.name}@{skill.version}"
            asyncio.run(_store_skill_embedding_async(
                doc_id=doc_id,
                content=build_skill_embedding_text(
                    skill.name, skill.description_short or skill.description[:500],
                ),
                embedding=vec,
            ))
            logger.info('[skill-embedding] stored %s', doc_id)
        except Exception as e:
            logger.warning(
                '[skill-embedding] background embed failed for %s: %s',
                skill.name, e,
            )

    t = threading.Thread(target=_run, daemon=True)
    t.start()
