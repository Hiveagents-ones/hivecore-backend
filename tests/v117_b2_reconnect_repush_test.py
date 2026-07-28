"""v117-B2: orchestrator re-pushes pending tasks after streaming reconnect."""
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestration.container_orchestrator import ContainerOrchestrator


ORCH_PATH = Path("/Users/prayer/yiju/backend/orchestration/container_orchestrator.py")


def test_b2_reconnect_has_v117_marker_and_log():
    """Source contains a v117-B2 helper/marker and re-push log line."""
    src = ORCH_PATH.read_text(encoding="utf-8")
    assert "[v117-B2]" in src, "v117-B2 marker absent"
    # Must call push_tasks_to_agent (the existing upsert primitive) inside
    # the reconnect success path
    assert re.search(
        r"\[v117-B2\][^\n]{0,80}re-?pushed",
        src,
    ), "No re-push log line; reconnect path may not retry tasks"


def test_b2_uses_task_dispatch_cache_not_replan():
    """Re-push uses existing dispatch cache (v115-2a) not re-plan."""
    src = ORCH_PATH.read_text(encoding="utf-8")
    # _task_dispatch_cache was established in v115-2a; B2 must consult it
    assert "_task_dispatch_cache" in src, (
        "B2 must consult _task_dispatch_cache to know what to re-push"
    )


def test_b2_helper_is_awaitable_method():
    """The v117-B2 helper is an async method on the orchestrator class."""
    src = ORCH_PATH.read_text(encoding="utf-8")
    # Expect a method like `async def _v117_repush_pending_on_reconnect` or similar
    assert re.search(
        r"async\s+def\s+_v117_repush_pending_on_reconnect",
        src,
    ), "v117-B2 helper async method not defined"


def test_b2_helper_filters_by_agent_id_key():
    """Helper filters _task_dispatch_cache by agent_id (not agent_role).

    Cache keys are (agent_id, task_id) tuples where agent_id is a unique
    identifier like 'Agent-335-1-e0e4f9', NOT the human-readable role label.
    The filter must compare cached_agent_id == agent_id.
    """
    src = ORCH_PATH.read_text(encoding="utf-8")
    # The filter variable must be named cached_agent_id and compared to agent_id
    assert "cached_agent_id" in src and "cached_agent_id != agent_id" in src, (
        "v117-B2 filter must key on agent_id (cache key is (agent_id, task_id)), "
        "not agent_role. Expected: 'cached_agent_id != agent_id' in source."
    )


@pytest.mark.asyncio
async def test_b2_does_not_overwrite_tasks_already_on_live_board():
    pushed = []

    async def _get_board(_url):
        return {
            "tasks": [
                {"task_id": "task-1", "status": "in_progress"},
                {"task_id": "task-2", "status": "blocked"},
            ],
        }

    async def _push(_url, tasks):
        pushed.extend(tasks)
        return {"tasks": tasks}

    orchestrator = object.__new__(ContainerOrchestrator)
    orchestrator._task_dispatch_cache = {
        ("agent-a", "task-1"): {"task_id": "task-1", "status": "pending"},
        ("agent-a", "task-2"): {"task_id": "task-2", "status": "pending"},
    }
    orchestrator.executor = SimpleNamespace(
        _board_task_completed=set(),
        get_agent_taskboard=_get_board,
        push_tasks_to_agent=_push,
    )

    count = await orchestrator._v117_repush_pending_on_reconnect(
        agent_id="agent-a",
        agent_url="http://agent-a",
    )

    assert count == 0
    assert pushed == []
    assert orchestrator._task_dispatch_cache[("agent-a", "task-1")][
        "status"
    ] == "in_progress"
    assert orchestrator._task_dispatch_cache[("agent-a", "task-2")][
        "status"
    ] == "blocked"


@pytest.mark.asyncio
async def test_b2_repushes_only_tasks_missing_from_live_board():
    pushed = []

    async def _get_board(_url):
        return {"tasks": [{"task_id": "task-present", "status": "blocked"}]}

    async def _push(_url, tasks):
        pushed.extend(tasks)
        return {"tasks": tasks}

    orchestrator = object.__new__(ContainerOrchestrator)
    missing = {"task_id": "task-missing", "status": "pending"}
    orchestrator._task_dispatch_cache = {
        ("agent-a", "task-present"): {
            "task_id": "task-present",
            "status": "pending",
        },
        ("agent-a", "task-missing"): missing,
    }
    orchestrator.executor = SimpleNamespace(
        _board_task_completed=set(),
        get_agent_taskboard=_get_board,
        push_tasks_to_agent=_push,
    )

    count = await orchestrator._v117_repush_pending_on_reconnect(
        agent_id="agent-a",
        agent_url="http://agent-a",
    )

    assert count == 1
    assert pushed == [missing]


def test_dispatch_cache_status_tracks_live_patch_transitions():
    orchestrator = object.__new__(ContainerOrchestrator)
    orchestrator._task_dispatch_cache = {
        ("agent-a", "task-1"): {"task_id": "task-1", "status": "blocked"},
    }

    assert orchestrator._set_cached_task_status(
        "agent-a", "task-1", "pending",
    ) is True
    assert orchestrator._task_dispatch_cache[("agent-a", "task-1")][
        "status"
    ] == "pending"
    assert orchestrator._set_cached_task_status(
        "agent-a", "missing", "pending",
    ) is False


@pytest.mark.asyncio
async def test_b2_missing_previous_in_progress_task_is_requeued_pending():
    pushed = []
    boards = [
        {"tasks": [{"task_id": "task-1", "status": "in_progress"}]},
        {"tasks": []},
    ]

    async def _get_board(_url):
        return boards.pop(0)

    async def _push(_url, tasks):
        pushed.extend(tasks)
        return {"tasks": tasks}

    orchestrator = object.__new__(ContainerOrchestrator)
    orchestrator._task_dispatch_cache = {
        ("agent-a", "task-1"): {"task_id": "task-1", "status": "pending"},
    }
    orchestrator.executor = SimpleNamespace(
        _board_task_completed=set(),
        get_agent_taskboard=_get_board,
        push_tasks_to_agent=_push,
    )

    assert await orchestrator._v117_repush_pending_on_reconnect(
        agent_id="agent-a", agent_url="http://agent-a",
    ) == 0
    assert await orchestrator._v117_repush_pending_on_reconnect(
        agent_id="agent-a", agent_url="http://agent-a",
    ) == 1
    assert pushed == [{"task_id": "task-1", "status": "pending"}]


@pytest.mark.asyncio
async def test_b2_terminal_failure_is_not_promoted_by_terminal_flush_set():
    async def _get_board(_url):
        return {"tasks": []}

    async def _push(_url, _tasks):
        raise AssertionError("terminal failures must not be re-pushed")

    failed = {"task_id": "task-1", "status": "failed"}
    orchestrator = object.__new__(ContainerOrchestrator)
    orchestrator._task_dispatch_cache = {("agent-a", "task-1"): failed}
    orchestrator.executor = SimpleNamespace(
        _board_task_completed={"task-1"},
        get_agent_taskboard=_get_board,
        push_tasks_to_agent=_push,
    )

    count = await orchestrator._v117_repush_pending_on_reconnect(
        agent_id="agent-a", agent_url="http://agent-a",
    )

    assert count == 0
    assert failed["status"] == "failed"
