"""Deterministic port-contract precheck tests.

Covers ``_check_port_contract`` and the acceptance-merge helper that
catch the project-729 class of bug: a frontend ``vite.config.ts`` proxy
target pointing at a port the backend never listens on.

Cases:
- consistent proxy → no output
- 3005 vs declared 3001 → detected with correct file + expected port
- no backend declaration → skip (pure frontend / doc project)
- no vite.config / package.json proxy → skip
- CRA-style ``package.json`` proxy mismatch → detected
- merge helper prepends feedback + fatal_files, no-op when clean
"""
import json
import os
import types

import pytest

from orchestration.container_orchestrator import (
    ContainerOrchestrator,
    _check_port_contract,
    _collect_declared_backend_ports,
    _is_frontend_service,
)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _services_json(shared: str, services: dict) -> None:
    _write(
        os.path.join(shared, "services.json"),
        json.dumps({"services": services, "api_contracts": []}),
    )


# Object form: '/api': { target: 'http://localhost:PORT' }
_VITE = """\
import {{ defineConfig }} from 'vite'
export default defineConfig({{
  server: {{
    proxy: {{
      '/api': {{
        target: 'http://localhost:{port}',
        changeOrigin: true,
      }},
    }},
  }},
}})
"""

# Shorthand form: '/api': 'http://localhost:PORT' (project 729 real).
_VITE_SHORTHAND = """\
import {{ defineConfig }} from 'vite'
export default defineConfig({{
  server: {{
    proxy: {{
      '/api': 'http://localhost:{port}',
    }},
  }},
}})
"""


# ---------------------------------------------------------------------------
# _is_frontend_service
# ---------------------------------------------------------------------------


def test_is_frontend_service_by_framework():
    assert _is_frontend_service("app", "vite-react") is True
    assert _is_frontend_service("app", "vue3") is True


def test_is_frontend_service_by_name():
    assert _is_frontend_service("frontend", "") is True
    assert _is_frontend_service("web-client", "") is True


def test_backend_service_not_frontend():
    assert _is_frontend_service("backend", "fastapi") is False
    assert _is_frontend_service("api", "spring-boot") is False


# ---------------------------------------------------------------------------
# _collect_declared_backend_ports
# ---------------------------------------------------------------------------


def test_collect_ports_excludes_frontend(tmp_path):
    shared = str(tmp_path / "shared")
    _services_json(shared, {
        "frontend": {"port": 3000, "framework": "vite-react"},
        "backend": {"port": 3001, "framework": "fastapi"},
    })
    ports = _collect_declared_backend_ports(shared, str(tmp_path), {})
    assert ports == {3001}


def test_collect_ports_from_consensus_and_manifest(tmp_path):
    delivery = str(tmp_path / "delivery")
    _write(
        os.path.join(delivery, "backend", "startup_manifest.json"),
        json.dumps({"services": [{"name": "backend", "port": 8080}]}),
    )
    consensus = {"repos": [
        {"name": "frontend", "framework": "vite", "port": 3000},
        {"name": "api", "framework": "django", "port": 9000},
    ]}
    ports = _collect_declared_backend_ports(None, delivery, consensus)
    assert ports == {8080, 9000}


# ---------------------------------------------------------------------------
# _check_port_contract
# ---------------------------------------------------------------------------


def test_consistent_proxy_no_output(tmp_path):
    delivery = str(tmp_path / "delivery")
    shared = str(tmp_path / "shared")
    _services_json(shared, {
        "frontend": {"port": 3000, "framework": "vite-react"},
        "backend": {"port": 3001, "framework": "fastapi"},
    })
    _write(
        os.path.join(delivery, "frontend", "vite.config.ts"),
        _VITE.format(port=3001),
    )
    assert _check_port_contract(shared, delivery, {}) == []


def test_mismatch_detected(tmp_path):
    delivery = str(tmp_path / "delivery")
    shared = str(tmp_path / "shared")
    _services_json(shared, {
        "frontend": {"port": 3000, "framework": "vite-react"},
        "backend": {"port": 3001, "framework": "fastapi"},
    })
    _write(
        os.path.join(delivery, "frontend", "vite.config.ts"),
        _VITE.format(port=3005),
    )
    issues = _check_port_contract(shared, delivery, {})
    assert len(issues) == 1
    iss = issues[0]
    assert iss["type"] == "port_contract_mismatch"
    assert iss["file"] == os.path.join("frontend", "vite.config.ts")
    assert iss["proxy_port"] == 3005
    assert iss["expected_port"] == 3001
    assert iss["expected_ports"] == [3001]
    assert "3005" in iss["message"] and "3001" in iss["message"]


