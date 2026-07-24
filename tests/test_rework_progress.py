"""Tests for the rework-round progress transition helper.

Fix rounds went silent between the consensus tail (``consensus_r5_5``)
and the merge step; ``_rework_stage_progress`` supplies the
``(phase, message)`` pairs for the two previously missing transitions.
These tests pin the phase tags to the existing vocabulary (frontend
phase→stage mapping only knows established values) and the message
shape shown in ExecutionProgress.
"""

import pytest

from orchestration.container_orchestrator import _rework_stage_progress

# Phase tags already emitted elsewhere in container_orchestrator /
# sse_bridge — the helper must never introduce a new enum value.
_KNOWN_PHASES = {
    "init", "planning", "executing", "merging", "acceptance",
    "uploading", "fix_round", "round_start", "completed", "failed",
}


def test_roundtable_stage_uses_existing_planning_phase():
    phase, message = _rework_stage_progress(2, "roundtable", count=3)
    assert phase == "planning"
    assert phase in _KNOWN_PHASES
    assert message == "[Round 2] 返工圆桌讨论中(3 项待修复)..."


def test_board_stage_uses_existing_executing_phase():
    phase, message = _rework_stage_progress(3, "board", count=7)
    assert phase == "executing"
    assert phase in _KNOWN_PHASES
    assert message == "[Round 3] 修复任务执行中(7 项反馈)..."


def test_board_stage_count_defaults_to_zero():
    phase, message = _rework_stage_progress(2, "board")
    assert phase == "executing"
    assert "(0 项反馈)" in message


def test_unknown_stage_raises_value_error():
    with pytest.raises(ValueError):
        _rework_stage_progress(2, "acceptance")
