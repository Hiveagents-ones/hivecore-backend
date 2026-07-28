# -*- coding: utf-8 -*-
"""Tests for ProjectViewSet.confirm_team after team_plan-driven rewrite."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from api.models import Conversation, Project, Requirement


def _make_project_with_requirements():
    """Build a Project + Conversation + 2 Requirements (no team_plan yet).

    Returns ``(project, conv, req1, req2)``.
    """
    project = Project.objects.create(name="P1")
    conv = Conversation.objects.create(project=project)
    project.main_conversation = conv
    project.save(update_fields=["main_conversation"])
    req1 = Requirement.objects.create(
        conversation=conv,
        content="login page",
    )
    req2 = Requirement.objects.create(
        conversation=conv,
        content="dashboard",
    )
    return project, conv, req1, req2


def _set_team_plan(project, team_plan):
    project.team_plan = team_plan
    project.save(update_fields=["team_plan"])


def _bypass_tenant_filter():
    """Patch ProjectViewSet.get_queryset to skip tenant filtering.

    Tests run without TenantMiddleware, so ``request.tenant`` is None and
    ``TenantQuerySetMixin.get_queryset`` returns ``qs.none()`` — every
    ``get_object`` then 404s. This patch returns the unfiltered queryset
    so the view sees the project we just created.
    """
    from api.views import ProjectViewSet
    return patch.object(
        ProjectViewSet,
        'get_queryset',
        lambda self: Project.objects.all(),
    )


@pytest.mark.django_db
def test_confirm_team_creates_agents_from_team_plan():
    """team_plan with 2 roles -> 2 Agent + 2 TeamMember rows."""
    project, conv, req1, req2 = _make_project_with_requirements()
    _set_team_plan(project, [
        {
            "name": "前端工程师",
            "brief": "搭建页面与交互",
            "assigned_requirement_ids": [str(req1.id)],
        },
        {
            "name": "后端工程师",
            "brief": "实现接口与数据",
            "assigned_requirement_ids": [str(req2.id)],
        },
    ])

    client = APIClient()
    client.force_authenticate(user=None)  # auth bypass for unit-level test
    with _bypass_tenant_filter():
        resp = client.post(
            f"/api/v1/projects/{project.id}/confirm-team/",
            {"conversation_id": str(conv.id)},
            format="json",
        )

    assert resp.status_code == 200, resp.content
    project.refresh_from_db()
    assert project.team_members.count() == 2
    names = sorted(tm.agent_name for tm in project.team_members.all())
    assert names == ["前端工程师", "后端工程师"]


@pytest.mark.django_db
def test_confirm_team_falls_back_to_generic_role_when_team_plan_empty():
    """Empty team_plan -> single 通用工程师 owning all requirements."""
    project, conv, req1, req2 = _make_project_with_requirements()
    _set_team_plan(project, [])

    client = APIClient()
    client.force_authenticate(user=None)
    with _bypass_tenant_filter():
        resp = client.post(
            f"/api/v1/projects/{project.id}/confirm-team/",
            {"conversation_id": str(conv.id)},
            format="json",
        )

    assert resp.status_code == 200, resp.content
    project.refresh_from_db()
    assert project.team_members.count() == 1
    only = project.team_members.first()
    assert only.agent_name == "通用工程师"
    assigned = only.profile_json.get("assigned_requirements", [])
    assert sorted(assigned) == sorted([str(req1.id), str(req2.id)])


@pytest.mark.django_db
def test_confirm_team_does_not_overwrite_existing_main_conversation():
    """If main_conversation is already set, confirm_team must not change it."""
    project, conv, req1, req2 = _make_project_with_requirements()
    _set_team_plan(project, [
        {
            "name": "通用",
            "brief": "ok",
            "assigned_requirement_ids": [str(req1.id)],
        },
    ])
    original_main = project.main_conversation

    client = APIClient()
    client.force_authenticate(user=None)
    with _bypass_tenant_filter():
        resp = client.post(
            f"/api/v1/projects/{project.id}/confirm-team/",
            {"conversation_id": str(conv.id)},
            format="json",
        )
    assert resp.status_code == 200, resp.content
    project.refresh_from_db()
    assert project.main_conversation_id == original_main.id


@pytest.mark.django_db
def test_confirm_team_reestimates_plan_missing_current_requirements():
    """A non-empty plan must not hide requirements saved after that plan."""
    project, conv, req1, req2 = _make_project_with_requirements()
    req1.role = "前端工程师"
    req1.save(update_fields=["role"])
    req2.role = "后端工程师"
    req2.save(update_fields=["role"])
    _set_team_plan(project, [
        {
            "name": "前端工程师",
            "brief": "搭建页面与交互",
            "assigned_requirement_ids": [str(req1.id)],
        },
    ])
    refreshed_plan = [
        {
            "name": "前端工程师",
            "brief": "搭建页面与交互",
            "assigned_requirement_ids": [str(req1.id)],
        },
        {
            "name": "后端工程师",
            "brief": "实现接口与数据",
            "assigned_requirement_ids": [str(req2.id)],
        },
    ]

    client = APIClient()
    client.force_authenticate(user=None)
    with _bypass_tenant_filter(), patch(
        "api.team_estimator.estimate_team",
        return_value={"roles": refreshed_plan, "error": ""},
    ) as estimate_team:
        resp = client.post(
            f"/api/v1/projects/{project.id}/confirm-team/",
            {"conversation_id": str(conv.id)},
            format="json",
        )

    assert resp.status_code == 200, resp.content
    estimate_team.assert_called_once_with([
        {
            "id": str(req1.id),
            "content": "login page",
            "role": "前端工程师",
        },
        {
            "id": str(req2.id),
            "content": "dashboard",
            "role": "后端工程师",
        },
    ])
    project.refresh_from_db()
    assert sorted(
        project.team_members.values_list("agent_name", flat=True),
    ) == ["前端工程师", "后端工程师"]
    assert project.team_plan == refreshed_plan


@pytest.mark.django_db
def test_confirm_team_repairs_incomplete_inline_estimate_coverage():
    """The refreshed plan must cover every current active requirement."""
    project, conv, req1, req2 = _make_project_with_requirements()
    req1.role = "前端工程师"
    req1.save(update_fields=["role"])
    req2.role = "后端工程师"
    req2.save(update_fields=["role"])
    _set_team_plan(project, [
        {
            "name": "前端工程师",
            "brief": "旧计划",
            "assigned_requirement_ids": [str(req1.id)],
        },
    ])

    client = APIClient()
    client.force_authenticate(user=None)
    with _bypass_tenant_filter(), patch(
        "api.team_estimator.estimate_team",
        return_value={
            "roles": [{
                "name": "前端工程师",
                "brief": "只实现了前端估算",
                "assigned_requirement_ids": [str(req1.id)],
            }],
            "error": "",
        },
    ):
        resp = client.post(
            f"/api/v1/projects/{project.id}/confirm-team/",
            {"conversation_id": str(conv.id)},
            format="json",
        )

    assert resp.status_code == 200, resp.content
    project.refresh_from_db()
    assigned_ids = {
        str(req_id)
        for member in project.team_members.all()
        for req_id in member.profile_json["assigned_requirements"]
    }
    assert assigned_ids == {str(req1.id), str(req2.id)}
    assert sorted(
        project.team_members.values_list("agent_name", flat=True),
    ) == ["前端工程师", "后端工程师"]


@pytest.mark.django_db
def test_confirm_team_reestimates_when_requirement_role_changes_with_same_id():
    """An in-place role update must invalidate the old ID-complete plan."""
    from api.tasks.chat_tasks import _save_single_requirement

    project, conv, req1, req2 = _make_project_with_requirements()
    req1.role = "前端工程师"
    req1.status = "passed"
    req1.save(update_fields=["role", "status"])
    req2.role = "UI设计师"
    req2.save(update_fields=["role"])
    _set_team_plan(project, [
        {
            "name": "前端工程师",
            "brief": "实现登录页面",
            "assigned_requirement_ids": [str(req1.id)],
        },
        {
            "name": "UI设计师",
            "brief": "设计仪表盘",
            "assigned_requirement_ids": [str(req2.id)],
        },
    ])

    saved = _save_single_requirement(conv, {
        "action": "update",
        "id": str(req1.id),
        "content": "implement login API",
        "role": "后端工程师",
    })
    assert saved is not None
    assert str(saved["id"]) == str(req1.id)
    req1.refresh_from_db()
    assert req1.status == "active"

    refreshed_plan = [
        {
            "name": "后端工程师",
            "brief": "实现登录接口",
            "assigned_requirement_ids": [str(req1.id)],
        },
        {
            "name": "UI设计师",
            "brief": "设计仪表盘",
            "assigned_requirement_ids": [str(req2.id)],
        },
    ]
    client = APIClient()
    client.force_authenticate(user=None)
    with _bypass_tenant_filter(), patch(
        "api.team_estimator.estimate_team",
        return_value={"roles": refreshed_plan, "error": ""},
    ) as estimate_team:
        resp = client.post(
            f"/api/v1/projects/{project.id}/confirm-team/",
            {"conversation_id": str(conv.id)},
            format="json",
        )

    assert resp.status_code == 200, resp.content
    estimate_team.assert_called_once_with([
        {
            "id": str(req1.id),
            "content": "implement login API",
            "role": "后端工程师",
        },
        {
            "id": str(req2.id),
            "content": "dashboard",
            "role": "UI设计师",
        },
    ])
    project.refresh_from_db()
    assert project.team_plan == refreshed_plan
    assert sorted(
        project.team_members.values_list("agent_name", flat=True),
    ) == ["UI设计师", "后端工程师"]
