# -*- coding: utf-8 -*-
"""confirm-team writes top1 persona to TeamMember.persona (Phase D Task 6)."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from api.models import Conversation, Project, Requirement


def _make_project_with_requirement():
    """Build minimal Project + Conversation + 1 Requirement, return (project, conv, req)."""
    project = Project.objects.create(name="P-persona-test")
    conv = Conversation.objects.create(project=project)
    project.main_conversation = conv
    project.save(update_fields=["main_conversation"])
    req = Requirement.objects.create(conversation=conv, content="x")
    return project, conv, req


def _bypass_tenant_filter():
    """See confirm_team_test._bypass_tenant_filter for rationale."""
    from api.views import ProjectViewSet
    return patch.object(
        ProjectViewSet,
        'get_queryset',
        lambda self: Project.objects.all(),
    )


@pytest.mark.django_db
def test_confirm_team_writes_top1_persona_from_team_plan():
    """team_plan with persona_candidates → TeamMember.persona = candidates[0].persona_id."""
    project, conv, req = _make_project_with_requirement()
    project.team_plan = [
        {
            "name": "前端工程师",
            "brief": "...",
            "assigned_requirement_ids": [str(req.id)],
            "persona_candidates": [
                {"persona_id": "user-empathetic", "brief": "top1",
                 "why_relevant": "reason"},
                {"persona_id": "iterative", "brief": "2nd",
                 "why_relevant": "r2"},
                {"persona_id": "pattern-first", "brief": "3rd",
                 "why_relevant": "r3"},
            ],
        },
    ]
    project.save(update_fields=["team_plan"])

    client = APIClient()
    client.force_authenticate(user=None)
    with _bypass_tenant_filter():
        resp = client.post(
            f"/api/v1/projects/{project.id}/confirm-team/",
            {"conversation_id": str(conv.id)},
            format="json",
        )
    assert resp.status_code == 200, resp.content

    tm = project.team_members.get()
    assert tm.persona == "user-empathetic"


@pytest.mark.django_db
def test_confirm_team_writes_empty_persona_when_no_candidates():
    """team_plan rows missing persona_candidates → TeamMember.persona = ''."""
    project, conv, req = _make_project_with_requirement()
    project.team_plan = [
        {
            "name": "通用工程师",
            "brief": "...",
            "assigned_requirement_ids": [str(req.id)],
            # no persona_candidates field
        },
    ]
    project.save(update_fields=["team_plan"])

    client = APIClient()
    client.force_authenticate(user=None)
    with _bypass_tenant_filter():
        resp = client.post(
            f"/api/v1/projects/{project.id}/confirm-team/",
            {"conversation_id": str(conv.id)},
            format="json",
        )
    assert resp.status_code == 200, resp.content
    assert project.team_members.get().persona == ""


@pytest.mark.django_db
def test_confirm_team_handles_empty_candidates_list():
    """persona_candidates: [] (empty list) → TeamMember.persona = ''."""
    project, conv, req = _make_project_with_requirement()
    project.team_plan = [
        {
            "name": "通用工程师",
            "brief": "...",
            "assigned_requirement_ids": [str(req.id)],
            "persona_candidates": [],
        },
    ]
    project.save(update_fields=["team_plan"])

    client = APIClient()
    client.force_authenticate(user=None)
    with _bypass_tenant_filter():
        resp = client.post(
            f"/api/v1/projects/{project.id}/confirm-team/",
            {"conversation_id": str(conv.id)},
            format="json",
        )
    assert resp.status_code == 200, resp.content
    assert project.team_members.get().persona == ""


@pytest.mark.django_db
def test_confirm_team_handles_malformed_candidate_missing_key():
    """persona_candidates[0] is a dict but missing persona_id → TeamMember.persona = ''."""
    project, conv, req = _make_project_with_requirement()
    project.team_plan = [{
        "name": "X",
        "brief": "...",
        "assigned_requirement_ids": [str(req.id)],
        "persona_candidates": [{"brief": "no id here"}],
    }]
    project.save(update_fields=["team_plan"])
    client = APIClient()
    client.force_authenticate(user=None)
    with _bypass_tenant_filter():
        resp = client.post(
            f"/api/v1/projects/{project.id}/confirm-team/",
            {"conversation_id": str(conv.id)},
            format="json",
        )
    assert resp.status_code == 200
    assert project.team_members.get().persona == ""
