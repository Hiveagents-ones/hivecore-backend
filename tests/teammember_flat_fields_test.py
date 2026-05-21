"""Phase 1 shadow-write: TeamMember carries flat copies of Agent fields.

Verifies that:
  * The new ``agent_no`` / ``agent_name`` / ``duty`` / ``template``
    columns exist and accept blank defaults.
  * ``confirm_team`` populates the flat fields from each role's Agent
    so downstream consumers can read them without joining the FK.
  * The serializer exposes both the nested ``agent`` block (legacy
    compat) and the flat fields (new).
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from api.models import Agent, Conversation, Project, Requirement, TeamMember


@pytest.fixture
def bypass_tenant_filter():
    """Skip TenantQuerySetMixin tenant scoping in unit tests."""
    from api.views import ProjectViewSet
    with patch.object(
        ProjectViewSet, "get_queryset",
        lambda self: Project.objects.all(),
    ):
        yield


@pytest.mark.django_db
def test_teammember_flat_fields_default_blank():
    """Newly created TeamMember has blank flat fields when not set."""
    project = Project.objects.create(name="P-flat-1")
    agent = Agent.objects.create(
        name="N", agent_no="A-1", duty="d", detail="d",
    )
    tm = TeamMember.objects.create(project=project, agent=agent, role="r")
    assert tm.agent_no == ""
    assert tm.agent_name == ""
    assert tm.duty == ""
    assert tm.template == ""


@pytest.mark.django_db
def test_teammember_flat_fields_persist_on_create():
    project = Project.objects.create(name="P-flat-2")
    agent = Agent.objects.create(
        name="A", agent_no="A-2", duty="d", detail="d",
    )
    tm = TeamMember.objects.create(
        project=project, agent=agent, role="r",
        agent_no="Agent-7-1-abc123",
        agent_name="后端工程师",
        duty="负责接口实现",
        template="backend-developer",
    )
    tm.refresh_from_db()
    assert tm.agent_no == "Agent-7-1-abc123"
    assert tm.agent_name == "后端工程师"
    assert tm.duty == "负责接口实现"
    assert tm.template == "backend-developer"


@pytest.mark.django_db
def test_confirm_team_shadow_writes_flat_fields(bypass_tenant_filter):
    """confirm_team populates Agent FK *and* the new flat fields."""
    project = Project.objects.create(name="P-conf-1")
    conv = Conversation.objects.create(project=project)
    project.main_conversation = conv
    project.save(update_fields=["main_conversation"])
    Requirement.objects.create(conversation=conv, content="x")
    # team_plan drives confirm_team — single role keeps the test compact.
    project.team_plan = [
        {
            "name": "后端工程师",
            "brief": "负责所有后端接口",
            "assigned_requirement_ids": [],
            "persona_candidates": [],
        },
    ]
    project.save(update_fields=["team_plan"])

    client = APIClient()
    resp = client.post(f"/api/v1/projects/{project.id}/confirm-team/")
    assert resp.status_code == 200, resp.content

    members = list(TeamMember.objects.filter(project=project))
    assert len(members) == 1
    tm = members[0]
    # FK still wired (Phase 1 doesn't drop it)
    assert tm.agent_id is not None
    # AND flat fields populated from the freshly created Agent
    assert tm.agent_no == tm.agent.agent_no
    assert tm.agent_name == "后端工程师"
    assert tm.duty == "负责所有后端接口"
    # template is auto-inferred by _infer_template_from_name; must
    # at minimum mirror whatever Agent.template settled on.
    assert tm.template == (tm.agent.template or "")


@pytest.mark.django_db
def test_team_serializer_exposes_both_nested_and_flat(bypass_tenant_filter):
    """API response shape: legacy ``agent`` block + flat fields side by side."""
    project = Project.objects.create(name="P-ser-1")
    agent = Agent.objects.create(
        name="前端", agent_no="Agent-9-1-xyz", duty="UI", detail="d",
    )
    TeamMember.objects.create(
        project=project, agent=agent, role="前端",
        agent_no="Agent-9-1-xyz",
        agent_name="前端",
        duty="UI",
        template="frontend-developer",
    )

    client = APIClient()
    resp = client.get(f"/api/v1/projects/{project.id}/team/")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 1
    row = data[0]
    # Legacy nested block still emitted
    assert row["agent"]["agent_no"] == "Agent-9-1-xyz"
    # Flat fields emitted alongside
    assert row["agent_no"] == "Agent-9-1-xyz"
    assert row["agent_name"] == "前端"
    assert row["duty"] == "UI"
    assert row["template"] == "frontend-developer"
