"""C1: AgentCollaboration.phase field + ingest passthrough + consensus
JSON→human summary.

Companion to tests/agent_collab_tag_test.py (tag field / list filter);
mirrors its style for the new ``phase`` field and adds unit coverage for
``orchestration.container_orchestrator._summarize_consensus_json``.
"""
import pytest
from api.models import Project, AgentCollaboration, TeamMember


@pytest.mark.django_db
def test_phase_default_blank():
    p = Project.objects.create(name="p-phase")
    c = AgentCollaboration.objects.create(project=p, content="讨论一下")
    assert c.phase == ""
    c.phase = "consensus_r2"
    c.save()
    c.refresh_from_db()
    assert c.phase == "consensus_r2"


@pytest.mark.django_db
def test_list_filter_by_phase():
    from rest_framework.test import APIClient
    from unittest.mock import patch
    from api.views import AgentCollaborationViewSet

    p = Project.objects.create(name="p-phase-filter")
    AgentCollaboration.objects.create(
        project=p, content="r2 msg", phase="consensus_r2",
    )
    AgentCollaboration.objects.create(
        project=p, content="final msg", phase="consensus_r3_final",
    )
    with patch.object(
        AgentCollaborationViewSet, "get_queryset",
        lambda self: AgentCollaboration.objects.all(),
    ):
        resp = APIClient().get(
            f"/api/v1/agent-collaborations/?project={p.id}&phase=consensus_r3_final"
        )
    assert resp.status_code == 200
    rows = resp.json()["results"] if isinstance(resp.json(), dict) else resp.json()
    assert [r["content"] for r in rows] == ["final msg"]
    assert rows[0]["phase"] == "consensus_r3_final"


@pytest.mark.django_db
def test_save_agent_collaboration_threads_phase_from_event():
    """_save_agent_collaboration (observability/pubsub.py) now also threads
    ``phase`` through, mirroring the existing ``tag`` passthrough exercised
    by tests/agent_collab_tag_test.py. The three active write points
    (execution/views.py::_ingest_observability_jsonl,
    observability/views.py::IngestTimelineView._dual_write_snapshot, and
    backfill_round_table_snapshots) all extract ``phase`` from the incoming
    event/metadata dict via ``.get("phase", "")``.
    """
    from observability.pubsub import _save_agent_collaboration

    p = Project.objects.create(name="p-phase-thread")
    TeamMember.objects.create(project=p, agent_no="agent-1", agent_name="agent-1")

    event_with_phase = {"phase": "consensus_r2", "tag": "output"}
    _save_agent_collaboration(
        project_id=p.id,
        agent_name="agent-1",
        content="Manager 综合意见",
        event_type="agent_completed",
        tag=event_with_phase.get("tag", "discussion"),
        phase=event_with_phase.get("phase", ""),
    )
    row = AgentCollaboration.objects.filter(project=p, content="Manager 综合意见").first()
    assert row is not None
    assert row.phase == "consensus_r2"
    assert row.tag == "output"

    event_without_phase = {}
    _save_agent_collaboration(
        project_id=p.id,
        agent_name="agent-1",
        content="普通协作消息",
        event_type="agent_completed",
        phase=event_without_phase.get("phase", ""),
    )
    row2 = AgentCollaboration.objects.filter(project=p, content="普通协作消息").first()
    assert row2 is not None
    assert row2.phase == ""


def test_summarize_consensus_json_manager():
    from orchestration.container_orchestrator import _summarize_consensus_json

    manager_data = {
        "has_conflicts": True,
        "conflicts": [
            {"topic": "数据库选型", "positions": {}, "suggestion": "用 Postgres"},
            {"topic": "鉴权方案", "positions": {}, "suggestion": "JWT"},
        ],
        "questions": {},
        "consensus": {"repos": [{"name": "backend"}, {"name": "frontend"}]},
    }
    summary = _summarize_consensus_json("manager", manager_data)
    assert "Manager 综合" in summary
    assert "分歧 2 项" in summary
    assert "主题 2 项" in summary
    assert "数据库选型" in summary


def test_summarize_consensus_json_final():
    from orchestration.container_orchestrator import _summarize_consensus_json

    # Site A: full final_data dict with nested "consensus".
    final_data = {
        "has_conflicts": False,
        "consensus": {
            "repos": [{"name": "backend"}, {"name": "frontend"}],
            "api_contracts": [{"path": "/api/todos", "method": "GET"}],
        },
    }
    summary = _summarize_consensus_json("final", final_data)
    assert "达成共识" in summary
    assert "2 个仓库" in summary
    assert "1 个 API 契约" in summary
    assert "backend" in summary and "frontend" in summary

    # Site B: bare consensus dict (no "consensus" key wrapper).
    consensus = {
        "repos": [{"name": "backend"}],
        "api_contracts": [],
    }
    summary2 = _summarize_consensus_json("final", consensus)
    assert "达成共识" in summary2
    assert "1 个仓库" in summary2
    assert "backend" in summary2


def test_summarize_consensus_json_fallback_on_bad_input():
    from orchestration.container_orchestrator import _summarize_consensus_json

    # Empty dict.
    assert _summarize_consensus_json("manager", {}) == "（无内容）"
    assert _summarize_consensus_json("final", {}) == "（无内容）"

    # Non-dict input must not raise.
    assert isinstance(_summarize_consensus_json("manager", None), str)  # type: ignore[arg-type]
    assert isinstance(_summarize_consensus_json("final", "not a dict"), str)  # type: ignore[arg-type]

    # Malformed nested shapes (conflicts not a list, consensus a string)
    # must not raise and must still return a string.
    weird = {"conflicts": "oops", "consensus": "also not a dict"}
    assert isinstance(_summarize_consensus_json("manager", weird), str)
    assert isinstance(_summarize_consensus_json("final", weird), str)
