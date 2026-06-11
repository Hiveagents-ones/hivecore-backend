"""Tests for the skill catalog endpoint GET /api/v1/skills/ (P-G.4 Task 3)."""
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from execution.models import SkillRelease
from tenants.models import Tenant, TenantUser

User = get_user_model()


@pytest.fixture
def two_tenants_with_skills(db):
    """Two tenants, three skills: platform + t1-private + t2-private.

    User-to-tenant association uses :class:`tenants.models.TenantUser`
    (the codebase's canonical link). ``request.tenant`` is normally set
    by ``TenantMiddleware`` for API-key / subdomain auth; for
    ``force_authenticate``-style tests we instead resolve tenant from
    ``request.user.tenant_profile`` inside the viewset.
    """
    t1 = Tenant.objects.create(name='t1', slug='t1', api_key='k1')
    t2 = Tenant.objects.create(name='t2', slug='t2', api_key='k2')
    u1 = User.objects.create_user(
        username='u1', email='u1@x.com', password='pw',
    )
    TenantUser.objects.create(tenant=t1, user=u1, role='owner')
    # Platform skill (no tenant) — visible to all. Phase B: must set
    # is_public=True; the data migration 0024 does this for existing rows.
    SkillRelease.objects.create(
        name='platform-skill', version='2026-05-14-001',
        oss_key='skills/platform-skill/2026-05-14-001.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        tier=SkillRelease.Tier.PRODUCTION, is_current=True,
        is_public=True,
        description_short='Platform-provided.',
        est_cost_cny=Decimal('0.0100'),
    )
    # Tenant-1 authored skill — only t1 sees.
    SkillRelease.objects.create(
        name='t1-private-skill', version='2026-05-14-001',
        oss_key='skills/t1-private-skill/2026-05-14-001.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.WORKFLOW,
        tier=SkillRelease.Tier.BETA, is_current=True,
        created_by_tenant=t1,
        description_short='Tenant 1 private.',
    )
    # Tenant-2 authored skill — t1 does NOT see.
    SkillRelease.objects.create(
        name='t2-private-skill', version='2026-05-14-001',
        oss_key='skills/t2-private-skill/2026-05-14-001.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.WORKFLOW,
        tier=SkillRelease.Tier.BETA, is_current=True,
        created_by_tenant=t2,
        description_short='Tenant 2 private.',
    )
    return t1, t2, u1


@pytest.mark.django_db
def test_catalog_returns_platform_plus_own_tenant_only(two_tenants_with_skills):
    _, _, u1 = two_tenants_with_skills
    client = APIClient()
    client.force_authenticate(user=u1)
    resp = client.get('/api/v1/skills/')
    assert resp.status_code == 200
    names = {item['name'] for item in resp.json()['results']}
    assert names == {'platform-skill', 't1-private-skill'}


@pytest.mark.django_db
def test_catalog_only_returns_current_versions(two_tenants_with_skills):
    _, _, u1 = two_tenants_with_skills
    # Add a non-current version of platform-skill.
    SkillRelease.objects.create(
        name='platform-skill', version='2026-04-01-old',
        oss_key='skills/platform-skill/2026-04-01-old.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        tier=SkillRelease.Tier.PRODUCTION, is_current=False,
        is_public=True,
    )
    client = APIClient()
    client.force_authenticate(user=u1)
    resp = client.get('/api/v1/skills/')
    assert resp.status_code == 200
    versions = {item['version'] for item in resp.json()['results']}
    assert versions == {'2026-05-14-001'}  # only the current one


@pytest.mark.django_db
def test_catalog_unauthenticated_rejected():
    resp = APIClient().get('/api/v1/skills/')
    assert resp.status_code in (401, 403)


@pytest.mark.django_db
def test_catalog_filters_by_name_in(two_tenants_with_skills):
    """Phase A.1: ``?name=a&name=b`` filters to those names (tenant ACL still applied).

    Used by the ECI-side ``skill_proposal_builder`` to resolve a batch of
    suggested skill names without importing Django ORM.
    """
    _, _, u1 = two_tenants_with_skills
    client = APIClient()
    client.force_authenticate(user=u1)
    resp = client.get(
        '/api/v1/skills/?name=platform-skill&name=t2-private-skill',
    )
    assert resp.status_code == 200
    names = {item['name'] for item in resp.json()['results']}
    # t2-private-skill is filtered out by tenant ACL even though the
    # caller asked for it by name; only platform-skill is returned.
    assert names == {'platform-skill'}


@pytest.mark.django_db
def test_catalog_search_filters_name_and_description(two_tenants_with_skills):
    """P-G.5 Task 2: ?search=<term> matches name + description_short."""
    _, _, u1 = two_tenants_with_skills
    # Add a skill whose only match is in description_short.
    SkillRelease.objects.create(
        name='other-skill', version='2026-05-15-001',
        oss_key='skills/other-skill/2026-05-15-001.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.WORKFLOW,
        tier=SkillRelease.Tier.PRODUCTION, is_current=True,
        is_public=True,
        description_short='Streaming patterns for FastAPI.',
    )
    client = APIClient()
    client.force_authenticate(user=u1)
    resp = client.get('/api/v1/skills/?search=streaming')
    assert resp.status_code == 200
    names = {item['name'] for item in resp.json()['results']}
    assert 'other-skill' in names  # matched by description
    assert 't1-private-skill' not in names  # no match
