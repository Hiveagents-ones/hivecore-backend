# -*- coding: utf-8 -*-
"""v126 regression playbook — short list of historical break patterns.

Each entry: a one-line description of a change pattern that previously
broke already-passed requirements. Fed to critic's prompt so attack
generation has prior-art guidance.

Patterns extracted from:
    - v112/v114/v115/v116 round post-mortems
    - v125 project 478 R6-R7 regression observations
    - v125 project 335 R1-R4 execute observations

Keep short: 5-10 entries, each ≤300 chars, single-line. Prompt size
discipline.
"""
from __future__ import annotations

import os


DEFAULT_PLAYBOOK: list[str] = [
    "pattern-gantt-rewrite: replacing FullCalendar/Gantt drag handler with dnd-kit removes eventDrop callback — any passed req verifying 拖拽任务排期 with mouse will fail because the target selector no longer fires",
    "pattern-tiptap-strip: removing TipTap ProseMirror editor in favor of plain <textarea> breaks passed reqs relying on bold/italic/link formatting — the DOM structure under .editor-content disappears",
    "pattern-dnd-library-swap: swapping dnd-kit for react-beautiful-dnd (or reverse) preserves visual drag but changes onDragEnd payload shape — any passed req that depends on drop metadata (item id, source/target index) breaks silently",
    "pattern-framework-switch: switching backend framework (Fastify→Express→NestJS) mid-round rewrites request/response parsing, breaking any passed req whose acceptance curl expects specific header/body conventions",
    "pattern-port-reassignment: renaming MY_SERVICE_PORT or hardcoding a new port in restart script leaves earlier passed curl-based reqs pointing at dead port 3001/3000",
    "pattern-api-response-reshape: changing REST response from `{data: [...]}` to `[...]` (or reverse) passes type-check but breaks frontend fetch; any passed req whose selector depends on rendered list is at risk",
    "pattern-shared-contract-overwrite: non-owner agent rewriting shared/contracts/api_spec.json changes endpoint list; passed reqs whose consumer reads the old spec may fail to find expected paths",
    "pattern-startup-manifest-drift: editing startup_manifest.json `start` command (changing flags / cwd / node binary) breaks supervisor-started services even if code is correct — passed reqs verifying 健康检查 go red",
    "pattern-auth-middleware-reorder: inserting new auth middleware before existing routes causes 401 on previously public endpoints (health, static, status) — any passed req that hits those breaks",
    "pattern-database-schema-migration: dropping or renaming columns used by passed req queries; ORM silently returns nulls or 500s depending on driver",
]


def load_playbook(override_path: str | None = None) -> list[str]:
    """Load playbook from override file if present, else DEFAULT_PLAYBOOK.

    Override file format: one pattern per line, blank lines ignored,
    lines starting with # are comments.

    Args:
        override_path (`str | None`, optional):
            Path to an override file. If the file exists and is non-empty,
            its contents replace DEFAULT_PLAYBOOK.

    Returns:
        `list[str]`:
            List of playbook pattern strings.
    """
    if override_path and os.path.isfile(override_path):
        try:
            with open(override_path, encoding="utf-8") as f:
                lines = [
                    l.strip() for l in f
                    if l.strip() and not l.strip().startswith("#")
                ]
            if lines:
                return lines
        except Exception:
            pass
    return list(DEFAULT_PLAYBOOK)
