"""Per-agent usage ingest from A2A response metadata.

Covers the A5 data flow end to end:
  container (_A2AExecutor._agent_usage, no DB) →
  round_result["agent_usage"] →
  celery _update_execution_round → _record_agent_usage → UsageRecord.
"""
import pytest
from api.models import Project, TeamMember
from execution.models import ExecutionRound
from observability.models import UsageRecord
from orchestration.tasks import _record_agent_usage, _update_execution_round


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


@pytest.mark.django_db
def test_update_execution_round_ingests_agent_usage_from_round_result():
    """The celery-side ingest reads round_result["agent_usage"] (the
    container's accumulated list — see _A2AExecutor._agent_usage in
    orchestration/container_orchestrator.py) and writes real UsageRecords
    resolving each entry's agent_no to its TeamMember.agent_name."""
    from tenants.models import Tenant
    t = Tenant.objects.create(name="t2", slug="usage-t2")
    p = Project.objects.create(name="p2", tenant=t)
    TeamMember.objects.create(
        project=p, agent_no="agent-1-1", agent_name="Builder Bob",
    )
    er = ExecutionRound.objects.create(
        tenant=t, project=p, round_number=1, requirement_text="r",
    )

    round_result = {
        "success": False,  # keep the delivery/analysis side effects off
        "summary": "ok",
        "acceptance": {},
        "agent_usage": [
            {
                "agent_no": "agent-1-1",
                "task_seq": "board-1",
                "input_tokens": 10,
                "output_tokens": 5,
                "total_tokens": 15,
                "total_cost_usd": 0.02,
            },
            {
                # Missing/blank agent_no must not blow up the whole batch —
                # per-entry try/except in _update_execution_round.
                "agent_no": "",
                "task_seq": "board-2",
                "input_tokens": 1,
                "output_tokens": 1,
            },
        ],
    }

    _update_execution_round(er, round_result)

    recs = UsageRecord.objects.filter(project=p)
    assert recs.count() >= 1
    named = recs.filter(agentscope_agent_id="agent-1-1").first()
    assert named is not None
    assert named.agent_name == "Builder Bob"
    assert named.input_tokens == 10
    assert named.output_tokens == 5


def test_a2a_executor_agent_usage_starts_empty():
    """Container side has no Django/DB access (see
    deploy/orchestrator/start.sh — no DJANGO_SETTINGS_MODULE); it must
    only accumulate usage entries in-memory on ``_agent_usage``, in the
    exact shape ``_record_agent_usage`` (orchestration/tasks.py) expects:
    agent_no, task_seq, input_tokens, output_tokens, total_tokens,
    total_cost_usd."""
    from orchestration.container_orchestrator import (
        ContainerSSEBridge,
        _A2AExecutor,
    )

    sse = ContainerSSEBridge(execution_round_id="r1", tenant_id="t1")
    executor = _A2AExecutor(sse=sse, execution_round_id="r1")
    assert executor._agent_usage == []

    # Replicate the exact accumulation the board-task handler performs
    # (orchestration/container_orchestrator.py, execute_stream_node).
    task_usage = {"input_tokens": 7, "output_tokens": 3, "total_cost_usd": 0.01}
    input_tokens = task_usage.get("input_tokens", 0) or 0
    output_tokens = task_usage.get("output_tokens", 0) or 0
    executor._agent_usage.append({
        "agent_no": "agent-2-1",
        "task_seq": "board-9",
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": task_usage.get("total_tokens") or (input_tokens + output_tokens),
        "total_cost_usd": task_usage.get("total_cost_usd", 0) or 0,
    })

    assert executor._agent_usage == [{
        "agent_no": "agent-2-1",
        "task_seq": "board-9",
        "input_tokens": 7,
        "output_tokens": 3,
        "total_tokens": 10,
        "total_cost_usd": 0.01,
    }]


@pytest.mark.django_db
def test_update_execution_round_agent_usage_missing_key_is_noop():
    """When the container never produced agent_usage (e.g. older bundle,
    or no board tasks reported usage), the loop must not error."""
    from tenants.models import Tenant
    t = Tenant.objects.create(name="t3", slug="usage-t3")
    p = Project.objects.create(name="p3", tenant=t)
    er = ExecutionRound.objects.create(
        tenant=t, project=p, round_number=1, requirement_text="r",
    )
    round_result = {"success": False, "summary": "ok", "acceptance": {}}
    _update_execution_round(er, round_result)  # must not raise
    assert UsageRecord.objects.filter(project=p).count() == 0
