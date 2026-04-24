# -*- coding: utf-8 -*-
"""v126 Plan-Critique arbiter decision logic.

Pure-Python decision module. Given per-iteration planner output (plan +
self_score) and critic output (counterexamples + critic_score), decides
whether to pass the plan, loop (let planner revise), or force_pass at cap.

No LLM calls, no I/O. Caller (_plan_critique.py) handles persistence
and loop orchestration.
"""
from __future__ import annotations

from dataclasses import dataclass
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
