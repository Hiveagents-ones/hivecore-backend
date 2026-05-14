"""Tests for the SkillProposal API (P-G.4 Task 4).

Endpoints under test:
  * ``POST /api/v1/rounds/<round_id>/skill-proposals/``
  * ``GET  /api/v1/rounds/<round_id>/skill-proposals/``
  * ``POST /api/v1/rounds/<round_id>/skill-proposals/<pk>/decide/``
"""

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from api.models import Project
from execution.models import (
    ExecutionRound,
    ProjectSkillGrant,
    SkillProposal,
)
from tenants.models import Tenant, TenantUser

User = get_user_model()


@pytest.fixture
def fixture(db):
    """Set up tenant/user/project/round for proposal API tests.

    NOTE: deviations from the original plan's fixture (carried from Task 2):
    - User has no ``tenant`` field; link via :class:`tenants.models.TenantUser`.
    - Project has no ``owner`` field; tenant is the only required scope.
    - ExecutionRound uses ``requirement_text``, not ``prompt``.
    - Tenant requires ``slug``.
    """
    t = Tenant.objects.create(name='t', slug='t')
    u = User.objects.create_user(
        username='u', email='u@x.com', password='pw',
    )
    TenantUser.objects.create(tenant=t, user=u, role='owner')
    p = Project.objects.create(name='p', tenant=t)
    er = ExecutionRound.objects.create(
        project=p, tenant=t, requirement_text='do it',
    )
    return t, u, p, er


@pytest.mark.django_db
def test_create_proposal(fixture):
    _, u, _, er = fixture
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.post(
        f'/api/v1/rounds/{er.id}/skill-proposals/',
        {
            'round_seq': 0,
            'proposed_skills': [
                {'name': 'django-orm-basics', 'est_cost_cny': '0.02',
                 'requested_by_agents': ['backend-1']},
            ],
        },
        format='json',
    )
    assert resp.status_code == 201, resp.content
    body = resp.json()
    assert body['status'] == 'pending'
    assert body['final_skills'] is None


@pytest.mark.django_db
def test_list_proposals_for_round(fixture):
    _, u, _, er = fixture
    SkillProposal.objects.create(round=er, round_seq=0, proposed_skills=[])
    SkillProposal.objects.create(round=er, round_seq=1, proposed_skills=[])
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.get(f'/api/v1/rounds/{er.id}/skill-proposals/')
    assert resp.status_code == 200
    seqs = [item['round_seq'] for item in resp.json()['results']]
    assert seqs == [0, 1]


@pytest.mark.django_db
def test_decide_approves_and_creates_project_grants(fixture):
    _, u, project, er = fixture
    sp = SkillProposal.objects.create(round=er, round_seq=0, proposed_skills=[])
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.post(
        f'/api/v1/rounds/{er.id}/skill-proposals/{sp.id}/decide/',
        {'final_skills': ['skill-a', 'skill-b']},
        format='json',
    )
    assert resp.status_code == 200, resp.content
    sp.refresh_from_db()
    assert sp.status == 'approved'
    assert sp.final_skills == ['skill-a', 'skill-b']
    granted = set(
        ProjectSkillGrant.objects.filter(project=project)
        .values_list('skill_name', flat=True)
    )
    assert granted == {'skill-a', 'skill-b'}


@pytest.mark.django_db
def test_decide_empty_list_rejects(fixture):
    _, u, project, er = fixture
    sp = SkillProposal.objects.create(round=er, round_seq=0, proposed_skills=[])
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.post(
        f'/api/v1/rounds/{er.id}/skill-proposals/{sp.id}/decide/',
        {'final_skills': []},
        format='json',
    )
    assert resp.status_code == 200
    sp.refresh_from_db()
    assert sp.status == 'rejected'
    assert ProjectSkillGrant.objects.filter(project=project).count() == 0


@pytest.mark.django_db
def test_decide_idempotent_only_once(fixture):
    _, u, _, er = fixture
    sp = SkillProposal.objects.create(round=er, round_seq=0, proposed_skills=[])
    client = APIClient()
    client.force_authenticate(user=u)
    client.post(
        f'/api/v1/rounds/{er.id}/skill-proposals/{sp.id}/decide/',
        {'final_skills': ['skill-a']}, format='json',
    )
    resp = client.post(
        f'/api/v1/rounds/{er.id}/skill-proposals/{sp.id}/decide/',
        {'final_skills': ['skill-b']}, format='json',
    )
    assert resp.status_code == 409  # already decided


@pytest.mark.django_db
def test_other_tenant_cannot_decide(fixture):
    t1, _, _, er = fixture
    t2 = Tenant.objects.create(name='t2', slug='t2')
    u2 = User.objects.create_user(
        username='u2', email='u2@x.com', password='pw',
    )
    TenantUser.objects.create(tenant=t2, user=u2, role='owner')
    sp = SkillProposal.objects.create(round=er, round_seq=0, proposed_skills=[])
    client = APIClient()
    client.force_authenticate(user=u2)
    resp = client.post(
        f'/api/v1/rounds/{er.id}/skill-proposals/{sp.id}/decide/',
        {'final_skills': ['skill-a']}, format='json',
    )
    assert resp.status_code in (403, 404)
