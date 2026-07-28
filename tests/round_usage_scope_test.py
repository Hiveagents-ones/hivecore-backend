"""Round-scoped usage serialization and status regression tests."""

from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APIClient

from api.models import Project
from execution.models import ExecutionRound
from execution.serializers import ExecutionRoundDetailSerializer
from execution.views import ExecutionRoundViewSet
from observability.models import UsageRecord
from tenants.models import Tenant


def _usage(*, tenant, project, span_id, tokens, cost, agent_name="agent"):
    return UsageRecord.objects.create(
        tenant=tenant,
        project=project,
        timestamp=timezone.now(),
        agentscope_project_id=str(project.id),
        agentscope_agent_id=agent_name,
        agent_name=agent_name,
        model_name="model",
        total_tokens=tokens,
        cost_usd=Decimal(str(cost)),
        span_id=span_id,
    )


def _client():
    user = get_user_model().objects.create_user(
        username="round-usage-user",
        password="unused",
    )
    client = APIClient()
    client.force_authenticate(user=user)
    return client


@pytest.mark.django_db
def test_detail_usage_fallback_is_isolated_by_round_span():
    """A zero-valued round must not inherit a concurrent round's usage."""
    tenant = Tenant.objects.create(name="usage tenant", slug="usage-detail")
    project = Project.objects.create(name="usage project", tenant=tenant)
    first = ExecutionRound.objects.create(
        tenant=tenant,
        project=project,
        round_number=1,
        requirement_text="first",
    )
    second = ExecutionRound.objects.create(
        tenant=tenant,
        project=project,
        round_number=2,
        requirement_text="second",
    )
    _usage(
        tenant=tenant,
        project=project,
        span_id=f"round_{first.id}_chunk_1",
        tokens=120,
        cost="1.20",
    )
    _usage(
        tenant=tenant,
        project=project,
        span_id=f"round_{second.id}_chunk_1",
        tokens=340,
        cost="3.40",
    )
    _usage(
        tenant=tenant,
        project=project,
        span_id="",
        tokens=999,
        cost="9.99",
        agent_name="legacy",
    )

    first_data = ExecutionRoundDetailSerializer(first).data
    second_data = ExecutionRoundDetailSerializer(second).data

    assert first_data["total_tokens"] == 120
    assert first_data["total_cost_usd"] == 1.2
    assert first_data["total_llm_calls"] == 1
    assert second_data["total_tokens"] == 340
    assert second_data["total_cost_usd"] == 3.4
    assert second_data["total_llm_calls"] == 1


@pytest.mark.django_db
def test_detail_usage_without_round_span_stays_zero_for_legacy_project_rows():
    """Unscoped legacy project records cannot safely be assigned to a round."""
    tenant = Tenant.objects.create(name="legacy tenant", slug="usage-legacy")
    project = Project.objects.create(name="legacy project", tenant=tenant)
    execution_round = ExecutionRound.objects.create(
        tenant=tenant,
        project=project,
        round_number=1,
        requirement_text="legacy",
    )
    _usage(
        tenant=tenant,
        project=project,
        span_id="",
        tokens=999,
        cost="9.99",
        agent_name="legacy",
    )

    data = ExecutionRoundDetailSerializer(execution_round).data

    assert data["total_tokens"] == 0
    assert data["total_cost_usd"] == 0.0
    assert data["total_llm_calls"] == 0


@pytest.mark.django_db
def test_status_usage_isolated_from_later_concurrent_rounds():
    """Timestamp overlap must not leak another round into status usage."""
    tenant = Tenant.objects.create(name="status tenant", slug="usage-status")
    project = Project.objects.create(name="status project", tenant=tenant)
    started_at = timezone.now()
    first = ExecutionRound.objects.create(
        tenant=tenant,
        project=project,
        round_number=1,
        requirement_text="first",
        started_at=started_at,
        status="running",
    )
    second = ExecutionRound.objects.create(
        tenant=tenant,
        project=project,
        round_number=2,
        requirement_text="second",
        started_at=started_at,
        status="running",
    )
    _usage(
        tenant=tenant,
        project=project,
        span_id=f"round_{first.id}_chunk_1",
        tokens=120,
        cost="1.20",
    )
    _usage(
        tenant=tenant,
        project=project,
        span_id=f"round_{second.id}_chunk_1",
        tokens=340,
        cost="3.40",
    )

    with patch.object(
        ExecutionRoundViewSet,
        "get_queryset",
        lambda self: ExecutionRound.objects.all(),
    ):
        response = _client().get(
            f"/api/v1/execution/rounds/{first.id}/status/"
        )

    assert response.status_code == 200
    assert response.json()["usage"] == {
        "total_tokens": 120,
        "total_cost_usd": 1.2,
        "total_llm_calls": 0,
    }


@pytest.mark.django_db
def test_agent_usage_without_round_span_does_not_fallback_to_project():
    """Per-agent usage must not expose unrelated legacy project totals."""
    tenant = Tenant.objects.create(name="agent tenant", slug="usage-agent")
    project = Project.objects.create(name="agent project", tenant=tenant)
    execution_round = ExecutionRound.objects.create(
        tenant=tenant,
        project=project,
        round_number=1,
        requirement_text="agent",
    )
    _usage(
        tenant=tenant,
        project=project,
        span_id="",
        tokens=999,
        cost="9.99",
        agent_name="unrelated agent",
    )

    with patch.object(
        ExecutionRoundViewSet,
        "get_queryset",
        lambda self: ExecutionRound.objects.all(),
    ):
        response = _client().get(
            f"/api/v1/execution/rounds/{execution_round.id}/agent-usage/"
        )

    assert response.status_code == 200
    assert response.json() == {"agents": [], "round_total_cost": 0.0}


@pytest.mark.django_db
def test_agent_usage_total_cost_falls_back_to_round_scoped_records():
    """A zero stored total uses this round's records, not the project total."""
    tenant = Tenant.objects.create(name="cost tenant", slug="usage-cost")
    project = Project.objects.create(name="cost project", tenant=tenant)
    execution_round = ExecutionRound.objects.create(
        tenant=tenant,
        project=project,
        round_number=1,
        requirement_text="cost",
        total_cost_usd=0,
    )
    _usage(
        tenant=tenant,
        project=project,
        span_id=f"round_{execution_round.id}_agent_a1_1",
        tokens=120,
        cost="4.20",
        agent_name="scoped agent",
    )
    _usage(
        tenant=tenant,
        project=project,
        span_id="",
        tokens=999,
        cost="9.99",
        agent_name="unrelated agent",
    )

    with patch.object(
        ExecutionRoundViewSet,
        "get_queryset",
        lambda self: ExecutionRound.objects.all(),
    ):
        response = _client().get(
            f"/api/v1/execution/rounds/{execution_round.id}/agent-usage/"
        )

    assert response.status_code == 200
    assert response.json()["round_total_cost"] == 4.2
