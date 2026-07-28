"""Board dependency scheduling must be explicit, including same-agent edges."""

import inspect

from orchestration.container_orchestrator import ContainerOrchestrator
from orchestration.container_orchestrator import (
    _build_verify_delivery_task,
    _pending_dependency_keys,
)


def test_same_agent_dependency_starts_blocked_until_upstream_completes():
    dep_map = {"agent-a/task-2": {"agent-a/task-1"}}

    assert _pending_dependency_keys(
        "agent-a/task-2", dep_map, completed=set(),
    ) == {"agent-a/task-1"}


def test_completed_dependency_is_not_a_blocker_case_insensitively():
    dep_map = {"Agent-A/Task-2": {"Agent-A/Task-1"}}

    assert _pending_dependency_keys(
        "Agent-A/Task-2", dep_map, completed={"agent-a/task-1"},
    ) == set()


def test_verify_delivery_waits_for_every_agent_work_task():
    task, dependencies = _build_verify_delivery_task(
        ["web"],
        "agent-a",
        [
            {"task_id": "agent-a/task-1", "status": "pending"},
            {"task_id": "agent-b/task-2", "status": "blocked"},
        ],
        completed=set(),
    )

    assert task["task_id"] == "agent-a/task-verify-deliver"
    assert task["status"] == "blocked"
    assert dependencies == {"agent-a/task-1", "agent-b/task-2"}


def test_verify_delivery_can_start_when_all_work_is_already_complete():
    task, dependencies = _build_verify_delivery_task(
        ["web"],
        "agent-a",
        [{"task_id": "Agent-A/Task-1", "status": "pending"}],
        completed={"agent-a/task-1"},
    )

    assert task["status"] == "pending"
    assert dependencies == set()


def test_unblock_failure_has_redispatch_fallback_not_permanent_sentinel():
    source = inspect.getsource(ContainerOrchestrator._execute_task_graph)

    assert 'cross_blocks[_blocked_key].add("__retry__")' not in source
    assert "falling back" in source
    assert "await self._redispatch_task_v115" in source


def test_verify_failure_owner_uses_canonical_task_owner_map():
    source = inspect.getsource(ContainerOrchestrator._execute_task_graph)

    assert "def _task_owner(task_id" in source
    assert "agent_role = _task_owner(board_task_id)" in source
    assert "bool(agent_role)" in source


def test_terminal_failure_updates_source_board_row_idempotently():
    source = inspect.getsource(ContainerOrchestrator._execute_task_graph)

    assert "_terminal_failure_recorded" in source
    assert "status=terminal_status" in source
    assert "Could not terminalize task" in source
