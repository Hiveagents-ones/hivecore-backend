# -*- coding: utf-8 -*-
"""v126 passed_reqs_snapshot builder.

Consumed by plan-critique as red-team attack targets. Entries include
validation hints (endpoint / files / selectors) when available in the
acceptance per_requirement result.
"""
from __future__ import annotations

from typing import Any


_HINT_KEYS = ("endpoint", "files", "selectors", "curl", "test_commands")


def _normalize_score(raw: Any) -> float:
    try:
        s = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if s > 1.0:
        s = s / 100.0
    return max(0.0, min(1.0, s))


def build_passed_reqs_snapshot(acceptance_result: dict | None) -> list[dict]:
    """Build list of passed req entries from acceptance output.

    Each entry:
        {
            "req_id": "req-478-001",
            "score": 0.95,
            "passed": True,
            "reason": "short explanation",
            "hints": {
                "endpoint": "/api/tasks",     # if present
                "files": [...],               # if present
                "selectors": [...],           # if present
            }
        }

    Malformed per_requirement rows (non-dict values, missing fields) are
    silently skipped. Score > 1.0 normalized to 0-1 (acceptance LLMs
    occasionally return 0-100 scale).
    """
    if not isinstance(acceptance_result, dict):
        return []
    per_req = acceptance_result.get("per_requirement", {}) or {}
    if not isinstance(per_req, dict):
        return []

    out: list[dict] = []
    for req_id, rdata in per_req.items():
        if not isinstance(rdata, dict):
            continue
        if not rdata.get("passed", False):
            continue
        score = _normalize_score(rdata.get("score", 0))
        hints = {k: rdata[k] for k in _HINT_KEYS if k in rdata}
        out.append({
            "req_id": str(req_id),
            "score": score,
            "passed": True,
            "reason": str(rdata.get("reason", ""))[:200],
            "hints": hints,
        })
    return out
