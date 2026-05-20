"""Test ?mine=true filter on GET /api/v1/skills/ (波 1 Task 11)."""
import os
import uuid

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings_test")

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from execution.models import SkillRelease
from tenants.models import Tenant, TenantUser

User = get_user_model()


def _make_tenant(suffix: str) -> Tenant:
    """Create a Tenant with unique slug (generated from suffix + uuid4 prefix)."""
    unique = uuid.uuid4().hex[:8]
    return Tenant.objects.create(
        name=f'Tenant-{suffix}',
        slug=f'tenant-{suffix}-{unique}',
    )


@pytest.mark.django_db
def test_mine_true_filters_to_own_tenant():
    """?mine=true returns only skills created by the authenticated user's tenant."""
    tenant_a = _make_tenant('a')
    user_a = User.objects.create_user(username=f'ua-{uuid.uuid4().hex[:6]}', password='x')
    TenantUser.objects.create(tenant=tenant_a, user=user_a)
    tenant_b = _make_tenant('b')

    SkillRelease.objects.create(
        name='mine-1', version='v1', oss_key='skills/m1/v1.tar.gz',
        hivecore_type='knowledge', is_current=True, is_public=True,
        tier=SkillRelease.Tier.BETA, created_by_tenant=tenant_a,
    )
    SkillRelease.objects.create(
        name='not-mine', version='v1', oss_key='skills/nm/v1.tar.gz',
        hivecore_type='knowledge', is_current=True, is_public=True,
        tier=SkillRelease.Tier.BETA, created_by_tenant=tenant_b,
    )

    client = APIClient()
    client.force_authenticate(user=user_a)
    resp = client.get('/api/v1/skills/?mine=true')
    assert resp.status_code == 200
    names = [x['name'] for x in (resp.data.get('results') or resp.data)]
    assert 'mine-1' in names
    assert 'not-mine' not in names


@pytest.mark.django_db
def test_mine_true_no_tenant_returns_empty():
    """?mine=true for a user with no tenant association returns empty list."""
    user_no_tenant = User.objects.create_user(
        username=f'ub-{uuid.uuid4().hex[:6]}', password='x',
    )

    SkillRelease.objects.create(
        name='some-skill', version='v1', oss_key='skills/s/v1.tar.gz',
        hivecore_type='knowledge', is_current=True, is_public=True,
        tier=SkillRelease.Tier.BETA,
    )

    client = APIClient()
    client.force_authenticate(user=user_no_tenant)
    resp = client.get('/api/v1/skills/?mine=true')
    assert resp.status_code == 200
    results = resp.data['results'] if 'results' in resp.data else resp.data
    assert results == []


@pytest.mark.django_db
def test_mine_false_returns_full_catalog():
    """Without ?mine=true the full visible catalog is returned."""
    tenant_a = _make_tenant('c')
    user_a = User.objects.create_user(username=f'uc-{uuid.uuid4().hex[:6]}', password='x')
    TenantUser.objects.create(tenant=tenant_a, user=user_a)
    tenant_b = _make_tenant('d')

    SkillRelease.objects.create(
        name='own-skill', version='v1', oss_key='skills/o/v1.tar.gz',
        hivecore_type='knowledge', is_current=True, is_public=True,
        tier=SkillRelease.Tier.BETA, created_by_tenant=tenant_a,
    )
    SkillRelease.objects.create(
        name='other-skill', version='v1', oss_key='skills/x/v1.tar.gz',
        hivecore_type='knowledge', is_current=True, is_public=True,
        tier=SkillRelease.Tier.BETA, created_by_tenant=tenant_b,
    )

    client = APIClient()
    client.force_authenticate(user=user_a)
    resp = client.get('/api/v1/skills/')
    assert resp.status_code == 200
    names = [x['name'] for x in (resp.data.get('results') or resp.data)]
    assert 'own-skill' in names
    assert 'other-skill' in names
