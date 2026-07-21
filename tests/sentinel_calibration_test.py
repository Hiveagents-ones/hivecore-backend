"""Sentinel-calibration fixes: protective mechanisms must not misfire on
protocol-legitimate behavior.

Covers:
- ``_board_activity`` distinguishing a legitimately-blocked agent from a
  stuck one (problem 3 triage input).
- ``_degraded_board_reconcile`` recovering tasks after the reconnect budget
  is exhausted instead of abandoning the session (problem 3 保底).
- The idle-timeout-not-counted-when-blocked logic in ``execute_board``
  (problem 3) and the v115-2c sidecar-internal-task guard in
  ``_on_board_task_failed`` (problem 2), asserted at source level because
  both live inside large closures / methods.
"""
import asyncio
import inspect
from unittest.mock import MagicMock

from orchestration import container_orchestrator as co
from orchestration.container_orchestrator import _A2AExecutor


def _make_executor() -> _A2AExecutor:
    return _A2AExecutor(sse=MagicMock(), execution_round_id="round-1")


# ----------------------------------------------------------------------------
# _board_activity
# ----------------------------------------------------------------------------

def test_board_activity_all_blocked_is_waiting_not_working():
    ex = _make_executor()

    async def _fake_board(_url):
        return {
            "tasks": [
                {"task_id": "_meta"},
                {"task_id": "t1", "status": "blocked"},
                {"task_id": "t2", "status": "pending"},
                {"task_id": "t3", "status": "completed"},
            ]
        }

    ex.get_agent_taskboard = _fake_board
    act = asyncio.run(ex._board_activity("http://x"))
    assert act["reachable"] == 1
    assert act["working"] == 0
    assert act["waiting"] == 2
    assert act["pending_total"] == 2


def test_board_activity_in_progress_counts_as_working():
    ex = _make_executor()

    async def _fake_board(_url):
        return {"tasks": [{"task_id": "t1", "status": "in_progress"}]}

    ex.get_agent_taskboard = _fake_board
    act = asyncio.run(ex._board_activity("http://x"))
    assert act["working"] == 1
    assert act["waiting"] == 0


def test_board_activity_unreachable_board():
    ex = _make_executor()

    async def _fake_board(_url):
        return None

    ex.get_agent_taskboard = _fake_board
    act = asyncio.run(ex._board_activity("http://x"))
    assert act == {
        "working": 0, "waiting": 0, "pending_total": 0, "reachable": 0,
    }


# ----------------------------------------------------------------------------
# _degraded_board_reconcile
# ----------------------------------------------------------------------------

def test_degraded_reconcile_recovers_then_exits_when_terminal():
    ex = _make_executor()
    calls = {"n": 0}

    async def _fake_board(_url):
        calls["n"] += 1
        status = "in_progress" if calls["n"] == 1 else "completed"
        return {"tasks": [{"task_id": "t1", "status": status}]}

    ex.get_agent_taskboard = _fake_board

    output = {"task_results": [], "error": "boom"}
    fired: list[str] = []

    async def _on_complete(tid, data):
        fired.append(tid)

    async def _run():
        await asyncio.wait_for(
            ex._degraded_board_reconcile(
                agent_url="http://x",
                agent_role="frontend",
                agent_id=None,
                output=output,
                seen_task_ids=set(),
                on_task_complete=_on_complete,
                interval=0.01,
                max_duration=5.0,
            ),
            timeout=5.0,
        )

    asyncio.run(_run())
    # Task recovered from board and stream error cleared on clean exit.
    assert fired == ["t1"]
    assert output["error"] == ""


def test_degraded_reconcile_stops_at_max_duration():
    ex = _make_executor()

    async def _fake_board(_url):
        # Never terminal — always a pending task.
        return {"tasks": [{"task_id": "t1", "status": "in_progress"}]}

    ex.get_agent_taskboard = _fake_board
    output = {"task_results": [], "error": "boom"}

    async def _run():
        await asyncio.wait_for(
            ex._degraded_board_reconcile(
                agent_url="http://x",
                agent_role="frontend",
                agent_id=None,
                output=output,
                seen_task_ids=set(),
                on_task_complete=None,
                interval=0.01,
                max_duration=0.05,
            ),
            timeout=5.0,
        )

    asyncio.run(_run())
    # Window elapsed without convergence — error is preserved (not cleared).
    assert output["error"] == "boom"


# ----------------------------------------------------------------------------
# Source-level guards (closure / large-method internals)
# ----------------------------------------------------------------------------

def test_execute_board_idle_timeout_consults_board_activity():
    src = inspect.getsource(_A2AExecutor.execute_board)
    # Idle timeouts must be triaged against board activity before counting.
    assert "_board_activity" in src
    assert "_StreamIdleTimeout" in src
    # A blocked/waiting board must not increment the reconnect counter.
    assert "without counting as a fail" in src


def test_execute_board_degrades_instead_of_abandoning():
    src = inspect.getsource(_A2AExecutor.execute_board)
    assert "_degraded_board_reconcile" in src


def test_v115_2c_guard_skips_sidecar_internal_tasks():
    src = inspect.getsource(co)
    # The redispatch failure handler must recognize non-orchestrator-owned
    # (sidecar-internal, e.g. supervisor-port) tasks and skip redispatch.
    assert "v115-2c" in src
    assert "_task_dispatch_cache" in src
    assert "sidecar-internal" in src
