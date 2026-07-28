"""Runtime requirement changes must remain behind delivery verification."""

import asyncio
from types import SimpleNamespace

import pytest

from orchestration.container_orchestrator import (
    ContainerOrchestrator,
    _RequirementWatcherContext,
)


def _context() -> _RequirementWatcherContext:
    return _RequirementWatcherContext(
        conversation_id="conv-1",
        node_agent={"verifier/task-verify-deliver": "verifier"},
        agent_tasks_map={"worker": []},
        dependents_map={},
        failure_dependents_map={},
        cross_blocks={},
        completed=set(),
        verify_tasks={"verifier": "verifier/task-verify-deliver"},
    )


@pytest.mark.asyncio
async def test_runtime_task_replaces_completed_verify_and_registers_edges():
    inserted: list[tuple[str, list[dict]]] = []
    updated: list[tuple[str, str]] = []

    async def _get_board(_url):
        raise AssertionError("barrier creation must not race on verifier status")

    async def _update(_url, task_id, status=None, **_kwargs):
        updated.append((task_id, status))
        return {"task_id": task_id, "status": status}

    async def _insert(url, tasks, after_task_id=None):
        assert after_task_id is None
        inserted.append((url, tasks))
        return {"inserted": len(tasks)}

    orchestrator = object.__new__(ContainerOrchestrator)
    orchestrator._agent_instances = {
        "worker": SimpleNamespace(url="http://worker"),
        "verifier": SimpleNamespace(url="http://verifier"),
    }
    orchestrator._task_dispatch_cache = {
        ("verifier", "verifier/task-verify-deliver"): {
            "task_id": "verifier/task-verify-deliver",
            "description": "verify",
            "status": "completed",
        },
    }
    orchestrator.executor = SimpleNamespace(
        get_agent_taskboard=_get_board,
        update_agent_task=_update,
        insert_tasks_to_agent=_insert,
    )
    ctx = _context()
    runtime_task = {
        "task_id": "hotfix-1",
        "description": "runtime fix",
        "status": "pending",
    }

    inserted_ok = await orchestrator._insert_runtime_task_with_verify_barrier(
        "worker", runtime_task, ctx,
    )

    assert inserted_ok is True
    assert updated == []
    replacement_id = ctx.verify_tasks["verifier"]
    assert inserted[0][0] == "http://verifier"
    assert inserted[0][1][0]["task_id"] == replacement_id
    assert inserted[0][1][0]["status"] == "blocked"
    assert inserted[1] == ("http://worker", [runtime_task])
    assert ctx.cross_blocks[replacement_id.lower()] == {"hotfix-1"}
    assert ctx.dependents_map["hotfix-1"] == [
        (replacement_id, "verifier")
    ]
    assert ctx.failure_dependents_map["hotfix-1"] == [
        (replacement_id, "verifier")
    ]


@pytest.mark.asyncio
async def test_runtime_task_adds_replacement_when_verify_is_in_progress():
    inserted: list[tuple[str, dict]] = []

    async def _get_board(_url):
        return {
            "tasks": [
                {
                    "task_id": "verifier/task-verify-deliver",
                    "status": "in_progress",
                }
            ]
        }

    async def _update(*_args, **_kwargs):
        raise AssertionError("an in-progress verifier must not be reused")

    async def _insert(url, tasks, after_task_id=None):
        assert after_task_id is None
        inserted.append((url, tasks[0]))
        return {"inserted": 1}

    orchestrator = object.__new__(ContainerOrchestrator)
    orchestrator._agent_instances = {
        "worker": SimpleNamespace(url="http://worker"),
        "verifier": SimpleNamespace(url="http://verifier"),
    }
    orchestrator._task_dispatch_cache = {
        ("verifier", "verifier/task-verify-deliver"): {
            "task_id": "verifier/task-verify-deliver",
            "description": "verify",
            "status": "in_progress",
        },
    }
    orchestrator.executor = SimpleNamespace(
        get_agent_taskboard=_get_board,
        update_agent_task=_update,
        insert_tasks_to_agent=_insert,
    )
    ctx = _context()
    ctx.cross_blocks["verifier/task-verify-deliver"] = {"prior-hotfix"}
    runtime_task = {
        "task_id": "hotfix/2",
        "description": "runtime fix",
        "status": "pending",
    }

    inserted_ok = await orchestrator._insert_runtime_task_with_verify_barrier(
        "worker", runtime_task, ctx,
    )

    assert inserted_ok is True
    replacement_id = ctx.verify_tasks["verifier"]
    assert replacement_id.endswith("/task-verify-deliver")
    assert replacement_id != "verifier/task-verify-deliver"
    assert inserted[0][0] == "http://verifier"
    assert inserted[0][1]["task_id"] == replacement_id
    assert inserted[0][1]["status"] == "blocked"
    assert inserted[1] == ("http://worker", runtime_task)
    assert ctx.cross_blocks[replacement_id.lower()] == {
        "prior-hotfix", "hotfix/2",
    }
    assert (replacement_id, "verifier") in ctx.dependents_map[
        "prior-hotfix"
    ]


@pytest.mark.asyncio
async def test_concurrent_runtime_tasks_form_one_serial_verify_chain():
    async def _insert(_url, tasks, after_task_id=None):
        assert after_task_id is None
        await asyncio.sleep(0.01)
        return {"inserted": len(tasks)}

    orchestrator = object.__new__(ContainerOrchestrator)
    orchestrator._agent_instances = {
        "worker": SimpleNamespace(url="http://worker"),
        "verifier": SimpleNamespace(url="http://verifier"),
    }
    orchestrator._task_dispatch_cache = {
        ("verifier", "verifier/task-verify-deliver"): {
            "task_id": "verifier/task-verify-deliver",
            "description": "verify",
            "status": "blocked",
        },
    }
    orchestrator.executor = SimpleNamespace(
        insert_tasks_to_agent=_insert,
        update_agent_task=None,
    )
    ctx = _context()
    task_a = {"task_id": "runtime-a", "description": "a", "status": "pending"}
    task_b = {"task_id": "runtime-b", "description": "b", "status": "pending"}

    results = await asyncio.gather(
        orchestrator._insert_runtime_task_with_verify_barrier(
            "worker", task_a, ctx,
        ),
        orchestrator._insert_runtime_task_with_verify_barrier(
            "worker", task_b, ctx,
        ),
    )

    assert results == [True, True]
    active_verify = ctx.verify_tasks["verifier"]
    assert ctx.cross_blocks[active_verify.lower()] == {
        "runtime-a", "runtime-b",
    }
    assert (active_verify, "verifier") in ctx.dependents_map["runtime-a"]
    assert (active_verify, "verifier") in ctx.dependents_map["runtime-b"]
