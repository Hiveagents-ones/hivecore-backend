"""AgentCollaboration.tag field + list filtering."""
import pytest
from api.models import Project, AgentCollaboration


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
