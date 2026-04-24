# -*- coding: utf-8 -*-
"""v126 Plan-Critique arbiter decision logic.

Pure-Python decision module. Given per-iteration planner output (plan +
self_score) and critic output (counterexamples + critic_score), decides
whether to pass the plan, loop (let planner revise), or force_pass at cap.

No LLM calls, no I/O. Caller (_plan_critique.py) handles persistence
and loop orchestration.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any


_AXES = ("completeness", "break_risk", "complexity", "test_coverage")

# Total-score diff threshold (sum across axes) for pass
_TOTAL_DIFF_THRESHOLD = 8  # sum of all axis diffs; above this = divergence

# Per-axis threshold overrides (break_risk stricter than others)
_BREAK_RISK_STRICT = 3


@dataclass
class ArbiterDecision:
    verdict: str       # "pass" | "loop" | "force_pass"
    reason: str        # short human-readable reason string
    iter_idx: int
    score_diff_axes: dict[str, int]
    ce_count: int


def score_diff(planner_score: dict, critic_score: dict) -> dict[str, int]:
    """Return per-axis |planner - critic|. Missing axes → 0."""
    out = {}
    for axis in _AXES:
        p = int(planner_score.get(axis, 0) or 0)
        c = int(critic_score.get(axis, 0) or 0)
        out[axis] = abs(p - c)
    return out


def arbitrate(
    iter_idx: int,
    planner_score: dict,
    critic_score: dict,
    counterexamples: list[dict],
    cap: int = 5,
) -> ArbiterDecision:
    """Decide pass / loop / force_pass for one iteration.

    Rules (in order):
        1. iter_idx >= cap → force_pass (cap_exhausted)
        2. counterexamples > 0 → loop (ce_present)
        3. ce=0 AND diff within thresholds → pass (clean)
        4. ce=0 AND diff beyond thresholds AND iter_idx == 1 → loop (divergence)
        5. ce=0 AND iter_idx >= 2 → pass (divergence_accepted)
    """
    diff = score_diff(planner_score, critic_score)
    ce_count = len(counterexamples or [])

    if iter_idx >= cap:
        return ArbiterDecision(
            verdict="force_pass",
            reason=f"cap_exhausted iter={iter_idx}",
            iter_idx=iter_idx,
            score_diff_axes=diff,
            ce_count=ce_count,
        )

    if ce_count > 0:
        return ArbiterDecision(
            verdict="loop",
            reason=f"ce_present n={ce_count}",
            iter_idx=iter_idx,
            score_diff_axes=diff,
            ce_count=ce_count,
        )

    total = sum(diff.values())
    strict_violated = diff.get("break_risk", 0) > _BREAK_RISK_STRICT
    within_threshold = total <= _TOTAL_DIFF_THRESHOLD and not strict_violated

    if within_threshold:
        return ArbiterDecision(
            verdict="pass",
            reason="clean no_ce_within_diff",
            iter_idx=iter_idx,
            score_diff_axes=diff,
            ce_count=0,
        )

    if iter_idx == 1:
        return ArbiterDecision(
            verdict="loop",
            reason="divergence no_ce_over_diff",
            iter_idx=iter_idx,
            score_diff_axes=diff,
            ce_count=0,
        )

    return ArbiterDecision(
        verdict="pass",
        reason="divergence_accepted after_one_revision",
        iter_idx=iter_idx,
        score_diff_axes=diff,
        ce_count=0,
    )


# ---------------------------------------------------------------------------
# JSON output parsers (T2)
# ---------------------------------------------------------------------------

@dataclass
class ParseResult:
    ok: bool
    data: dict = field(default_factory=dict)
    error: str = ""


_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*\n(\{.*?\})\s*\n```", re.DOTALL)


def _extract_json(raw: str) -> str | None:
    """Extract JSON from text, preferring fenced blocks, else first {...}."""
    if not raw:
        return None
    m = _JSON_BLOCK_RE.search(raw)
    if m:
        return m.group(1)
    # Fallback: greedy match of first outermost { ... }
    first = raw.find("{")
    last = raw.rfind("}")
    if first != -1 and last != -1 and last > first:
        return raw[first:last + 1]
    return None


def _clamp_score_axis(v: Any) -> int:
    try:
        iv = int(v)
    except (TypeError, ValueError):
        iv = 0
    return max(0, min(10, iv))


def _normalize_score_dict(d: Any) -> dict[str, int]:
    if not isinstance(d, dict):
        return {a: 0 for a in _AXES}
    return {a: _clamp_score_axis(d.get(a, 0)) for a in _AXES}


def parse_planner_output(raw: str) -> ParseResult:
    """Parse planner LLM output into dict with required fields.

    Required keys: plan (list), mitigations (dict), self_score (4-axis dict).
    Optional keys: brainstorm (str), spec (str).
    Score values clamped to 0-10. Missing required keys → ok=False.
    """
    js = _extract_json(raw)
    if js is None:
        return ParseResult(ok=False, error="json_not_found")
    try:
        parsed = json.loads(js)
    except json.JSONDecodeError as e:
        return ParseResult(ok=False, error=f"json_decode_error: {e}")
    if not isinstance(parsed, dict):
        return ParseResult(ok=False, error="not_object")
    for required in ("plan", "mitigations", "self_score"):
        if required not in parsed:
            return ParseResult(ok=False, error=f"missing_field: {required}")
    if not isinstance(parsed.get("plan"), list):
        return ParseResult(ok=False, error="plan_not_list")
    if not isinstance(parsed.get("mitigations"), dict):
        return ParseResult(ok=False, error="mitigations_not_dict")
    parsed["self_score"] = _normalize_score_dict(parsed.get("self_score"))
    parsed.setdefault("brainstorm", "")
    parsed.setdefault("spec", "")
    return ParseResult(ok=True, data=parsed)


def parse_critic_output(raw: str) -> ParseResult:
    """Parse critic LLM output into dict with required fields.

    Required keys: counterexamples (list), critic_score (4-axis dict),
    verdict (str). Malformed CE entries dropped; score clamped.
    """
    js = _extract_json(raw)
    if js is None:
        return ParseResult(ok=False, error="json_not_found")
    try:
        parsed = json.loads(js)
    except json.JSONDecodeError as e:
        return ParseResult(ok=False, error=f"json_decode_error: {e}")
    if not isinstance(parsed, dict):
        return ParseResult(ok=False, error="not_object")
    for required in ("counterexamples", "critic_score", "verdict"):
        if required not in parsed:
            return ParseResult(ok=False, error=f"missing_field: {required}")
    # Sanitize counterexamples
    raw_ces = parsed.get("counterexamples") or []
    clean_ces = []
    if isinstance(raw_ces, list):
        for entry in raw_ces:
            if not isinstance(entry, dict):
                continue
            if not entry.get("target_req") or not entry.get("evidence"):
                continue
            clean_ces.append(entry)
    parsed["counterexamples"] = clean_ces
    parsed["critic_score"] = _normalize_score_dict(parsed.get("critic_score"))
    return ParseResult(ok=True, data=parsed)
