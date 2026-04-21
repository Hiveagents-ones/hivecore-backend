"""v115-1: Port normalization + Supervisor re-read."""
import inspect
from orchestration import container_orchestrator as _consensus


def test_v115_role_port_base_defined():
    assert hasattr(_consensus, "_V115_ROLE_PORT_BASE")
    base = _consensus._V115_ROLE_PORT_BASE
    assert base["frontend"] == 3000
    assert base["backend"] == 3001
    assert base["admin"] == 3002


def test_v115_normalize_service_ports_rewrites_lt_1024():
    from orchestration.container_orchestrator import _v115_normalize_service_ports
    services = {
        "frontend": {"port": 80, "agents": ["A1"]},
        "backend": {"port": 443, "agents": ["A2"]},
    }
    _v115_normalize_service_ports(services)
    assert services["frontend"]["port"] == 3000
    assert services["backend"]["port"] == 3001


def test_v115_normalize_multi_instance():
    from orchestration.container_orchestrator import _v115_normalize_service_ports
    services = {
        "frontend-user": {"role": "frontend", "port": 80, "agents": ["A1"]},
        "frontend-admin": {"role": "frontend", "port": 81, "agents": ["A2"]},
    }
    _v115_normalize_service_ports(services)
    ports = sorted(s["port"] for s in services.values())
    assert ports == [3000, 3010]


def test_v115_normalize_keeps_valid_ports():
    from orchestration.container_orchestrator import _v115_normalize_service_ports
    services = {"frontend": {"port": 3000, "agents": ["A1"]}}
    _v115_normalize_service_ports(services)
    assert services["frontend"]["port"] == 3000


def test_v115_supervisor_rereads_services_json():
    """v115-1b: _escalate_post_verify must re-read services.json each probe."""
    import inspect
    from orchestration import container_orchestrator as co
    src = inspect.getsource(co)
    pos = src.find("async def _escalate_post_verify")
    assert pos > 0, "_escalate_post_verify function not found"
    # Take the function body (~ 2500 chars)
    chunk = src[pos:pos + 2500]
    # Must re-read services.json — reference path or open() call
    assert (
        "services.json" in chunk
        or "/workspace/shared" in chunk
    ), "v115-1b: _escalate_post_verify must reference services.json for re-read"
    # Must tag with v115-1b marker
    assert "v115-1b" in chunk, "v115-1b: must tag the block with v115-1b comment"
