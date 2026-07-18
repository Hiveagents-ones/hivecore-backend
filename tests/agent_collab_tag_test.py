"""AgentCollaboration.tag field + list filtering."""
import pytest
from api.models import Project, AgentCollaboration, TeamMember


@pytest.mark.django_db
def test_tag_default_and_choices():
    p = Project.objects.create(name="p")
    c = AgentCollaboration.objects.create(project=p, content="讨论一下")
    assert c.tag == "discussion"
    c.tag = "decision"; c.save(); c.refresh_from_db()
    assert c.tag == "decision"


@pytest.mark.django_db
def test_list_filter_by_round(client_all=None):
    from rest_framework.test import APIClient
    from unittest.mock import patch
    from api.views import AgentCollaborationViewSet
    p = Project.objects.create(name="p")
    AgentCollaboration.objects.create(project=p, content="r1", inner_round_number=1)
    AgentCollaboration.objects.create(project=p, content="r2", inner_round_number=2)
    with patch.object(AgentCollaborationViewSet, "get_queryset",
                      lambda self: AgentCollaboration.objects.all()):
        resp = APIClient().get(f"/api/v1/agent-collaborations/?project={p.id}&inner_round_number=2")
    assert resp.status_code == 200
    rows = resp.json()["results"] if isinstance(resp.json(), dict) else resp.json()
    assert [r["content"] for r in rows] == ["r2"] and rows[0]["tag"] == "discussion"


@pytest.mark.django_db
def test_list_ordering_by_created_at_desc(client_all=None):
    from rest_framework.test import APIClient
    from unittest.mock import patch
    from api.views import AgentCollaborationViewSet
    p = Project.objects.create(name="p-order")
    AgentCollaboration.objects.create(project=p, content="older")
    newest = AgentCollaboration.objects.create(project=p, content="newest")
    with patch.object(AgentCollaborationViewSet, "get_queryset",
                      lambda self: AgentCollaboration.objects.all()):
        resp = APIClient().get(
            f"/api/v1/agent-collaborations/?project={p.id}&ordering=-created_at"
        )
    assert resp.status_code == 200
    rows = resp.json()["results"] if isinstance(resp.json(), dict) else resp.json()
    assert rows[0]["id"] == newest.id
    assert rows[0]["content"] == "newest"


@pytest.mark.django_db
def test_save_agent_collaboration_threads_tag_from_event():
    """_save_agent_collaboration (observability/pubsub.py) is the real
    persistence function invoked by the active write points in
    execution/views.py::_ingest_observability_jsonl,
    observability/views.py::IngestTimelineView._dual_write_snapshot, and
    the backfill_round_table_snapshots command. All three extract
    ``tag`` from the incoming event/metadata dict via
    ``data.get("tag", "discussion")`` and pass it through as a keyword
    arg. This test exercises that persistence function directly.
    """
    from observability.pubsub import _save_agent_collaboration

    p = Project.objects.create(name="p-tag")
    TeamMember.objects.create(project=p, agent_no="agent-1", agent_name="agent-1")

    event_with_tag = {"tag": "decision"}
    _save_agent_collaboration(
        project_id=p.id,
        agent_name="agent-1",
        content="决定采用方案 A",
        event_type="agent_completed",
        tag=event_with_tag.get("tag", "discussion"),
    )
    row = AgentCollaboration.objects.filter(project=p, content="决定采用方案 A").first()
    assert row is not None
    assert row.tag == "decision"

    event_without_tag = {}
    _save_agent_collaboration(
        project_id=p.id,
        agent_name="agent-1",
        content="讨论中",
        event_type="agent_completed",
        tag=event_without_tag.get("tag", "discussion"),
    )
    row2 = AgentCollaboration.objects.filter(project=p, content="讨论中").first()
    assert row2 is not None
    assert row2.tag == "discussion"
