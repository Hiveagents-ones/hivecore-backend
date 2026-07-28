# -*- coding: utf-8 -*-
"""Subtask completion-gate: template declaration + orchestrator injection.

Verifies the mechanism-layer contract:
- code templates declare a non-empty COMPLETION_GATE; design/research
  and unknown templates return "" (no gate).
- the declared gate shell scripts are POSIX-valid and carry the
  domain checks (import smoke + route/health probing for backend,
  homepage/build for frontend).
- the orchestrator stamps the template's gate onto a dispatched
  subtask's metadata.completion_gate, and only for code roles.
"""
import http.server
import json
import shutil
import socket
import subprocess
import threading

import pytest

from orchestration.agent_templates import (
    get_completion_gate,
    get_plan_guidance,
    list_templates,
)


def _run_gate(template: str, cwd, env_extra: dict) -> subprocess.CompletedProcess:
    """Run a template's completion-gate shell in ``cwd`` with extra env."""
    import os

    env = dict(os.environ)
    env.update(env_extra)
    return subprocess.run(
        ["bash", "-c", get_completion_gate(template)],
        cwd=str(cwd), env=env, text=True, capture_output=True,
    )


class _OKHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.end_headers()

    def log_message(self, *a, **k):  # silence request logging
        pass


def _serving_port() -> tuple[int, "http.server.HTTPServer"]:
    """Start a throwaway HTTP server on a free port; return (port, server)."""
    srv = http.server.HTTPServer(("127.0.0.1", 0), _OKHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return port, srv


def test_code_templates_declare_gate():
    assert get_completion_gate("code-backend")
    assert get_completion_gate("code-frontend")


def test_non_code_templates_have_no_gate():
    assert get_completion_gate("design") == ""
    assert get_completion_gate("research") == ""


def test_unknown_template_returns_empty():
    assert get_completion_gate("does-not-exist") == ""


def test_all_templates_resolvable():
    # get_completion_gate must never raise for any registered template.
    for name in list_templates():
        assert isinstance(get_completion_gate(name), str)


def test_backend_gate_has_domain_checks():
    gate = get_completion_gate("code-backend")
    # import smoke + service/route health are the domain content.
    assert "py_compile" in gate
    assert "curl" in gate
    assert "MY_SERVICE_PORT" in gate
    assert "404)" in gate
    assert "5*)" in gate
    assert "000)" in gate  # service-not-listening (round a26d3d6f symptom)


def test_frontend_gate_has_domain_checks():
    gate = get_completion_gate("code-frontend")
    assert "MY_SERVICE_PORT" in gate
    assert "npm run build" in gate or "curl" in gate


@pytest.mark.parametrize("template", ["code-backend", "code-frontend"])
def test_code_plan_guidance_requires_runner_relative_startup_cwd(template):
    guidance = get_plan_guidance(template)
    assert "runner 工作区" in guidance
    assert "/workspace" in guidance
    assert "绝对路径" in guidance


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash unavailable")
@pytest.mark.parametrize("template", ["code-backend", "code-frontend"])
def test_gate_is_valid_posix_shell(template):
    gate = get_completion_gate(template)
    proc = subprocess.run(
        ["bash", "-n"], input=gate, text=True,
        capture_output=True,
    )
    assert proc.returncode == 0, (
        f"{template} gate has shell syntax error: {proc.stderr}"
    )


def test_orchestrator_stamps_gate_onto_code_subtask_metadata():
    # Mirror the metadata-build logic in
    # container_orchestrator._execute_task_graph without spinning up
    # the full orchestrator: config_map maps agent_id -> template, and
    # the gate is looked up from the template registry.
    config_map = {
        "be-1": {"agent_id": "be-1", "template": "code-backend"},
        "fe-1": {"agent_id": "fe-1", "template": "code-frontend"},
        "ux-1": {"agent_id": "ux-1", "template": "design"},
    }

    def build_meta(agent_id: str) -> dict:
        task_meta: dict[str, str] = {}
        tmpl = (config_map.get(agent_id, {}) or {}).get("template", "")
        if tmpl:
            gate = get_completion_gate(tmpl)
            if gate:
                task_meta["completion_gate"] = gate
        return task_meta

    assert "completion_gate" in build_meta("be-1")
    assert "completion_gate" in build_meta("fe-1")
    # design role gets no gate → key absent.
    assert "completion_gate" not in build_meta("ux-1")


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash unavailable")
def test_backend_gate_empty_contract_degrades_but_probes(tmp_path):
    # No api_spec.json (the v169 R1 case: contract published late, so the
    # gate sees no paths). The curl loop must be skipped with a WARNING,
    # but a live root probe must still pass — not a trivial zero-iteration
    # pass. A live server → rc=0.
    port, srv = _serving_port()
    try:
        proc = _run_gate(
            "code-backend", tmp_path, {"MY_SERVICE_PORT": str(port)},
        )
    finally:
        srv.shutdown()
    assert "no contract paths" in proc.stdout
    assert "WARNING" in proc.stdout
    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash unavailable")
def test_backend_gate_empty_contract_still_catches_dead_service(tmp_path):
    # Empty contract must NOT trivially pass: with no service listening the
    # root health probe returns 000 → gate fails.
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        dead_port = s.getsockname()[1]  # closed as soon as the with exits
    proc = _run_gate(
        "code-backend", tmp_path, {"MY_SERVICE_PORT": str(dead_port)},
    )
    assert "WARNING" in proc.stdout
    assert proc.returncode == 1, proc.stdout + proc.stderr


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash unavailable")
def test_frontend_gate_no_build_script_degrades(tmp_path):
    # package.json without a build script must degrade to a WARNING + pass
    # instead of hard-failing on `npm run build`.
    (tmp_path / "package.json").write_text(
        '{"name": "x", "scripts": {"dev": "vite"}}', encoding="utf-8",
    )
    proc = _run_gate("code-frontend", tmp_path, {})  # MY_SERVICE_PORT unset
    assert "no build script" in proc.stdout
    assert "WARNING" in proc.stdout
    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash unavailable")
@pytest.mark.parametrize("template", ["code-backend", "code-frontend"])
def test_code_gate_rejects_absolute_cwd_from_exact_agent_manifest(
    tmp_path, template,
):
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    (shared_dir / "startup_agent-1.json").write_text(
        json.dumps({
            "services": [{
                "name": template,
                "cwd": "/workspace",
            }],
        }),
        encoding="utf-8",
    )
    port, srv = _serving_port()
    try:
        proc = _run_gate(
            template,
            tmp_path,
            {
                "AGENT_ID": "agent-1",
                "HIVECORE_SHARED_DIR": str(shared_dir),
                "MY_SERVICE_PORT": str(port),
            },
        )
    finally:
        srv.shutdown()

    assert "cwd" in (proc.stdout + proc.stderr).lower()
    assert proc.returncode == 1, proc.stdout + proc.stderr


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash unavailable")
@pytest.mark.parametrize("template", ["code-backend", "code-frontend"])
def test_code_gate_accepts_dot_cwd_from_exact_agent_manifest(
    tmp_path, template,
):
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    (shared_dir / "startup_agent-1.json").write_text(
        json.dumps({
            "services": [{
                "name": template,
                "cwd": ".",
            }],
        }),
        encoding="utf-8",
    )
    port, srv = _serving_port()
    try:
        proc = _run_gate(
            template,
            tmp_path,
            {
                "AGENT_ID": "agent-1",
                "HIVECORE_SHARED_DIR": str(shared_dir),
                "MY_SERVICE_PORT": str(port),
            },
        )
    finally:
        srv.shutdown()

    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash unavailable")
@pytest.mark.parametrize("template", ["code-backend", "code-frontend"])
def test_code_gate_defaults_missing_startup_cwd_to_dot(tmp_path, template):
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    (shared_dir / "startup_agent-1.json").write_text(
        json.dumps({
            "services": [{
                "name": template,
            }],
        }),
        encoding="utf-8",
    )
    port, srv = _serving_port()
    try:
        proc = _run_gate(
            template,
            tmp_path,
            {
                "AGENT_ID": "agent-1",
                "HIVECORE_SHARED_DIR": str(shared_dir),
                "MY_SERVICE_PORT": str(port),
            },
        )
    finally:
        srv.shutdown()

    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash unavailable")
@pytest.mark.parametrize("template", ["code-backend", "code-frontend"])
@pytest.mark.parametrize("invalid_cwd", ["", "../sibling", "app/../backend"])
def test_code_gate_rejects_empty_or_parent_startup_cwd(
    tmp_path, template, invalid_cwd,
):
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    (shared_dir / "startup_agent-1.json").write_text(
        json.dumps({
            "services": [{
                "name": template,
                "cwd": invalid_cwd,
            }],
        }),
        encoding="utf-8",
    )
    port, srv = _serving_port()
    try:
        proc = _run_gate(
            template,
            tmp_path,
            {
                "AGENT_ID": "agent-1",
                "HIVECORE_SHARED_DIR": str(shared_dir),
                "MY_SERVICE_PORT": str(port),
            },
        )
    finally:
        srv.shutdown()

    assert proc.returncode == 1, proc.stdout + proc.stderr


def test_orchestrator_injection_present_in_source():
    # Guard against a silent removal of the injection at the dispatch
    # site (the wiring the unit above only simulates).
    import orchestration.container_orchestrator as co
    import inspect

    src = inspect.getsource(co.ContainerOrchestrator._execute_task_graph)
    assert "get_completion_gate" in src
    assert "completion_gate" in src
