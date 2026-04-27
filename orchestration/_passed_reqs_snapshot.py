# -*- coding: utf-8 -*-
"""v126 passed_reqs_snapshot builder.

Consumed by plan-critique as red-team attack targets. Entries
expose ``file`` as a top-level field so the critic prompt can
render it as visible evidence anchor (file:line is what the critic
needs to formulate concrete counterexamples) instead of burying it
inside opaque ``hints`` dict repr.

P1 (2026-04-27): added top-level ``file`` field. Acceptance
``per_requirement`` already populates ``rdata['file']`` (see
_acceptance.py:2074-2080); we surface it without needing extra
acceptance-side changes.
"""
from __future__ import annotations

from typing import Any


_HINT_KEYS = ("file", "endpoint", "files", "selectors", "curl", "test_commands")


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

    Each entry::

        {
            "req_id": "req-478-001",
            "score": 0.95,
            "passed": True,
            "reason": "short explanation",
            "file": "src/Foo.tsx",         # convenience: top-level
            "hints": {                     # also kept inside hints
                "file": "src/Foo.tsx",
                "endpoint": "/api/tasks",  # if present
                ...
            }
        }

    Malformed per_requirement rows (non-dict values, missing fields)
    are silently skipped. Score > 1.0 normalized to 0-1 (acceptance
    LLMs occasionally return 0-100 scale).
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
        entry = {
            "req_id": str(req_id),
            "score": score,
            "passed": True,
            "reason": str(rdata.get("reason", ""))[:200],
            "hints": hints,
        }
        # Top-level file convenience — only when actually present,
        # so the critic prompt renderer can do `if e.get('file')`
        # cleanly without polluting reqs that have no anchor.
        if "file" in rdata and rdata["file"]:
            entry["file"] = str(rdata["file"])
        out.append(entry)
    return out
