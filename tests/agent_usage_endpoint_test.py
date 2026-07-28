"""Round agent-usage aggregation endpoint."""
import pytest
from unittest.mock import patch
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient
from api.models import Project
from execution.models import ExecutionRound
from observability.models import UsageRecord
from django.utils import timezone


@pytest.mark.django_db
def test_agent_usage_grouping():
    from tenants.models import Tenant
    User = get_user_model()
    u = User.objects.create(username="u-agent-usage", password="x")
    t = Tenant.objects.create(name="t", slug="au-t")
    p = Project.objects.create(name="p", tenant=t)
    er = ExecutionRound.objects.create(tenant=t, project=p, round_number=1,
                                       requirement_text="r", total_cost_usd=7)
    for seq, (name, cost) in enumerate(
        [("前端 Agent", 2), ("前端 Agent", 1), ("ClaudeCode (chunk)", 2)],
        start=1,
    ):
        UsageRecord.objects.create(
            tenant=t,
            project=p,
            timestamp=timezone.now(),
            agent_name=name,
            model_name="m",
            cost_usd=cost,
            span_id=f"round_{er.id}_agent_a1_{seq}",
        )
    from execution.views import ExecutionRoundViewSet
    client = APIClient()
    client.force_authenticate(user=u)
    with patch.object(ExecutionRoundViewSet, "get_queryset",
                      lambda self: ExecutionRound.objects.all()):
        resp = client.get(f"/api/v1/execution/rounds/{er.id}/agent-usage/")
    assert resp.status_code == 200
    body = resp.json()
    names = {a["agent_name"]: a["cost"] for a in body["agents"]}
    assert names["前端 Agent"] == 3.0 and names["团队共用"] == 2.0
    # A persisted non-zero round total remains authoritative over record sums.
    assert body["round_total_cost"] == 7.0


@pytest.mark.django_db
def test_agent_usage_is_scoped_to_round_span():
    """Verify unscoped project records never enter round agent usage."""
    from tenants.models import Tenant
    User = get_user_model()
    u = User.objects.create(username="u-span-scoped", password="x")
    t = Tenant.objects.create(name="t-span", slug="au-span")
    p = Project.objects.create(name="p-span", tenant=t)
    er = ExecutionRound.objects.create(tenant=t, project=p, round_number=1,
                                       requirement_text="r", total_cost_usd=5)
    # Span-scoped records (should be included)
    UsageRecord.objects.create(
        tenant=t, project=p, timestamp=timezone.now(),
        agent_name="前端 Agent", model_name="m", cost_usd=2,
        span_id=f"round_{er.id}_agent_a1_1"
    )
    UsageRecord.objects.create(
        tenant=t, project=p, timestamp=timezone.now(),
        agent_name="后端 Agent", model_name="m", cost_usd=3,
        span_id=f"round_{er.id}_agent_a2_1"
    )
    # Project-level record without span_id must always be excluded.
    UsageRecord.objects.create(
        tenant=t, project=p, timestamp=timezone.now(),
        agent_name="幽灵 Agent", model_name="m", cost_usd=99
    )
    from execution.views import ExecutionRoundViewSet
    client = APIClient()
    client.force_authenticate(user=u)
    with patch.object(ExecutionRoundViewSet, "get_queryset",
                      lambda self: ExecutionRound.objects.all()):
        resp = client.get(f"/api/v1/execution/rounds/{er.id}/agent-usage/")
    assert resp.status_code == 200
    body = resp.json()
    names = {a["agent_name"]: a["cost"] for a in body["agents"]}
    # Verify span-scoped records are included
    assert names["前端 Agent"] == 2.0
    assert names["后端 Agent"] == 3.0
    # Verify the unscoped project record is excluded.
    assert "幽灵 Agent" not in names
