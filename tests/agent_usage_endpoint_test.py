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
                                       requirement_text="r", total_cost_usd=5)
    for name, cost in [("前端 Agent", 2), ("前端 Agent", 1), ("ClaudeCode (chunk)", 2)]:
        UsageRecord.objects.create(tenant=t, project=p, timestamp=timezone.now(),
                                   agent_name=name, model_name="m", cost_usd=cost)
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
    assert body["round_total_cost"] == 5.0
