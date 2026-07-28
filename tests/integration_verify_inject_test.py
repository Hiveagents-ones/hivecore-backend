# -*- coding: utf-8 -*-
"""v108 T1 — integration-verify subtask injection for code agents.

`_inject_integration_verify_subtask` appends a final subtask that:
- Starts the agent's own service via `svc-start`
- Curls every endpoint in `/workspace/shared/contracts/api_spec.json`
  to flag 404s (drift) before R1 end
- For frontend, also cross-checks peer services via
  `/workspace/shared/services.json`

Called from ``_run_consensus`` after the R4 plan is built and before
the R5 fine-dep phase, so the extra subtask participates in the rest of
the orchestration lifecycle (fine-dep declarations, board push, etc.).

These tests pin the contract: only code-frontend / code-backend
templates get the subtask, it is always last, it has the expected id,
and the helper is idempotent.
"""

from orchestration.container_orchestrator import (
    _inject_integration_verify_subtask,
)


def test_frontend_plan_gets_integration_verify_last():
    plan = {
        "template": "code-frontend",
        "subtasks": [{"id": "s1"}, {"id": "s2"}],
    }
    result = _inject_integration_verify_subtask(plan, "Agent-1")
    assert result["subtasks"][-1]["id"] == "integration-verify-frontend"
    desc = result["subtasks"][-1]["description"]
    assert "svc-start" in desc
    assert "curl" in desc


def test_backend_plan_gets_integration_verify():
    plan = {"template": "code-backend", "subtasks": [{"id": "s1"}]}
    result = _inject_integration_verify_subtask(plan, "Agent-2")
    assert result["subtasks"][-1]["id"] == "integration-verify-backend"
    desc = result["subtasks"][-1]["description"]
    assert "svc-start" in desc
    assert "curl" in desc


def test_verify_subtask_inherits_locked_service_contract():
    plan = {
        "template": "code-frontend",
        "subtasks": [{
            "id": "s1",
            "target_service": "frontend",
            "deployment_effect": "modify_existing",
        }],
    }

    result = _inject_integration_verify_subtask(plan, "Agent-1")
    verify = result["subtasks"][-1]

    assert verify["target_service"] == "frontend"
    assert verify["deployment_effect"] == "none"


def test_design_plan_no_integration_verify():
    plan = {"template": "design", "subtasks": [{"id": "s1"}]}
    result = _inject_integration_verify_subtask(plan, "Agent-3")
    assert not any(
        "integration-verify" in (s.get("id") or "")
        for s in result["subtasks"]
    )


def test_qa_plan_no_integration_verify():
    plan = {"template": "qa", "subtasks": [{"id": "s1"}]}
    result = _inject_integration_verify_subtask(plan, "Agent-4")
    assert not any(
        "integration-verify" in (s.get("id") or "")
        for s in result["subtasks"]
    )


def test_idempotent_already_has_verify():
    plan = {
        "template": "code-frontend",
        "subtasks": [{"id": "integration-verify-frontend"}],
    }
    result = _inject_integration_verify_subtask(plan, "Agent-1")
    count = sum(
        1
        for s in result["subtasks"]
        if (s.get("id") or "").startswith("integration-verify")
    )
    assert count == 1


def test_empty_subtasks_ok():
    plan = {"template": "code-frontend", "subtasks": []}
    result = _inject_integration_verify_subtask(plan, "Agent-1")
    assert len(result["subtasks"]) == 1
    assert result["subtasks"][0]["id"] == "integration-verify-frontend"


def test_missing_subtasks_field_ok():
    """Plan without a ``subtasks`` key should still get the verify step."""
    plan = {"template": "code-backend"}
    result = _inject_integration_verify_subtask(plan, "Agent-5")
    assert result["subtasks"][-1]["id"] == "integration-verify-backend"


def test_non_dict_plan_is_passthrough():
    """Defensive: helper must not crash on malformed plan shapes."""
    assert _inject_integration_verify_subtask(None, "A") is None
    assert _inject_integration_verify_subtask("not-a-plan", "A") == (
        "not-a-plan"
    )


def test_unknown_template_noop():
    plan = {"template": "some-future-template", "subtasks": [{"id": "s1"}]}
    result = _inject_integration_verify_subtask(plan, "Agent-6")
    assert result["subtasks"] == [{"id": "s1"}]


def test_preserves_existing_subtasks_order():
    plan = {
        "template": "code-frontend",
        "subtasks": [
            {"id": "s1", "description": "first"},
            {"id": "s2", "description": "second"},
        ],
    }
    result = _inject_integration_verify_subtask(plan, "Agent-7")
    assert [s["id"] for s in result["subtasks"]] == [
        "s1",
        "s2",
        "integration-verify-frontend",
    ]
