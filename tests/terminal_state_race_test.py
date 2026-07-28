"""Regression tests for terminal ExecutionRound state races."""

from decimal import Decimal
from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from api.models import Project
from execution.models import ExecutionRound
from orchestration.tasks import _update_execution_round
from tenants.models import Tenant, WalletTransaction


def _make_round(*, slug: str) -> ExecutionRound:
    tenant = Tenant.objects.create(
        name=f"Tenant {slug}",
        slug=slug,
        wallet_balance=Decimal("20.00"),
        credits_balance=200,
    )
    project = Project.objects.create(name=f"Project {slug}", tenant=tenant)
    return ExecutionRound.objects.create(
        tenant=tenant,
        project=project,
        status="running",
        execution_phase="agents_running",
    )


@pytest.mark.django_db(transaction=True)
def test_stale_completion_cannot_overwrite_cancelled_round():
    """A callback's stale instance must not resurrect a cancelled round."""
    execution_round = _make_round(slug="stale-completion")
    stale_callback_round = ExecutionRound.objects.get(pk=execution_round.pk)
    cancelling_round = ExecutionRound.objects.get(pk=execution_round.pk)

    assert cancelling_round.cancel() is True
    assert stale_callback_round.complete("stale completion") is False

    execution_round.refresh_from_db()
    assert execution_round.status == "cancelled"
    assert execution_round.execution_phase == "cancelled"
    assert execution_round.summary == ""


@pytest.mark.django_db(transaction=True)
def test_stale_failure_cannot_overwrite_cancelled_round():
    """A stale error callback must not replace cancellation with failure."""
    execution_round = _make_round(slug="stale-failure")
    stale_callback_round = ExecutionRound.objects.get(pk=execution_round.pk)
    cancelling_round = ExecutionRound.objects.get(pk=execution_round.pk)

    assert cancelling_round.cancel() is True
    assert stale_callback_round.fail("stale failure") is False

    execution_round.refresh_from_db()
    assert execution_round.status == "cancelled"
    assert execution_round.execution_phase == "cancelled"
    assert execution_round.error_message == ""


@pytest.mark.django_db(transaction=True)
def test_cancel_during_orchestrator_callback_stops_post_processing():
    """A cancellation committed during cloud I/O must stop all settlement."""
    execution_round = _make_round(slug="callback-cancel")
    result = {
        "success": True,
        "summary": "stale delivery",
        "usage": {
            "input_tokens": 100,
            "output_tokens": 50,
            "total_cost_usd": 3,
        },
        "file_details": [
            {
                "path": "stale.txt",
                "s3_key": "deliveries/stale.txt",
            },
        ],
    }

    def cancel_then_return_result(*_args):
        concurrent = ExecutionRound.objects.get(pk=execution_round.pk)
        assert concurrent.cancel() is True
        return result

    with (
        patch(
            "orchestration.tasks._read_container_result_cloud",
            side_effect=cancel_then_return_result,
        ),
        patch(
            "execution.views._ingest_observability_jsonl",
        ) as ingest_observability,
        patch("orchestration.sse_bridge.SSEBridge") as sse_bridge,
    ):
        response = APIClient().post(
            "/api/v1/execution/orchestrator-callback/",
            {
                "execution_round_id": str(execution_round.id),
                "tenant_id": str(execution_round.tenant_id),
                "project_id": str(execution_round.project_id),
                "success": True,
                "preview_ready": False,
            },
            format="json",
        )

    assert response.status_code == 200
    assert response.json() == {"status": "ignored", "reason": "cancelled"}
    ingest_observability.assert_not_called()
    sse_bridge.assert_not_called()

    execution_round.refresh_from_db()
    execution_round.project.refresh_from_db()
    assert execution_round.status == "cancelled"
    assert execution_round.summary == ""
    assert execution_round.artifacts.count() == 0
    assert execution_round.project.status != "completed"
    assert WalletTransaction.objects.filter(
        execution_round=execution_round,
    ).count() == 0


@pytest.mark.django_db(transaction=True)
def test_terminal_update_refuses_cancelled_round_before_settlement():
    """The updater itself must reject a stale cancelled-round instance."""
    execution_round = _make_round(slug="direct-cancel")
    stale_callback_round = ExecutionRound.objects.get(pk=execution_round.pk)
    assert execution_round.cancel() is True

    with patch(
        "orchestration.tasks._deduct_ecs_cost",
        side_effect=AssertionError("cancelled round reached settlement"),
    ):
        applied = _update_execution_round(
            stale_callback_round,
            {"success": True, "summary": "must not persist"},
        )

    assert applied is False
    execution_round.refresh_from_db()
    assert execution_round.status == "cancelled"
    assert execution_round.summary == ""
