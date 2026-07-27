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
def test_confirm_team_writes_flat_fields(bypass_tenant_filter):
    """Phase 5: confirm_team writes TeamMember directly, no Agent row."""
    project = Project.objects.create(name="P-conf-1")
    conv = Conversation.objects.create(project=project)
    project.main_conversation = conv
    project.save(update_fields=["main_conversation"])
    requirement = Requirement.objects.create(conversation=conv, content="x")
    project.team_plan = [
        {
            "name": "后端工程师",
            "brief": "负责所有后端接口",
            "assigned_requirement_ids": [str(requirement.id)],
            "persona_candidates": [],
        },
    ]
    project.save(update_fields=["team_plan"])

    before_agents = Agent.objects.count()
    client = APIClient()
    resp = client.post(f"/api/v1/projects/{project.id}/confirm-team/")
    assert resp.status_code == 200, resp.content
    # Phase 5: no Agent rows added
    assert Agent.objects.count() == before_agents

    members = list(TeamMember.objects.filter(project=project))
    assert len(members) == 1
    tm = members[0]
    # FK is null — runtime data lives entirely on TeamMember
    assert tm.agent_id is None
    # Flat fields fully populated
    assert tm.agent_no.startswith(f"Agent-{project.id}-")
    assert tm.agent_name == "后端工程师"
    assert tm.duty == "负责所有后端接口"
    assert tm.template  # _infer_template_from_name returned something
    # Phase 4 fields also populated
    assert tm.runtime_agent_id.startswith("metaso_")
    assert tm.source_type == "metaso"
    assert tm.knowledge_collection.startswith("metaso_")
    assert "assigned_requirements" in tm.profile_json


@pytest.mark.django_db
def test_base_skills_md_writes_to_teammember_not_agent():
    """Phase 6: _writeback_agent_skills writes to TeamMember, not Agent."""
    from orchestration.tasks import _writeback_agent_skills
    from execution.models import ExecutionRound
    from tenants.models import Tenant

    tenant = Tenant.objects.create(name="t-skill-1")
    project = Project.objects.create(name="P-skill-1", tenant=tenant)
    er = ExecutionRound.objects.create(
        tenant=tenant, project=project,
        round_number=1, requirement_text="x",
    )
    # Phase 5-style TeamMember: no Agent FK.
    tm = TeamMember.objects.create(
        project=project, agent=None, role="r",
        agent_no="Agent-skill-1", agent_name="Skill Worker",
    )
    assert tm.base_skills_md == ""

    _writeback_agent_skills(
        {"agent_skills": {"Agent-skill-1": "# Updated SKILL\nstep 1\n"}},
        er,
    )

    tm.refresh_from_db()
    assert "Updated SKILL" in tm.base_skills_md
    # Agent table untouched (no row with this agent_no in any case)
    assert Agent.objects.filter(agent_no="Agent-skill-1").count() == 0


@pytest.mark.django_db
def test_base_skills_md_writeback_skips_unknown_agent_no():
    """Unknown agent_no is logged and skipped, not raised."""
    from orchestration.tasks import _writeback_agent_skills
    from execution.models import ExecutionRound
    from tenants.models import Tenant

    tenant = Tenant.objects.create(name="t-skill-2")
    project = Project.objects.create(name="P-skill-2", tenant=tenant)
    er = ExecutionRound.objects.create(
        tenant=tenant, project=project,
        round_number=1, requirement_text="x",
    )
    # No TeamMembers — should silently no-op.
    _writeback_agent_skills(
        {"agent_skills": {"Agent-ghost-1": "# Skill"}},
        er,
    )
    # Sanity: function ran without error and DB is empty for that project
    assert TeamMember.objects.filter(project=project).count() == 0


@pytest.mark.django_db
def test_team_member_agent_fk_is_nullable():
    """Phase 3: a TeamMember can persist with agent=None.

    Phase 4 will rewire the 8+ ``Agent.profile_json`` readers
    (executor / orchestrator / agent_loader / agent_sync /
    agent_embedding / hive_toolkit) so confirm_team can finally stop
    creating Agent rows. This test pins the schema half of Phase 3
    so the FK relaxation is locked in.
    """
    project = Project.objects.create(name="P-nullable-1")
    tm = TeamMember.objects.create(
        project=project,
        agent=None,
        role="future-runtime-only-role",
        agent_no="Agent-X-1-future",
        agent_name="Future Role",
        duty="Runs without an Agent row",
        template="frontend-developer",
    )
    tm.refresh_from_db()
    assert tm.agent_id is None
    assert tm.agent_no == "Agent-X-1-future"


@pytest.mark.django_db
def test_unique_constraint_blocks_duplicate_agent_no_per_project():
    """Phase 3: the new partial unique constraint replaces the old FK-based
    unique_together. Same agent_no within a project is disallowed; empty
    agent_no is allowed multiple times (legacy rows)."""
    from django.db import IntegrityError
    project = Project.objects.create(name="P-uc-1")
    TeamMember.objects.create(
        project=project, agent=None, role="r", agent_no="Agent-1-1-a",
    )
    with pytest.raises(IntegrityError):
        TeamMember.objects.create(
            project=project, agent=None, role="r2", agent_no="Agent-1-1-a",
        )


@pytest.mark.django_db
def test_unique_constraint_allows_multiple_blank_agent_no():
    """Empty agent_no rows can coexist (no implicit collision during
    pre-Phase-1 legacy rows that may still carry agent_no='')."""
    project = Project.objects.create(name="P-uc-2")
    a1 = Agent.objects.create(name="A1", agent_no="X1", duty="d", detail="d")
    a2 = Agent.objects.create(name="A2", agent_no="X2", duty="d", detail="d")
    TeamMember.objects.create(project=project, agent=a1, role="r1")
    TeamMember.objects.create(project=project, agent=a2, role="r2")
    # Both rows have agent_no='' (didn't set it); constraint must NOT fire.
    assert TeamMember.objects.filter(project=project, agent_no="").count() == 2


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
