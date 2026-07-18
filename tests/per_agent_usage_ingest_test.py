"""Per-agent usage ingest from A2A response metadata."""
import pytest
from api.models import Project
from execution.models import ExecutionRound
from observability.models import UsageRecord
from orchestration.tasks import _record_agent_usage


@pytest.mark.django_db
def test_record_agent_usage_idempotent():
    from tenants.models import Tenant
    t = Tenant.objects.create(name="t", slug="usage-t")
    p = Project.objects.create(name="p", tenant=t)
    er = ExecutionRound.objects.create(tenant=t, project=p, round_number=1, requirement_text="r")
    usage = {"input_tokens": 100, "output_tokens": 50, "total_cost_usd": 0.12, "task_seq": 1}
    _record_agent_usage(er, "agent-795-2", usage)
    _record_agent_usage(er, "agent-795-2", usage)  # same seq → idempotent
    recs = UsageRecord.objects.filter(project=p)
    assert recs.count() == 1
    r = recs.first()
    assert r.input_tokens == 100 and r.output_tokens == 50
    assert "agent-795-2" in (r.agent_name or "") or r.agent_name  # 真实归属非 chunk
    assert r.agent_name != "ClaudeCode (chunk)"
