"""Guards from round 0a140b0d (2026-06-11) live debugging.

1. Messageless ``state=failed`` A2A updates must NOT publish
   ``agent_error`` (49 blank-error events flipped 会议室 agent cards
   into an error state with no message).
2. v117-B2 reconnect repush: the method lives on ContainerOrchestrator
   (owns ``_task_dispatch_cache``) but fires inside ``_A2AExecutor``'s
   streaming loop — it must be injected as a hook, never called as
   ``self._v117_repush_pending_on_reconnect`` on the executor (that
   raised AttributeError on every reconnect, in prod too).
"""
import inspect
from unittest.mock import MagicMock, patch

from orchestration.sse_bridge import SSEBridge


def _bridge():
    b = SSEBridge(execution_round_id="r-1", tenant_id="t-1")
    return b


def test_sse_bridge_suppresses_empty_failed_state():
    b = _bridge()
    with patch.object(b, "_publish") as pub:
        b.on_agent_status("node-1", "backend", "failed", message="")
        b.on_agent_status("node-1", "backend", "failed", message="   ")
    pub.assert_not_called()


def test_sse_bridge_still_publishes_real_errors():
    b = _bridge()
    with patch.object(b, "_publish") as pub:
        b.on_agent_status(
            "node-1", "backend", "failed", message="OOM killed",
        )
    pub.assert_called_once()
    event_type, data = pub.call_args.args
    assert event_type == "agent_error"
    assert data["error"] == "OOM killed"


def test_orchestrator_state_handler_suppresses_empty_failed():
    from orchestration import container_orchestrator as co
    src = inspect.getsource(co)
    assert "suppressed empty failed-state event" in src, (
        "ContainerOrchestrator A2A state handler must guard "
        "messageless failed states"
    )


def test_v117_repush_wired_as_hook_not_method_call():
    from orchestration import container_orchestrator as co

    # Executor must expose the hook slot (default None → skip silently).
    executor = co._A2AExecutor(sse=MagicMock())
    assert hasattr(executor, "_repush_pending_on_reconnect")
    assert executor._repush_pending_on_reconnect is None

    src = inspect.getsource(co)
    # Orchestrator must inject its bound method into the executor.
    assert (
        "self.executor._repush_pending_on_reconnect" in src
    ), "ContainerOrchestrator must wire the v117-B2 repush hook"
    # The old broken pattern must be gone: _A2AExecutor's own source must
    # not reference the orchestrator-owned method name at all — its
    # streaming loop goes through the injected hook instead.
    executor_src = inspect.getsource(co._A2AExecutor)
    assert "_v117_repush_pending_on_reconnect" not in executor_src, (
        "_A2AExecutor must not call _v117_repush_pending_on_reconnect "
        "directly (AttributeError on every reconnect); use the injected "
        "_repush_pending_on_reconnect hook"
    )
