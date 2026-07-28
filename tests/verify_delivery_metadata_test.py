"""Verify-deliver tasks must carry their real template completion gate."""

from orchestration.agent_templates import get_completion_gate
from orchestration.container_orchestrator import (
    _build_fix_verify_delivery_task,
    _build_verify_delivery_task,
)


def test_normal_verify_task_carries_frontend_completion_gate():
    task, _dependencies = _build_verify_delivery_task(
        ["frontend"],
        "frontend-a",
        [{"task_id": "frontend-a/build", "status": "completed"}],
        completed={"frontend-a/build"},
        template="code-frontend",
    )

    assert (task.get("metadata") or {}).get(
        "completion_gate"
    ) == get_completion_gate("code-frontend")


def test_fix_verify_task_carries_backend_gate_and_safe_service_prompt():
    task = _build_fix_verify_delivery_task("backend-a", "code-backend")

    assert task["task_id"] == "backend-a/fix-verify-deliver"
    assert task["metadata"]["completion_gate"] == get_completion_gate(
        "code-backend"
    )
    assert "runner 工作区" in task["description"]
    assert "svc-start" in task["description"]
    assert "fuser" not in task["description"]
    assert "nohup" not in task["description"]
