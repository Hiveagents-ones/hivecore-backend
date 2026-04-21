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
