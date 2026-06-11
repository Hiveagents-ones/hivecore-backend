"""Verify ContainerSSEBridge's SSE methods transmit phase + inner_round.

NOTE: The task plan referred to ContainerOrchestrator, but on_agent_status and
on_tool_event are defined on ContainerSSEBridge (line 1790 in
container_orchestrator.py). ContainerOrchestrator is the outer class starting at
line 4005 which does not define these methods. Tests target ContainerSSEBridge.
"""
from unittest.mock import MagicMock

from orchestration.container_orchestrator import ContainerSSEBridge


def _make_bridge():
    """Construct a ContainerSSEBridge with minimal stubs."""
    bridge = ContainerSSEBridge.__new__(ContainerSSEBridge)
    bridge.execution_round_id = "rid-1"
    bridge.project_id = "pid-1"
    bridge.tenant_id = "tid-1"
    bridge._started_agents = set()
    bridge._publish = MagicMock()
    return bridge


def test_orchestrator_on_agent_status_passes_phase_and_inner_round():
    bridge = _make_bridge()
    bridge._resolve_name = lambda role: role
    bridge.on_agent_status(
        node_id="accept-main",
        agent_role="验收验证",
        state="working",
        message="[验收验证] [thinking]x",
        phase="acceptance_code",
        inner_round=1,
    )
    delta_calls = [
        c for c in bridge._publish.call_args_list
        if c.args[0] == "agent_thinking_delta"
    ]
    assert delta_calls, "Expected an agent_thinking_delta publish"
    data = delta_calls[0].args[1]
    assert data["phase"] == "acceptance_code"
    assert data["inner_round_number"] == 1


def test_orchestrator_on_tool_event_passes_phase_and_inner_round():
    bridge = _make_bridge()
    bridge._resolve_name = lambda role: role
    bridge.on_tool_event(
        node_id="accept-main", agent_role="验收验证",
        tool_name="browser_click", desc="x",
        subtype="tool_call", success=True,
        phase="acceptance_ux", inner_round=2,
    )
    calls = bridge._publish.call_args_list
    assert calls, "Expected publish"
    data = calls[0].args[1]
    assert data["phase"] == "acceptance_ux"
    assert data["inner_round_number"] == 2
