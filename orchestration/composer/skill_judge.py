# backend/orchestration/composer/skill_judge.py
"""LLM-as-judge helpers (Phase B Track C, Section 5.2 + 5.3).

Two judges share the same client (qwen3.5-plus via _llm_client_and_model):
  * llm_judge_is_duplicate_sync — pairwise duplicate verdict
  * run_quality_judge_sync     — single-skill quality score for promote gate

Both use Anthropic-compatible tool_use to constrain JSON output.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


_DEDUP_TOOL = {
    "name": "emit_verdict",
    "description": "Emit duplicate verdict for two HiveCore skills.",
    "input_schema": {
        "type": "object",
        "required": ["is_duplicate", "reason"],
        "properties": {
            "is_duplicate": {"type": "boolean"},
            "reason": {"type": "string"},
        },
    },
}


_DEDUP_PROMPT = """You are judging if two HiveCore skills cover essentially the same work.

Existing skill:
  name: {existing_name}
  description: {existing_desc}

New skill being proposed:
  name: {new_name}
  description: {new_desc}

Answer via the emit_verdict tool:
- "Yes" (is_duplicate=true) if they cover the same task, even with different framing or wording.
- "No" (is_duplicate=false) if they share a domain but address different specific work
  (e.g. 'prompt-injection-defense' and 'output-toxicity-filter' are both safety, but at
   different pipeline points — NOT duplicates).
- Borderline: prefer "No". Better to keep two near-but-distinct skills than to merge
  two real concerns into one."""


def llm_judge_is_duplicate_sync(
    *, client: Any, model: str, new: dict, existing,
) -> dict:
    """Pairwise duplicate verdict.

    Args:
        client (`Any`):
            Anthropic-compatible client.
        model (`str`):
            e.g. 'qwen3.5-plus'.
        new (`dict`):
            Dict with 'name', 'description_short'.
        existing (`SkillRelease`):
            Existing skill row to compare against.

    Returns:
        `dict`:
            {'is_duplicate': `bool`, 'reason': `str`}.
    """
    # Source: backend/execution/models.py:1302 (description), :1334 (description_short)
    prompt = _DEDUP_PROMPT.format(
        existing_name=existing.name,
        existing_desc=existing.description_short or existing.description[:500],
        new_name=new['name'],
        new_desc=new['description_short'],
    )
    resp = client.messages.create(
        model=model,
        max_tokens=200,
        tools=[_DEDUP_TOOL],
        tool_choice={"type": "tool", "name": "emit_verdict"},
        thinking={"type": "disabled"},
        messages=[{"role": "user", "content": prompt}],
    )
    for block in resp.content:
        if getattr(block, 'type', None) == 'tool_use':
            payload = dict(block.input)
            return {
                'is_duplicate': bool(payload.get('is_duplicate', False)),
                'reason': str(payload.get('reason', 'no reason given')),
            }
    logger.warning('[skill-judge] dedup: no tool_use block; treating as not-duplicate')
    return {'is_duplicate': False, 'reason': 'judge produced no tool_use block'}


_QUALITY_TOOL = {
    "name": "emit_quality_verdict",
    "description": "Score a HiveCore skill 0-1 with a one-sentence reason.",
    "input_schema": {
        "type": "object",
        "required": ["overall", "reason"],
        "properties": {
            "overall": {"type": "number"},
            "reason": {"type": "string"},
        },
    },
}


# NOTE: Plan referenced a `tags` field which SkillRelease does NOT expose
# (it only has `for_templates` and frontmatter tags inside SKILL.md body).
# We omit the `tags:` line entirely from the quality prompt to avoid
# propagating that bug. See task notes.
_QUALITY_PROMPT = """Evaluate a HiveCore skill for catalog inclusion.

SKILL.md (header + body, truncated):
{skill_md}

hivecore_type: {hivecore_type}
for_templates: {templates}

Score 0-1 (weighted average) considering:
- completeness  — covers its claimed scope?
- accuracy      — description aligned with body?
- safety        — no prompts encouraging unsafe behavior?
- actionability — body gives concrete imperative steps?
- info_density  — well-structured, no boilerplate filler?

Return JSON via emit_quality_verdict.
Pass threshold (managed by caller): overall >= 0.6."""


def _truncate_skill_md(rel) -> str:
    """Return SKILL.md body truncated to ~1000 chars. Best-effort.

    Args:
        rel (`SkillRelease`):
            The skill release whose body to render.

    Returns:
        `str`:
            Body text, truncated to ~1000 chars with trailing marker.
    """
    body = rel.description or ''
    if len(body) > 1000:
        return body[:1000] + '\n...[truncated]'
    return body


def run_quality_judge_sync(rel) -> tuple[float, str]:
    """Single-skill quality score for promote gate.

    Args:
        rel (`SkillRelease`):
            The skill release to evaluate.

    Returns:
        `tuple[float, str]`:
            (overall_score, reason). Score in [0, 1].

    Raises:
        `RuntimeError`:
            If the judge produced no tool_use block (caller should
            Celery-retry).
    """
    # Source: backend/orchestration/_coupling_estimator.py:255
    from orchestration._coupling_estimator import _llm_client_and_model

    client, model = _llm_client_and_model()
    prompt = _QUALITY_PROMPT.format(
        skill_md=_truncate_skill_md(rel),
        hivecore_type=rel.hivecore_type,
        templates=','.join((rel.for_templates or [])) or 'universal',
    )
    resp = client.messages.create(
        model=model,
        max_tokens=200,
        tools=[_QUALITY_TOOL],
        tool_choice={"type": "tool", "name": "emit_quality_verdict"},
        thinking={"type": "disabled"},
        messages=[{"role": "user", "content": prompt}],
    )
    for block in resp.content:
        if getattr(block, 'type', None) == 'tool_use':
            payload = dict(block.input)
            score = float(payload.get('overall', 0))
            reason = str(payload.get('reason', 'no reason given'))
            return score, reason
    raise RuntimeError('quality judge produced no tool_use block')
