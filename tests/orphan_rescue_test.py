# -*- coding: utf-8 -*-
"""v103 #5: orphan rescue must not iterate over non-list subtasks."""
from unittest.mock import MagicMock


def _collect_warnings_from_iter_subtasks(new_sts):
    """Minimal reproduction of the orphan rescue subtask iteration.

    Simulates lines 10815-10826 of container_orchestrator.py with the
    v103 type-guard prepended.  Returns the list of warning messages
    emitted.  Behaviour contract:
      - list  → normal path, 0 warnings, entries yielded as dicts
      - str   → 1 warning for the whole container, 0 per-char noise
      - dict  → 1 warning (not iterable as list of entries)
      - None  → treated as empty, 0 warnings
    """
    warnings: list[str] = []

    # v103 fix: top-level type guard.  Without it, a str new_sts
    # would iterate character-by-character and produce N warnings.
    if not isinstance(new_sts, list):
        warnings.append(
            f"Orphan rescue: plan_data.subtasks is "
            f"{type(new_sts).__name__}, skip"
        )
        return warnings, []

    yielded = []
    for st in new_sts:
        if not isinstance(st, dict):
            warnings.append(
                f"Orphan rescue skip non-dict subtask entry: {str(st)[:120]!r}"
            )
            continue
        yielded.append(st)
    return warnings, yielded


def test_orphan_rescue_str_does_not_iterate_per_char():
    """A 1953-char str subtasks field must yield 1 warning, not 1953."""
    bogus = "x" * 1953
    warnings, yielded = _collect_warnings_from_iter_subtasks(bogus)
    assert len(warnings) == 1, (
        f"expected 1 type-guard warning, got {len(warnings)} — "
        "this means the loop iterated per character"
    )
    assert "str" in warnings[0].lower()
    assert yielded == []


def test_orphan_rescue_list_of_dicts_passes_through():
    data = [
        {"id": "st-1", "description": "foo"},
        {"id": "st-2", "description": "bar"},
    ]
    warnings, yielded = _collect_warnings_from_iter_subtasks(data)
    assert warnings == []
    assert yielded == data


def test_orphan_rescue_list_with_bare_string_skips_one():
    """Pre-existing guard still catches a bare string INSIDE a list."""
    data = [{"id": "st-1"}, "stray-string", {"id": "st-2"}]
    warnings, yielded = _collect_warnings_from_iter_subtasks(data)
    assert len(warnings) == 1
    assert "stray-string" in warnings[0]
    assert len(yielded) == 2


def test_orphan_rescue_none_is_treated_as_empty():
    """LLM returning null/None must not crash."""
    warnings, yielded = _collect_warnings_from_iter_subtasks(None)
    assert len(warnings) == 1
    assert "NoneType" in warnings[0]
    assert yielded == []


def test_production_code_has_type_guard():
    """
    Inspect container_orchestrator.py source for the v103 guard at
    the orphan-rescue merge site.  This test fails until the guard
    is added.  It anchors on the unique line immediately preceding
    the merge point (line 10809-ish: `new_sts = plan_data.get(...)`)
    then searches forward for the isinstance(new_sts, list) check.
    """
    import re
    path = (
        "/Users/prayer/yiju/backend/orchestration/"
        "container_orchestrator.py"
    )
    with open(path, encoding="utf-8") as f:
        source = f.read()
    # Find the anchor
    anchor = 'new_sts = plan_data.get("subtasks", [])'
    idx = source.find(anchor)
    assert idx >= 0, f"anchor not found: {anchor!r}"
    window = source[idx: idx + 800]
    # Guard must appear within 800 chars (before the for-loop)
    guard_re = re.compile(r"isinstance\(\s*new_sts\s*,\s*list\s*\)")
    assert guard_re.search(window), (
        "v103 guard `isinstance(new_sts, list)` not found within "
        "800 chars after assignment — orphan rescue still iterates "
        "str char-by-char"
    )
