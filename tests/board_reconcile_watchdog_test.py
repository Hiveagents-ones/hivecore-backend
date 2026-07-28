"""Tests for the taskboard reconciliation watchdog + stream idle timeout.

Covers the reconnect-deadlock fix in ``_A2AExecutor``: a permanently silent
A2A stream must no longer block ``execute_board`` forever.  The board is the
source of truth (``_reconcile_board`` / ``_board_reconcile_watchdog``) and the
stream consumer (``_iter_board_events``) enforces an idle timeout.
"""
import asyncio
import inspect
from unittest.mock import MagicMock

from orchestration.container_orchestrator import (
    _A2AExecutor,
    _StreamIdleTimeout,
    _merge_board_summary_results,
)


def _make_executor() -> _A2AExecutor:
    """Build an executor with a stub SSE bridge (unused by these helpers)."""
    return _A2AExecutor(sse=MagicMock(), execution_round_id="round-1")


class _FakeStream:
    """Minimal async iterator standing in for the A2A streaming response."""

    def __init__(self, events, hang: bool = False) -> None:
        self._events = list(events)
        self._hang = hang

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._hang:
            await asyncio.sleep(100)  # never yields — simulates silent stream
        if not self._events:
            raise StopAsyncIteration
        return self._events.pop(0)


# ----------------------------------------------------------------------------
# _reconcile_board
# ----------------------------------------------------------------------------

def test_reconcile_board_recovers_completed_and_fires_callback():
    """Completed board tasks not yet seen are recovered and reported once."""
    ex = _make_executor()

    async def _fake_board(_url):
        return {
            "tasks": [
                {"task_id": "_meta"},
                {"task_id": "t1", "status": "completed"},
                {"task_id": "t2", "status": "in_progress"},
                {"task_id": "t3", "status": "failed"},
            ]
        }

    ex.get_agent_taskboard = _fake_board

    output = {"task_results": []}
    seen: set[str] = set()
    fired: list[str] = []
    failed: list[str] = []

    async def _on_complete(tid, data):
        fired.append(tid)

    async def _on_failed(tid, data):
        failed.append(tid)
        return False

    async def _run():
        return await ex._reconcile_board(
            agent_url="http://x",
            agent_role="backend",
            agent_id="Agent-1",
            output=output,
            seen_task_ids=seen,
            on_task_complete=_on_complete,
            on_task_failed=_on_failed,
        )

    stats = asyncio.run(_run())

    assert stats == {"recovered": 2, "pending": 1, "total": 3}
    assert fired == ["t1"]
    assert failed == ["t3"]
    assert "t1" in seen
    assert output["task_results"][0]["board_task_id"] == "t1"
    assert output["task_results"][0]["recovered_on_reconnect"] is True
    assert output["task_results"][1]["success"] is False


def test_reconcile_board_does_not_double_fire_seen_task():
    """A task already surfaced via the stream is not recovered again."""
    ex = _make_executor()

    async def _fake_board(_url):
        return {"tasks": [{"task_id": "t1", "status": "completed"}]}

    ex.get_agent_taskboard = _fake_board

    output = {"task_results": []}
    seen = {"t1"}
    fired: list[str] = []

    async def _on_complete(tid, data):
        fired.append(tid)

    async def _run():
        return await ex._reconcile_board(
            agent_url="http://x",
            agent_role="backend",
            agent_id=None,
            output=output,
            seen_task_ids=seen,
            on_task_complete=_on_complete,
        )

    stats = asyncio.run(_run())

    assert stats["recovered"] == 0
    assert fired == []
    assert output["task_results"] == []


def test_reconcile_failed_task_retry_remains_pending_and_forgets_attempt():
    """A recovered failure scheduled for retry must not end reconciliation."""
    ex = _make_executor()

    async def _fake_board(_url):
        return {
            "tasks": [
                {"task_id": "t1", "status": "failed", "error": "boom"},
            ]
        }

    ex.get_agent_taskboard = _fake_board
    output = {"task_results": []}
    seen: set[str] = set()

    async def _on_failed(tid, data):
        assert tid == "t1"
        assert data["error"] == "boom"
        return True

    async def _run():
        return await ex._reconcile_board(
            agent_url="http://x",
            agent_role="backend",
            agent_id="Agent-1",
            output=output,
            seen_task_ids=seen,
            on_task_complete=None,
            on_task_failed=_on_failed,
        )

    stats = asyncio.run(_run())

    assert stats == {"recovered": 0, "pending": 1, "total": 1}
    assert seen == set()
    assert output["task_results"] == []
    assert "t1" not in ex._board_task_completed


def test_reconcile_cancelled_task_fires_terminal_failure_callback():
    ex = _make_executor()

    async def _fake_board(_url):
        return {"tasks": [{"task_id": "t1", "status": "cancelled"}]}

    ex.get_agent_taskboard = _fake_board
    cancelled: list[dict] = []

    async def _on_failed(tid, data):
        assert tid == "t1"
        cancelled.append(data)
        return False

    async def _run():
        return await ex._reconcile_board(
            agent_url="http://x",
            agent_role="backend",
            agent_id="Agent-1",
            output={"task_results": []},
            seen_task_ids=set(),
            on_task_complete=None,
            on_task_failed=_on_failed,
        )

    stats = asyncio.run(_run())

    assert stats == {"recovered": 1, "pending": 0, "total": 1}
    assert cancelled[0]["board_status"] == "cancelled"


