"""Regression tests for ProjectViewSet.team / init_team — no auto-seed.

The old implementation called ``Agent.objects.all()[:6]`` as a fallback
when a project had no team members, which silently pulled cross-tenant
rows (see staging proj#134 audit — 5/6 agents came from foreign
tenants). The auto-seed path is now removed; both endpoints simply
return the project's current team (possibly empty).
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from api.models import Agent, Project, TeamMember


@pytest.fixture
def bypass_tenant_filter():
    """Skip the TenantQuerySetMixin tenant scoping in unit tests."""
    from api.views import ProjectViewSet
    with patch.object(
        ProjectViewSet, "get_queryset",
        lambda self: Project.objects.all(),
    ):
        yield


@pytest.mark.django_db
def test_team_get_returns_empty_when_no_members(bypass_tenant_filter):
    """GET /team/ must NOT auto-seed from Agent.objects.all()[:6]."""
    project = Project.objects.create(name="P1")
    # Plant several Agent rows in DB — old code would have picked the
    # first 6 unconditionally; new code ignores them.
    for i in range(8):
        Agent.objects.create(
            name=f"AgentName{i}", agent_no=f"A-{i}",
            duty="duty", detail="detail",
        )

    client = APIClient()
    resp = client.get(f"/api/v1/projects/{project.id}/team/")
    assert resp.status_code == 200
    assert resp.json() == []
    # And the DB confirms: no TeamMember rows were created as a side
    # effect of the GET.
    assert TeamMember.objects.filter(project=project).count() == 0


@pytest.mark.django_db
def test_team_get_returns_existing_members(bypass_tenant_filter):
    """When TeamMembers already exist, GET returns them as-is."""
    project = Project.objects.create(name="P2")
    agent = Agent.objects.create(
        name="A", agent_no="A-1", duty="duty", detail="detail",
    )
    TeamMember.objects.create(project=project, agent=agent, role="r")

    client = APIClient()
    resp = client.get(f"/api/v1/projects/{project.id}/team/")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 1
    assert data[0]["role"] == "r"


@pytest.mark.django_db
def test_init_team_is_a_noop_returning_current_members(bypass_tenant_filter):
    """POST /init_team/ no longer seeds from Agent table; just echoes."""
    project = Project.objects.create(name="P3")
    # Plenty of plantable Agent rows in DB.
    for i in range(10):
        Agent.objects.create(
            name=f"N{i}", agent_no=f"X-{i}", duty="d", detail="d",
        )

    client = APIClient()
    resp = client.post(f"/api/v1/projects/{project.id}/init_team/")
    assert resp.status_code == 200
    body = resp.json()
    assert body["members"] == []
    assert "deprecated" in body["message"].lower()
    assert TeamMember.objects.filter(project=project).count() == 0


@pytest.mark.django_db
def test_init_team_with_existing_members_unchanged(bypass_tenant_filter):
    """Existing TeamMembers must not be touched by the deprecated endpoint."""
    project = Project.objects.create(name="P4")
    a1 = Agent.objects.create(
        name="A1", agent_no="A1", duty="d", detail="d",
    )
    a2 = Agent.objects.create(
        name="A2", agent_no="A2", duty="d", detail="d",
    )
    TeamMember.objects.create(project=project, agent=a1, role="r1")
    TeamMember.objects.create(project=project, agent=a2, role="r2")

    client = APIClient()
    resp = client.post(f"/api/v1/projects/{project.id}/init_team/")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["members"]) == 2
    assert {m["role"] for m in body["members"]} == {"r1", "r2"}
