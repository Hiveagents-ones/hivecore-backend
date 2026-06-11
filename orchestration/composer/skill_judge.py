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


# ---------------------------------------------------------------------------
# Daily batch judge (Roadmap §3.3 G3 cold-start D4 / TODO(daily-judge) 升级)
# ---------------------------------------------------------------------------


_BATCH_TOOL = {
    "name": "emit_batch_verdict",
    "description": "Aggregate quality assessment over sampled outputs of one skill.",
    "input_schema": {
        "type": "object",
        "required": ["overall_score", "failure_modes"],
        "properties": {
            "overall_score": {
                "type": "number",
                "description": "0-1 score reflecting overall skill quality based on sampled outputs.",
            },
            "failure_modes": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Top 1-5 short descriptions of failure patterns observed (empty if all good).",
            },
        },
    },
}


_BATCH_PROMPT = """Evaluate the overall quality of a HiveCore skill based on
sampled outputs from real test scenarios.

Skill:
  name: {name}
  description: {description}
  hivecore_type: {hivecore_type}

{n} sampled output(s):
{samples}

Score 0.0-1.0 reflecting:
- coverage: do outputs address the scenarios well?
- consistency: are outputs stable across attempts?
- usefulness: would a user benefit?

List top failure modes (e.g. "outputs trail off mid-response", "wrong language",
"ignores expected_keywords"). Empty list if no failures observed.

Emit via emit_batch_verdict."""


def run_batch_judge_sync(*, skill_release, sample_outputs: list) -> dict:
    """Batch-evaluate a skill's quality over sampled outputs.

    Roadmap §3.3 G3 daily-judge: feeds SkillDailyMetric with
    ``llm_quality_score`` and ``common_failure_modes``.

    Args:
        skill_release (`SkillRelease`):
            The skill release to evaluate.
        sample_outputs (`list[dict]`):
            Sampled outputs in the shape
            ``[{'scenario_name': str, 'attempt_index': int, 'output': str}, ...]``.

    Returns:
        `dict` with keys ``overall_score`` (float 0-1) and
        ``failure_modes`` (list[str], may be empty). On total failure
        returns ``{'overall_score': None, 'failure_modes': []}`` so the
        caller can leave ``SkillDailyMetric.llm_quality_score`` NULL.
    """
    if not sample_outputs:
        return {'overall_score': None, 'failure_modes': []}

    from orchestration._coupling_estimator import _llm_client_and_model

    client, model = _llm_client_and_model()

    # Truncate each output to ~800 chars so the prompt stays bounded.
    rendered = []
    for i, s in enumerate(sample_outputs[:5]):
        out = (s.get('output') or '')[:800]
        rendered.append(
            f"--- sample {i + 1} (scenario={s.get('scenario_name', '?')}, "
            f"attempt={s.get('attempt_index', '?')}) ---\n{out}"
        )

    prompt = _BATCH_PROMPT.format(
        name=skill_release.name,
        description=(
            skill_release.description_short
            or (skill_release.description or '')[:500]
        ),
        hivecore_type=skill_release.hivecore_type,
        n=len(rendered),
        samples='\n\n'.join(rendered),
    )

    try:
        resp = client.messages.create(
            model=model,
            max_tokens=500,
            tools=[_BATCH_TOOL],
            tool_choice={"type": "tool", "name": "emit_batch_verdict"},
            thinking={"type": "disabled"},
            messages=[{"role": "user", "content": prompt}],
        )
    except Exception as exc:  # noqa: BLE001 — keep daily task running
        logger.warning(
            '[batch-judge] LLM call failed for %s: %s',
            skill_release.name, exc,
        )
        return {'overall_score': None, 'failure_modes': []}

    for block in resp.content:
        if getattr(block, 'type', None) == 'tool_use':
            payload = dict(block.input)
            score = payload.get('overall_score')
            modes = payload.get('failure_modes') or []
            return {
                'overall_score': (
                    float(score) if isinstance(score, (int, float)) else None
                ),
                'failure_modes': [
                    str(m) for m in modes if isinstance(m, (str, int, float))
                ][:5],
            }
    return {'overall_score': None, 'failure_modes': []}
