"""Verify acceptance thinking_delta events ARE written to Redis history list."""
import json
from unittest.mock import MagicMock

from orchestration.container_orchestrator import ContainerSSEBridge


def _make_orch():
    orch = ContainerSSEBridge.__new__(ContainerSSEBridge)
    orch.execution_round_id = "rid-1"
    orch.project_id = "pid-1"
    orch.tenant_id = "tid-1"
    orch._started_agents = set()
    orch._jsonl_file = None
    orch._get_centrifugo = MagicMock(return_value=None)
    return orch


def test_acceptance_thinking_delta_is_persisted_to_history():
    orch = _make_orch()
    redis_mock = MagicMock()
    pipeline_mock = MagicMock()
    redis_mock.pipeline.return_value = pipeline_mock
    orch._get_redis = MagicMock(return_value=redis_mock)

    # Publish a thinking_delta with node_id=accept-main
    orch._publish("agent_thinking_delta", {
        "node_id": "accept-main",
        "agent_name": "验收验证",
        "delta": "hello",
        "phase": "acceptance_prep",
        "inner_round_number": 1,
    })

    # Verify rpush was called on the pipeline
    pipeline_mock.rpush.assert_called_once()
    args = pipeline_mock.rpush.call_args.args
    assert args[0] == "stream_events:rid-1"
    payload = json.loads(args[1])
    assert payload["type"] == "agent_thinking_delta"
    assert payload["data"]["node_id"] == "accept-main"


def test_non_acceptance_thinking_delta_is_NOT_persisted():
    """Regression: ensure non-acceptance thinking_delta is still skipped."""
    orch = _make_orch()
    redis_mock = MagicMock()
    pipeline_mock = MagicMock()
    redis_mock.pipeline.return_value = pipeline_mock
    orch._get_redis = MagicMock(return_value=redis_mock)

    orch._publish("agent_thinking_delta", {
        "node_id": "agent-builder-1",  # normal agent, NOT acceptance
        "agent_name": "Builder",
        "delta": "x",
    })

    pipeline_mock.rpush.assert_not_called()