def test_shorthand_proxy_mismatch_detected(tmp_path):
    # Project 729 regression: vite shorthand form, 3005 vs declared 3001.
    delivery = str(tmp_path / "delivery")
    shared = str(tmp_path / "shared")
    _services_json(shared, {
        "frontend": {"port": 3000, "framework": "vite-react"},
        "backend": {"port": 3001, "framework": "fastapi"},
    })
    _write(
        os.path.join(delivery, "frontend", "vite.config.ts"),
        _VITE_SHORTHAND.format(port=3005),
    )
    issues = _check_port_contract(shared, delivery, {})
    assert len(issues) == 1
    assert issues[0]["proxy_port"] == 3005
    assert issues[0]["expected_port"] == 3001
    assert issues[0]["file"] == os.path.join("frontend", "vite.config.ts")


def test_shorthand_proxy_consistent_no_output(tmp_path):
    delivery = str(tmp_path / "delivery")
    shared = str(tmp_path / "shared")
    _services_json(shared, {
        "frontend": {"port": 3000, "framework": "vite-react"},
        "backend": {"port": 3001, "framework": "fastapi"},
    })
    _write(
        os.path.join(delivery, "frontend", "vite.config.ts"),
        _VITE_SHORTHAND.format(port=3001),
    )
    assert _check_port_contract(shared, delivery, {}) == []


def test_object_and_shorthand_not_double_counted(tmp_path):
    # A single offending line must not be reported twice even though
    # both patterns are applied to vite files.
    delivery = str(tmp_path / "delivery")
    shared = str(tmp_path / "shared")
    _services_json(shared, {
        "backend": {"port": 3001, "framework": "fastapi"},
    })
    # Object form: the shorthand regex could also glimpse the URL, so
    # this guards the dedupe path.
    _write(
        os.path.join(delivery, "frontend", "vite.config.ts"),
        _VITE.format(port=3005),
    )
    issues = _check_port_contract(shared, delivery, {})
    assert len(issues) == 1


def test_no_backend_declaration_skips(tmp_path):
    delivery = str(tmp_path / "delivery")
    shared = str(tmp_path / "shared")
    # Only a frontend service declared → no backend port to validate.
    _services_json(shared, {
        "frontend": {"port": 3000, "framework": "vite-react"},
    })
    _write(
        os.path.join(delivery, "frontend", "vite.config.ts"),
        _VITE.format(port=3005),
    )
    assert _check_port_contract(shared, delivery, {}) == []


def test_frontend_proxy_to_its_own_declared_port_detected(tmp_path):
    """Catch a pure frontend dev server proxying back into itself."""
    delivery = str(tmp_path / "delivery")
    shared = str(tmp_path / "shared")
    _services_json(shared, {
        "frontend": {"port": 5173, "framework": "vite-react"},
    })
    _write(
        os.path.join(delivery, "vite.config.ts"),
        _VITE.format(port=5173),
    )

    issues = _check_port_contract(shared, delivery, {})

    assert len(issues) == 1
    assert issues[0]["type"] == "self_proxy"
    assert issues[0]["file"] == "vite.config.ts"
    assert issues[0]["proxy_port"] == 5173
    assert issues[0]["expected_ports"] == []
    assert issues[0]["expected_port"] is None
    assert "5173" in issues[0]["message"]


def test_frontend_proxy_to_consensus_port_detected(tmp_path):
    delivery = str(tmp_path / "delivery")
    consensus = {"repos": [{
        "name": "frontend",
        "framework": "vite-react",
        "port": 5173,
    }]}
    _write(
        os.path.join(delivery, "package.json"),
        json.dumps({
            "name": "frontend",
            "proxy": "http://localhost:5173",
        }),
    )

    issues = _check_port_contract(None, delivery, consensus)

    assert len(issues) == 1
    assert issues[0]["type"] == "self_proxy"
    assert issues[0]["proxy_port"] == 5173


def test_backend_name_containing_ui_is_not_frontend_self_proxy(tmp_path):
    delivery = str(tmp_path / "delivery")
    shared = str(tmp_path / "shared")
    _services_json(shared, {
        "build-api": {"port": 5173, "framework": "fastapi"},
    })
    _write(
        os.path.join(delivery, "vite.config.ts"),
        _VITE.format(port=5173),
    )

    assert _check_port_contract(shared, delivery, {}) == []


def test_frontend_static_public_files_without_proxy_skips(tmp_path):
    delivery = str(tmp_path / "delivery")
    shared = str(tmp_path / "shared")
    _services_json(shared, {
        "frontend": {"port": 5173, "framework": "vite-react"},
    })
    _write(
        os.path.join(delivery, "public", "api", "beans.json"),
        json.dumps([{"name": "Ethiopia"}]),
    )

    assert _check_port_contract(shared, delivery, {}) == []


def test_no_vite_config_skips(tmp_path):
    delivery = str(tmp_path / "delivery")
    shared = str(tmp_path / "shared")
    _services_json(shared, {
        "backend": {"port": 3001, "framework": "fastapi"},
    })
    os.makedirs(delivery, exist_ok=True)
    assert _check_port_contract(shared, delivery, {}) == []


