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
    plan_steps: list | None = None,
) -> ArbiterDecision:
    """Decide pass / loop / force_pass for one iteration.

    Rules (in order):
        1. iter_idx >= cap → force_pass (cap_exhausted)
        2. counterexamples > 0 → loop (ce_present)
        3. v148 (P1): empty plan AND critic clean → loop (false_clean)
        4. ce=0 AND diff within thresholds → pass (clean)
        5. ce=0 AND diff beyond thresholds AND iter_idx == 1 → loop (divergence)
        6. ce=0 AND iter_idx >= 2 → pass (divergence_accepted)
    """
    diff = score_diff(planner_score, critic_score)
    ce_count = len(counterexamples or [])

    if iter_idx >= cap:
        # v165: critic 在 cap 轮给出 clean (ce=0) 不应被强 force_pass —
        # planner 已经把 critic 说服了,送给 worker 的是干净的 plan。
        # 旧逻辑无视 critic 直接 force_pass,导致 task-2/task-3 类
        # case 被打上 force_pass 标签,下游误以为"plan 带病"。
        if ce_count == 0:
            return ArbiterDecision(
                verdict="pass",
                reason=f"cap_clean iter={iter_idx} critic_verified",
                iter_idx=iter_idx,
                score_diff_axes=diff,
                ce_count=0,
            )
        return ArbiterDecision(
            verdict="force_pass",
            reason=f"cap_exhausted iter={iter_idx} ce={ce_count}",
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

    # v148 (P1) — empty plan + critic clean = false clean.
    # 335 R3 RCA: planner R2/R3 returned plan:[] under critic attack
    # (摆烂 behaviour), critic on R4 evaluated a fresh non-empty plan
    # in isolation and returned clean. Worker received an empty
    # plan_block in the banner, fell back to reverse-engineering the
    # subtask description, and broke the very req critic was guarding
    # against. Now an explicit empty plan_steps=[] can never resolve
    # as clean — must loop back to force the planner to produce real
    # steps.  plan_steps=None (caller didn't pass) preserves legacy
    # behaviour and skips this guard for backward compatibility.
    if plan_steps is not None and len(plan_steps) == 0 and iter_idx < cap:
        return ArbiterDecision(
            verdict="loop",
            reason=f"empty_plan iter={iter_idx} (false_clean guard)",
            iter_idx=iter_idx,
            score_diff_axes=diff,
            ce_count=0,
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


def _loads_with_repair(js: str) -> tuple[Any, str | None]:
    """json.loads with json_repair fallback (v119.17).

    Returns (parsed, error).  error is None on success (possibly after
    repair); otherwise describes the decode failure.  Round 166 v126 T6
    data showed qwen3.5-plus routinely emits JSON with missing commas,
    trailing text, or unquoted keys — json_repair handles most of these
    heuristically and lets the adversarial loop proceed with critic
    actually running instead of always falling back to force_pass.
    """
    try:
        return json.loads(js), None
    except json.JSONDecodeError as e:
        try:
            import json_repair
        except ImportError:
            return None, f"json_decode_error: {e} (json_repair unavailable)"
        try:
            repaired = json_repair.loads(js)
            if repaired in (None, "", [], {}):
                return None, f"json_decode_error: {e} (repair empty)"
            return repaired, None
        except Exception as re_exc:
            return None, f"json_decode_error: {e} (repair also failed: {re_exc})"


def parse_planner_output(raw: str) -> ParseResult:
    """Parse planner LLM output into dict with required fields.

    v119.18 schema-tolerant:
        Missing/wrong-type fields are filled with defaults rather than
        rejected.  Round 167 RCA showed qwen3.5-plus often returns valid
        JSON syntax (json_repair-recovered) but with the ``mitigations``
        field absent — old strict mode flagged this as ``missing_field:
        mitigations``,  retried once,  failed again,  fell back to
        force_pass for every subtask.  Schema-tolerant parse keeps the
        critic in the loop with whatever the planner produced — even a
        partial plan is enough material for the red team to attack.

    Defaults:
        plan         = []           (no steps proposed)
        mitigations  = {}           (no risk mitigations declared)
        self_score   = 0/0/0/0      (zero on all axes, lets arbiter use
                                     critic_score uncontested)
        brainstorm   = ""           (already optional)
        spec         = ""           (already optional)

    The only ok=False outcome: the LLM produced no JSON at all (or a
    non-object root).  In that case retry/force_pass still applies.
    """
    js = _extract_json(raw)
    if js is None:
        return ParseResult(ok=False, error="json_not_found")
    parsed, err = _loads_with_repair(js)
    if err is not None:
        return ParseResult(ok=False, error=err)
    if not isinstance(parsed, dict):
        return ParseResult(ok=False, error="not_object")
    # v119.18 — schema-tolerant: fill defaults instead of reject.
    if not isinstance(parsed.get("plan"), list):
        parsed["plan"] = []
    if not isinstance(parsed.get("mitigations"), dict):
        parsed["mitigations"] = {}
    parsed["self_score"] = _normalize_score_dict(parsed.get("self_score"))
    parsed.setdefault("brainstorm", "")
    parsed.setdefault("spec", "")
    return ParseResult(ok=True, data=parsed)


def parse_critic_output(raw: str) -> ParseResult:
    """Parse critic LLM output into dict with required fields.

    v119.18 schema-tolerant:
        Missing fields filled with defaults — empty CE list, zero
        critic_score, "pass" verdict (means critic found no attack).
        This keeps the arbiter in the loop instead of force_pass.
    """
    js = _extract_json(raw)
    if js is None:
        return ParseResult(ok=False, error="json_not_found")
    parsed, err = _loads_with_repair(js)
    if err is not None:
        return ParseResult(ok=False, error=err)
    if not isinstance(parsed, dict):
        return ParseResult(ok=False, error="not_object")
    # v119.18 — schema-tolerant defaults
    parsed.setdefault("counterexamples", [])
    parsed.setdefault("verdict", "pass")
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
