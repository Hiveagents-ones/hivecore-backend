# -*- coding: utf-8 -*-
"""PATCH /api/v1/team-members/{id}/persona/ tests (Phase E Task 7)."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from api.models import Agent, Project, TeamMember


def _make_member():
    """Build a TeamMember with default persona='', return it."""
    project = Project.objects.create(name="P-patch-persona")
    agent = Agent.objects.create(
        name="通用工程师",
        agent_no=f"Agent-patch-{project.id}",
        template="code-frontend",
        duty="通用工程",
        detail="通用工程师",
    )
    member = TeamMember.objects.create(
        project=project, agent=agent, role="通用工程师",
    )
    return member


def _bypass_tenant_filter():
    """Bypass TeamMemberViewSet tenant filtering so the test reaches the action."""
    from api.views import TeamMemberViewSet
    return patch.object(
        TeamMemberViewSet,
        'get_queryset',
        lambda self: TeamMember.objects.all(),
    )


@pytest.mark.django_db
def test_patch_persona_writes_valid_id():
    """PATCH with a valid persona_id (seeded) succeeds and persists."""
    member = _make_member()
    client = APIClient()
    client.force_authenticate(user=None)
    with _bypass_tenant_filter():
        resp = client.patch(
            f'/api/v1/team-members/{member.id}/persona/',
            data={'persona': 'evidence-driven'},
            format='json',
        )
    assert resp.status_code == 200, resp.content
    member.refresh_from_db()
    assert member.persona == 'evidence-driven'
    body = resp.json()
    assert body['persona'] == 'evidence-driven'


@pytest.mark.django_db
def test_patch_persona_rejects_unknown_id():
    """PATCH with non-existent persona returns 400 and leaves field unchanged."""
    member = _make_member()
    client = APIClient()
    client.force_authenticate(user=None)
    with _bypass_tenant_filter():
        resp = client.patch(
            f'/api/v1/team-members/{member.id}/persona/',
            data={'persona': 'does-not-exist'},
            format='json',
        )
    assert resp.status_code == 400
    member.refresh_from_db()
    assert member.persona == ''


@pytest.mark.django_db
def test_patch_persona_empty_string_clears_field():
    """PATCH with empty string clears persona regardless of prior value."""
    member = _make_member()
    member.persona = 'evidence-driven'
    member.save(update_fields=['persona'])

    client = APIClient()
    client.force_authenticate(user=None)
    with _bypass_tenant_filter():
        resp = client.patch(
            f'/api/v1/team-members/{member.id}/persona/',
            data={'persona': ''},
            format='json',
        )
    assert resp.status_code == 200, resp.content
    member.refresh_from_db()
    assert member.persona == ''


@pytest.mark.django_db
def test_patch_persona_rejects_inactive_persona():
    """PATCH with an inactive persona (is_active=False) returns 400."""
    from execution.models import PersonaProfile
    PersonaProfile.objects.create(
        persona_id='retired-test',
        name='Retired',
        description_short='no longer offered',
        body_markdown='x',
        is_active=False,
    )
    member = _make_member()
    client = APIClient()
    client.force_authenticate(user=None)
    with _bypass_tenant_filter():
        resp = client.patch(
            f'/api/v1/team-members/{member.id}/persona/',
            data={'persona': 'retired-test'},
            format='json',
        )
    assert resp.status_code == 400
