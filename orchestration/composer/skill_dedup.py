# backend/orchestration/composer/skill_dedup.py
"""Phase B Track C dedup pipeline (Section 5.1).

Three-stage dedup gate:
  1. categorical pre-filter (zero-cost SQL — public pool, same hivecore_type,
     for_templates overlap)
  2. embedding cosine search via DashScope text-embedding-v4 (Section 4.6)
  3. LLM-as-judge final verdict on top-1 candidate (qwen3.5-plus)

Only invoked when is_public=True (private skills bypass dedup entirely).
"""
from __future__ import annotations

import logging
from typing import Any

from django.db.models import Q, QuerySet

# Source: backend/execution/models.py:1232-1255 (SkillRelease.Tier / HivecoreType)
from execution.models import SkillRelease

logger = logging.getLogger(__name__)


def candidate_skills_for_dedup(new_skill_metadata: dict) -> QuerySet:
    """Categorical pre-filter — returns SkillRelease queryset of candidates.

    Filters to:
      * is_public=True (public pool only — Phase B D3)
      * is_current=True
      * tier in (beta, production) — experimental skills cannot conflict
      * same hivecore_type
      * for_templates compatible (either side empty = universal, OR set overlap)

    Args:
        new_skill_metadata (`dict`):
            Dict with keys 'hivecore_type', 'for_templates'.

    Returns:
        `QuerySet`:
            QuerySet of `SkillRelease`.
    """
    qs = (
        SkillRelease.objects
        .filter(
            is_public=True,
            is_current=True,
            hivecore_type=new_skill_metadata['hivecore_type'],
        )
        .filter(tier__in=[
            SkillRelease.Tier.BETA,
            SkillRelease.Tier.PRODUCTION,
        ])
    )
    new_tpls = list(new_skill_metadata.get('for_templates') or [])
    if new_tpls:
        # for_templates is a JSONField; __overlap is not supported on JSONField.
        # Match either: existing is universal ([]) OR existing contains any of new_tpls.
        # Use OR-reduced __contains: jsonb @> [single-item-jsonb] checks inclusion.
        contains_q = Q(for_templates=[])
        for t in new_tpls:
            contains_q |= Q(for_templates__contains=[t])
        qs = qs.filter(contains_q)
    return qs


def check_duplicate_sync(
    *,
    new_skill_metadata: dict,
    judge_client: Any,
    judge_model: str,
) -> dict:
    """Run the three-stage dedup pipeline.

    Args:
        new_skill_metadata (`dict`):
            Dict with keys 'name', 'description_short', 'hivecore_type',
            'for_templates', 'hivecore_tier' (optional).
        judge_client (`Any`):
            Anthropic-compatible client (from `_llm_client_and_model()`).
        judge_model (`str`):
            Model name string.

    Returns:
        `dict`:
            With keys:
                is_duplicate (`bool`),
                similar_to (`SkillRelease | None`),
                cosine_similarity (`float`),
                judge_reason (`str`).
    """
    # Stage 1 — categorical pre-filter
    candidates = list(candidate_skills_for_dedup(new_skill_metadata))
    if not candidates:
        return {
            'is_duplicate': False,
            'similar_to': None,
            'cosine_similarity': 0.0,
            'judge_reason': 'no candidate after categorical pre-filter',
        }

    # Stage 2 — on-the-fly query embedding + cosine vs candidates
    # Source: backend/execution/services/skill_embedding.py:44, :58
    from execution.services.skill_embedding import (
        embed_query_text_sync,
        search_similar_skills_sync,
    )
    query_vec = embed_query_text_sync(
        name=new_skill_metadata['name'],
        description_short=new_skill_metadata['description_short'],
    )
    candidate_doc_ids = [f"{s.name}@{s.version}" for s in candidates]
    hits = search_similar_skills_sync(
        query_embedding=query_vec,
        candidate_doc_ids=candidate_doc_ids,
        limit=1,
        score_threshold=0.55,
    )
    if not hits:
        return {
            'is_duplicate': False,
            'similar_to': None,
            'cosine_similarity': 0.0,
            'judge_reason': 'embedding cosine below 0.55 threshold',
        }

    top = hits[0]
    doc_name, doc_version = top['doc_id'].rsplit('@', 1)
    try:
        similar_rel = SkillRelease.objects.get(name=doc_name, version=doc_version)
    except SkillRelease.DoesNotExist:
        logger.warning(
            '[skill-dedup] candidate %s missing from DB (stale embedding); ignoring',
            top['doc_id'],
        )
        return {
            'is_duplicate': False,
            'similar_to': None,
            'cosine_similarity': top['score'],
            'judge_reason': 'top candidate stale in vector store',
        }

    # Stage 3 — LLM-judge final verdict
    from orchestration.composer.skill_judge import llm_judge_is_duplicate_sync
    verdict = llm_judge_is_duplicate_sync(
        client=judge_client,
        model=judge_model,
        new=new_skill_metadata,
        existing=similar_rel,
    )
    return {
        'is_duplicate': verdict['is_duplicate'],
        'similar_to': similar_rel if verdict['is_duplicate'] else None,
        'cosine_similarity': top['score'],
        'judge_reason': verdict['reason'],
    }
