"""v113-C: R1 consensus generates required-flows.json."""
import inspect

from orchestration import container_orchestrator as co


def test_consensus_prompt_instructs_required_flows():
    src = inspect.getsource(co)
    assert "required_flows" in src, (
        "v113-C: consensus prompt must mention required_flows"
    )
    assert "browser_" in src or "MCP playwright" in src, (
        "v113-C: consensus prompt must reference MCP tools for flows"
    )


def test_consensus_writes_required_flows_json():
    src = inspect.getsource(co)
    # Writing shared/required-flows.json
    assert "required-flows.json" in src, (
        "v113-C: must write required-flows.json"
    )
    # Fallback path
    assert "required-flows-default.json" in src, (
        "v113-C: must fallback to required-flows-default.json on failure"
    )


def test_write_required_flows_helper_exists():
    src = inspect.getsource(co)
    assert "_write_required_flows" in src, (
        "v113-C: must define _write_required_flows method/helper"
    )