def test_missing_delivery_dir_skips(tmp_path):
    assert _check_port_contract(str(tmp_path), None, {}) == []
    assert _check_port_contract(
        str(tmp_path), str(tmp_path / "nope"), {},
    ) == []


def test_package_json_proxy_mismatch(tmp_path):
    delivery = str(tmp_path / "delivery")
    shared = str(tmp_path / "shared")
    _services_json(shared, {
        "backend": {"port": 4000, "framework": "express"},
    })
    _write(
        os.path.join(delivery, "package.json"),
        json.dumps({
            "name": "app",
            "proxy": "http://localhost:5000",
        }),
    )
    issues = _check_port_contract(shared, delivery, {})
    assert len(issues) == 1
    assert issues[0]["proxy_port"] == 5000
    assert issues[0]["expected_port"] == 4000


def test_multiple_backend_ports_lists_options(tmp_path):
    delivery = str(tmp_path / "delivery")
    shared = str(tmp_path / "shared")
    _services_json(shared, {
        "auth": {"port": 3001, "framework": "fastapi"},
        "orders": {"port": 3002, "framework": "fastapi"},
    })
    _write(
        os.path.join(delivery, "frontend", "vite.config.ts"),
        _VITE.format(port=9999),
    )
    issues = _check_port_contract(shared, delivery, {})
    assert len(issues) == 1
    assert issues[0]["expected_port"] is None
    assert issues[0]["expected_ports"] == [3001, 3002]


def test_node_modules_ignored(tmp_path):
    delivery = str(tmp_path / "delivery")
    shared = str(tmp_path / "shared")
    _services_json(shared, {
        "backend": {"port": 3001, "framework": "fastapi"},
    })
    _write(
        os.path.join(
            delivery, "frontend", "node_modules", "pkg", "vite.config.js",
        ),
        _VITE.format(port=3005),
    )
    assert _check_port_contract(shared, delivery, {}) == []


# ---------------------------------------------------------------------------
# _merge_port_mismatch_into_acceptance
# ---------------------------------------------------------------------------


def _bare_orch() -> ContainerOrchestrator:
    """A no-init orchestrator instance for exercising the merge helper."""
    return ContainerOrchestrator.__new__(ContainerOrchestrator)


def test_merge_prepends_feedback_and_fatal_files():
    orch = _bare_orch()
    orch._pending_precheck_port_mismatch = [{
        "type": "port_contract_mismatch",
        "file": "frontend/vite.config.ts",
        "message": "frontend/vite.config.ts proxy target 3005 应改为 "
                   "services.json 声明的 backend 端口 3001",
    }]
    acceptance = {
        "recommendations": ["existing rec"],
        "fatal_files": ["src/other.py"],
    }
    orch._merge_port_mismatch_into_acceptance(acceptance)
    assert acceptance["recommendations"][0].startswith("[端口契约]")
    assert acceptance["recommendations"][1] == "existing rec"
    assert acceptance["fatal_files"][0] == "frontend/vite.config.ts"
    assert "src/other.py" in acceptance["fatal_files"]
    # Consumed once.
    assert orch._pending_precheck_port_mismatch == []


def test_merge_self_proxy_preserves_structured_feedback_and_fatal_file():
    orch = _bare_orch()
    orch._pending_precheck_port_mismatch = [{
        "type": "self_proxy",
        "file": "vite.config.ts",
        "line": "target: 'http://localhost:5173'",
        "proxy_port": 5173,
        "expected_ports": [],
        "expected_port": None,
        "message": "vite.config.ts proxy target 5173 points to frontend itself",
    }]
    acceptance = {"recommendations": [], "fatal_files": []}

    orch._merge_port_mismatch_into_acceptance(acceptance)

    assert acceptance == {
        "recommendations": [
            "[端口契约] vite.config.ts proxy target 5173 "
            "points to frontend itself",
        ],
        "fatal_files": ["vite.config.ts"],
    }
    assert orch._pending_precheck_port_mismatch == []


def test_merge_noop_when_clean():
    orch = _bare_orch()
    orch._pending_precheck_port_mismatch = []
    acceptance = {"recommendations": ["r"], "fatal_files": []}
    orch._merge_port_mismatch_into_acceptance(acceptance)
    assert acceptance == {"recommendations": ["r"], "fatal_files": []}


def test_merge_handles_missing_keys():
    orch = _bare_orch()
    orch._pending_precheck_port_mismatch = [{
        "file": "frontend/vite.config.ts",
        "message": "fix me",
    }]
    acceptance = {}
    orch._merge_port_mismatch_into_acceptance(acceptance)
    assert acceptance["recommendations"] == ["[端口契约] fix me"]
    assert acceptance["fatal_files"] == ["frontend/vite.config.ts"]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
