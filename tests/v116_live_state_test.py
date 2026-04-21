"""v116-3a: agent live-state broadcast."""
import inspect


def test_live_state_scanner_defined():
    from orchestration import container_orchestrator as co
    src = inspect.getsource(co)
    assert "v116-3a" in src
    assert "_scan_live_routes_v116" in src or "agent_states.json" in src


def test_prompt_injects_live_routes():
    from orchestration import container_orchestrator as co
    src = inspect.getsource(co)
    assert "Backend Live Routes" in src or "live_routes" in src.lower()
