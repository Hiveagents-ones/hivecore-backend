"""v126 T7: orchestrator wires plan-critique into subtask dispatch (R2+ only)."""
import pytest
from unittest.mock import AsyncMock, MagicMock, patch


@pytest.mark.asyncio
async def test_r1_skips_plan_critique():
    """_incremental_round=False → subtask dispatch does NOT call run_adversarial_loop."""
    from orchestration import container_orchestrator
    # We only care about the flag gate; patch run_adversarial_loop to detect call
    with patch.object(
        container_orchestrator, "_run_plan_critique_for_subtask",
        new=AsyncMock(return_value=None),
    ) as mock_loop:
        config = {"_incremental_round": False}
        from orchestration.container_orchestrator import (
            _should_run_plan_critique,
        )
        assert _should_run_plan_critique(config, subtask={"task_id": "x"}) is False
    # Mock was never called because flag is False
    assert mock_loop.await_count == 0


def test_r2_plus_triggers_plan_critique():
    from orchestration.container_orchestrator import _should_run_plan_critique
    assert _should_run_plan_critique(
        {"_incremental_round": True},
        subtask={"task_id": "task-1"},
    ) is True


def test_task_description_tagged_with_plan_critique_marker_on_r2():
    """After plan-critique pass, task description gets prefixed with [PLAN_CRITIQUE_PASSED]."""
    from orchestration.container_orchestrator import _inject_plan_critique_result
    original = "原 subtask 描述"
    adversarial_result = MagicMock()
    adversarial_result.verdict = "pass"
    adversarial_result.iterations = 2
    adversarial_result.final_plan = {
        "plan": [{"file": "x.js"}],
        "mitigations": {"req-A": "wrapper"},
    }
    tagged = _inject_plan_critique_result(original, adversarial_result)
    assert "[PLAN_CRITIQUE_PASSED]" in tagged
    assert "原 subtask 描述" in tagged
    assert "wrapper" in tagged  # mitigations surfaced to agent for adherence


def test_force_pass_annotates_task_description():
    from orchestration.container_orchestrator import _inject_plan_critique_result
    original = "x"
    ar = MagicMock()
    ar.verdict = "force_pass"
    ar.iterations = 5
    ar.final_plan = {"plan": [], "mitigations": {}}
    ar.root_cause = {"failure_mode": "cap_exhausted",
                     "unresolved_counterexamples": [
                         {"target_req": "r1", "evidence": "..."}
                     ]}
    tagged = _inject_plan_critique_result(original, ar)
    assert "[PLAN_CRITIQUE_FORCE_PASS]" in tagged
    assert "r1" in tagged  # unresolved CEs surfaced as warning


def test_append_rules_recap_skips_plan_critique_synthetic_tasks():
    """Plan-critique synthetic tasks must bypass rules recap to preserve
    the 'return only JSON' contract."""
    from orchestration.container_orchestrator import _append_rules_recap
    synthetic = {
        "task_id": "plan-critique/agent-1/123",
        "description": "PLANNER_PROMPT_BODY",
        "metadata": {"plan_critique_plan_only": "true"},
    }
    result = _append_rules_recap(synthetic)
    # Description must be unchanged — no rules recap appended
    assert result["description"] == "PLANNER_PROMPT_BODY"


def test_append_rules_recap_still_runs_for_normal_tasks():
    """Non-synthetic tasks must still receive the rules recap."""
    from orchestration.container_orchestrator import _append_rules_recap
    normal = {
        "task_id": "task-1",
        "description": "Do X",
        "metadata": {},
    }
    result = _append_rules_recap(normal)
    # Description should be longer than original (recap appended)
    assert len(result["description"]) > len("Do X")
