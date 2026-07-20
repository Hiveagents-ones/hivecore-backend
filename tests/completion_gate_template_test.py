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
import shutil
import subprocess

import pytest

from orchestration.agent_templates import (
    get_completion_gate,
    list_templates,
)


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


def test_orchestrator_injection_present_in_source():
    # Guard against a silent removal of the injection at the dispatch
    # site (the wiring the unit above only simulates).
    import orchestration.container_orchestrator as co
    import inspect

    src = inspect.getsource(co.ContainerOrchestrator._execute_task_graph)
    assert "get_completion_gate" in src
    assert "completion_gate" in src
