"""Verify SSEBridge.on_agent_status and on_tool_event transmit phase + inner_round."""
from unittest.mock import MagicMock

from orchestration.sse_bridge import SSEBridge


def test_on_agent_status_passes_phase_and_inner_round():
    bridge = SSEBridge(
        execution_round_id="rid-1", project_id="pid-1", tenant_id="tid-1",
    )
    # Replace _publish with a spy so we can inspect what it was called with
    bridge._publish = MagicMock()

    bridge.on_agent_status(
        node_id="accept-main",
        agent_role="验收验证",
        state="working",
        message="[验收验证] [thinking]hello",
        phase="acceptance_prep",
        inner_round=2,
    )

    # First call: agent_started (one-shot). Second call: agent_thinking_delta.
    calls = bridge._publish.call_args_list
    assert any(
        call.args[0] == "agent_thinking_delta"
        and call.args[1].get("phase") == "acceptance_prep"
        and call.args[1].get("inner_round_number") == 2
        for call in calls
    ), f"Expected thinking_delta with phase + inner_round, got: {calls}"


def test_on_tool_event_passes_phase_and_inner_round():
    bridge = SSEBridge(
        execution_round_id="rid-1", project_id="pid-1", tenant_id="tid-1",
    )
    bridge._publish = MagicMock()

    bridge.on_tool_event(
        node_id="accept-main", agent_role="验收验证",
        tool_name="browser_click", desc="立即购买",
        subtype="tool_call", success=True,
        phase="acceptance_ux", inner_round=3,
    )

    calls = bridge._publish.call_args_list
    assert calls, "Expected at least one _publish call"
    args = calls[0].args[1]
    assert args.get("phase") == "acceptance_ux"
    assert args.get("inner_round_number") == 3


def test_phase_and_inner_round_default_to_empty():
    """Pre-existing callers without phase/inner_round still work."""
    bridge = SSEBridge(
        execution_round_id="rid-1", project_id="pid-1", tenant_id="tid-1",
    )
    bridge._publish = MagicMock()
    bridge.on_agent_status(
        node_id="agent-1", agent_role="Builder", state="working",
        message="[Builder] [thinking]x",
    )
    calls = bridge._publish.call_args_list
    delta_call = next(
        c for c in calls if c.args[0] == "agent_thinking_delta"
    )
    assert delta_call.args[1].get("phase") == ""
    assert delta_call.args[1].get("inner_round_number") == 0