def test_board_summary_merge_preserves_stream_dedupe_identity():
    streamed = [{
        "board_task_id": "t1",
        "success": True,
        "recovered_on_reconnect": False,
    }]
    summary = [
        {"task_id": "t1", "success": True},
        {"task_id": "t2", "success": False, "error": "boom"},
    ]

    merged = _merge_board_summary_results(streamed, summary)

    assert [item["board_task_id"] for item in merged] == ["t1", "t2"]
    assert merged[0]["recovered_on_reconnect"] is False
    assert merged[1]["success"] is False


def test_normal_stream_exit_runs_final_board_reconcile():
    source = inspect.getsource(_A2AExecutor.execute_board)

    assert "final_stats = await self._reconcile_board" in source
    assert 'if final_stats["pending"] > 0' in source


def test_reconnect_seen_ids_are_not_rebuilt_from_summary_results():
    source = inspect.getsource(_A2AExecutor.execute_board)

    assert source.count("_seen_task_ids: set[str] = set()") == 1
    assert "_seen_task_ids = {" not in source
    assert "_seen_task_ids = _current_ids" not in source
    assert "_processed_generation" in source


# ----------------------------------------------------------------------------
# _board_reconcile_watchdog
# ----------------------------------------------------------------------------

def test_watchdog_sets_all_done_when_board_terminal():
    """Watchdog reconciles a silent completion and signals all-done."""
    ex = _make_executor()

    calls = {"n": 0}

    async def _fake_board(_url):
        calls["n"] += 1
        # First poll: still running.  Later polls: everything done.
        status = "in_progress" if calls["n"] == 1 else "completed"
        return {"tasks": [{"task_id": "t1", "status": status}]}

    ex.get_agent_taskboard = _fake_board

    output = {"task_results": []}
    seen: set[str] = set()
    fired: list[str] = []

    async def _on_complete(tid, data):
        fired.append(tid)

    all_done = None

    async def _run():
        nonlocal all_done
        all_done = asyncio.Event()
        await asyncio.wait_for(
            ex._board_reconcile_watchdog(
                agent_url="http://x",
                agent_role="backend",
                agent_id=None,
                output=output,
                seen_task_ids=seen,
                on_task_complete=_on_complete,
                all_done=all_done,
                interval=0.02,
            ),
            timeout=5.0,
        )

    asyncio.run(_run())

    assert all_done.is_set()
    assert fired == ["t1"]


def test_watchdog_returns_when_all_done_set_externally():
    """Watchdog exits promptly when the stream signals all-done first."""
    ex = _make_executor()

    async def _fake_board(_url):  # pragma: no cover - should not be reached fast
        return {"tasks": [{"task_id": "t1", "status": "in_progress"}]}

    ex.get_agent_taskboard = _fake_board

    async def _run():
        all_done = asyncio.Event()
        all_done.set()
        await asyncio.wait_for(
            ex._board_reconcile_watchdog(
                agent_url="http://x",
                agent_role="backend",
                agent_id=None,
                output={"task_results": []},
                seen_task_ids=set(),
                on_task_complete=None,
                all_done=all_done,
                interval=10.0,
            ),
            timeout=1.0,
        )

    # Must not hang despite the large interval.
    asyncio.run(_run())


# ----------------------------------------------------------------------------
# _iter_board_events
# ----------------------------------------------------------------------------

def test_iter_events_yields_all_then_stops():
    """A normally-terminating stream yields every event, then ends."""
    ex = _make_executor()
    stream = _FakeStream(["e1", "e2", "e3"])

    async def _run():
        got = []
        async for ev in ex._iter_board_events(
            stream, asyncio.Event(), idle_timeout=1.0
        ):
            got.append(ev)
        return got

    assert asyncio.run(_run()) == ["e1", "e2", "e3"]


def test_iter_events_raises_on_idle_silence():
    """A permanently silent stream trips the idle timeout, not a deadlock."""
    ex = _make_executor()
    stream = _FakeStream([], hang=True)

    async def _run():
        async for _ev in ex._iter_board_events(
            stream, asyncio.Event(), idle_timeout=0.05
        ):
            pass

    raised = False
    try:
        asyncio.run(asyncio.wait_for(_run(), timeout=2.0))
    except _StreamIdleTimeout:
        raised = True
    assert raised, "silent stream must raise _StreamIdleTimeout"


def test_iter_events_returns_when_all_done():
    """all_done short-circuits a silent stream into a clean exit."""
    ex = _make_executor()
    stream = _FakeStream([], hang=True)

    async def _run():
        all_done = asyncio.Event()
        all_done.set()
        got = []
        async for ev in ex._iter_board_events(
            stream, all_done, idle_timeout=5.0
        ):
            got.append(ev)
        return got

    # Must return promptly with no events despite the hanging stream.
    assert asyncio.run(asyncio.wait_for(_run(), timeout=2.0)) == []
