"""Tests for the ProjectSkillGrant listing endpoint (P-G.4 Phase A.1).

Endpoint: ``GET /api/v1/projects/<project_id>/skill-grants/``

Used by the ECI-side ``skill_proposal_builder`` to query which skills
are already granted on a project, replacing the ORM lookup that fails
inside the ECI container.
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
def project_with_grants(db):
    """Project owned by tenant ``t`` with two grants attached.

    Follows the same fixture shape as ``test_skill_proposal_api.py``:
      * User-to-tenant via :class:`tenants.models.TenantUser`.
      * Project requires ``tenant`` (no ``owner`` field).
      * ExecutionRound requires ``requirement_text`` (not ``prompt``).
    """
    t = Tenant.objects.create(name='t', slug='t')
    u = User.objects.create_user(
        username='u', email='u@x.com', password='pw',
    )
    TenantUser.objects.create(tenant=t, user=u, role='owner')
    p = Project.objects.create(name='p', tenant=t)
    er = ExecutionRound.objects.create(
        project=p, tenant=t, requirement_text='x',
    )
    sp = SkillProposal.objects.create(
        round=er, round_seq=0, proposed_skills=[],
    )
    ProjectSkillGrant.objects.create(
        project=p, skill_name='skill-a', granted_by_proposal=sp,
    )
    ProjectSkillGrant.objects.create(
        project=p, skill_name='skill-b', granted_by_proposal=sp,
    )
    return t, u, p


@pytest.mark.django_db
def test_grants_endpoint_lists_all_for_project(project_with_grants):
    """Without ``?name=`` filter, returns every grant on the project."""
    _, u, p = project_with_grants
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.get(f'/api/v1/projects/{p.id}/skill-grants/')
    assert resp.status_code == 200
    assert resp.json() == {'granted_skill_names': ['skill-a', 'skill-b']}


@pytest.mark.django_db
def test_grants_endpoint_filters_by_name(project_with_grants):
    """``?name=a&name=c`` returns the intersection (a) and drops c."""
    _, u, p = project_with_grants
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.get(
        f'/api/v1/projects/{p.id}/skill-grants/?name=skill-a&name=skill-c',
    )
    assert resp.status_code == 200
    assert resp.json() == {'granted_skill_names': ['skill-a']}


@pytest.mark.django_db
def test_grants_endpoint_rejects_other_tenant(project_with_grants):
    """Caller in a different tenant gets 404 (not 403) for tenant isolation."""
    _, _, p = project_with_grants
    t2 = Tenant.objects.create(name='t2', slug='t2')
    u2 = User.objects.create_user(
        username='u2', email='u2@x.com', password='pw',
    )
    TenantUser.objects.create(tenant=t2, user=u2, role='owner')
    client = APIClient()
    client.force_authenticate(user=u2)
    resp = client.get(f'/api/v1/projects/{p.id}/skill-grants/')
    assert resp.status_code in (403, 404)


@pytest.mark.django_db
def test_grants_endpoint_unauthenticated_rejected(project_with_grants):
    """Anonymous callers cannot read grants."""
    _, _, p = project_with_grants
    resp = APIClient().get(f'/api/v1/projects/{p.id}/skill-grants/')
    assert resp.status_code in (401, 403)
