"""Regression tests for terminal orchestrator callback cleanup."""

from decimal import Decimal
from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from api.models import Project
from execution.models import ExecutionArtifact, ExecutionRound
from execution.views import OrchestratorCallbackView
from tenants.models import Tenant


@pytest.mark.django_db
def test_failed_terminal_callback_cleans_up_without_reprocessing(
    monkeypatch,
):
    """A late callback must clean the failed ECI without replaying results."""
    tenant = Tenant.objects.create(
        name="Terminal Callback Tenant",
        slug="terminal-callback-tenant",
    )
    project = Project.objects.create(name="Round 15", tenant=tenant)
    execution_round = ExecutionRound.objects.create(
        tenant=tenant,
        project=project,
        round_number=15,
        status="failed",
        execution_phase="failed",
        summary="existing summary",
        error_message="用户拒绝了执行前确认",
        total_tokens=321,
        total_cost_usd=Decimal("1.234567"),
        total_llm_calls=7,
        ecs_context={"container_group_id": "eci-round-15"},
    )
    ExecutionArtifact.objects.create(
        tenant=tenant,
        execution_round=execution_round,
        file_path="existing.txt",
        file_name="existing.txt",
        content="must remain unchanged",
    )
    monkeypatch.setenv("KEEP_FAILED_CONTAINER_MINUTES", "0")

    client = APIClient()
    payload = {
        "execution_round_id": str(execution_round.id),
        "tenant_id": str(tenant.id),
        "project_id": str(project.id),
        "success": False,
        "exit_code": 1,
        "preview_ready": False,
    }

    with (
        patch.object(
            OrchestratorCallbackView,
            "_container_in_standby",
            return_value=False,
        ),
        patch.object(
            OrchestratorCallbackView,
            "_delete_eci_container",
        ) as delete_container,
        patch(
            "orchestration.tasks._read_container_result_cloud",
            side_effect=AssertionError("terminal callback reread result"),
        ),
        patch(
            "orchestration.tasks._update_execution_round",
            side_effect=AssertionError("terminal callback reprocessed result"),
        ),
    ):
        first = client.post(
            "/api/v1/execution/orchestrator-callback/",
            payload,
            format="json",
        )
        second = client.post(
            "/api/v1/execution/orchestrator-callback/",
            payload,
            format="json",
        )

    assert first.status_code == 200
    assert first.json() == {"status": "ignored", "reason": "failed"}
    assert second.status_code == 200
    assert second.json() == {"status": "ignored", "reason": "failed"}
    assert delete_container.call_args_list == [
        (("eci-round-15",), {}),
        (("eci-round-15",), {}),
    ]

    execution_round.refresh_from_db()
    assert execution_round.status == "failed"
    assert execution_round.execution_phase == "failed"
    assert execution_round.summary == "existing summary"
    assert execution_round.error_message == "用户拒绝了执行前确认"
    assert execution_round.total_tokens == 321
    assert execution_round.total_cost_usd == Decimal("1.234567")
    assert execution_round.total_llm_calls == 7
    assert execution_round.ecs_context == {
        "container_group_id": "eci-round-15",
    }
    assert list(
        execution_round.artifacts.values_list(
            "file_path",
            "content",
        )
    ) == [("existing.txt", "must remain unchanged")]
