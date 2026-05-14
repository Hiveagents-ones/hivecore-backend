"""Unit tests for :func:`build_proposal` (P-G.4 Task 7, builder).

Three tests cover the three buckets returned by the builder:
``auto_install`` (platform + granted), ``to_propose`` (user must
approve), and ``unknown`` (no current SkillRelease).
"""

import pytest
from decimal import Decimal

from django.contrib.auth import get_user_model

from api.models import Project
from execution.models import ProjectSkillGrant, SkillRelease
from tenants.models import Tenant, TenantUser

User = get_user_model()


@pytest.fixture
def setup(db):
    t = Tenant.objects.create(name='t', slug='t')
    u = User.objects.create_user(
        username='u', email='u@x.com', password='pw',
    )
    TenantUser.objects.create(tenant=t, user=u, role='owner')
    p = Project.objects.create(name='p', tenant=t)
    SkillRelease.objects.create(
        name='django-orm-basics', version='2026-05-14-001',
        oss_key='skills/django-orm-basics/2026-05-14-001.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        tier=SkillRelease.Tier.PRODUCTION, is_current=True,
        author_user=None,  # platform
    )
    SkillRelease.objects.create(
        name='tenant-skill', version='2026-05-14-001',
        oss_key='skills/tenant-skill/2026-05-14-001.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.WORKFLOW,
        tier=SkillRelease.Tier.BETA, is_current=True,
        author_user=u,
        royalty_percent=Decimal('10'),
        est_cost_cny=Decimal('0.05'),
    )
    return p, u


@pytest.mark.django_db
def test_builder_partitions_platform_and_proposed(setup):
    p, _ = setup
    from orchestration.composer.skill_proposal_builder import build_proposal
    result = build_proposal(
        project=p,
        suggested_by_agent={
            'backend-1': ['django-orm-basics', 'tenant-skill'],
            'frontend-1': ['django-orm-basics'],
        },
    )
    assert set(result['auto_install']) == {'django-orm-basics'}
    assert len(result['to_propose']) == 1
    item = result['to_propose'][0]
    assert item['name'] == 'tenant-skill'
    assert item['requested_by_agents'] == ['backend-1']
    assert item['est_cost_cny'] == '0.0500'


@pytest.mark.django_db
def test_builder_drops_granted_skills(setup):
    p, _ = setup
    ProjectSkillGrant.objects.create(project=p, skill_name='tenant-skill')
    from orchestration.composer.skill_proposal_builder import build_proposal
    result = build_proposal(
        project=p,
        suggested_by_agent={'a': ['tenant-skill']},
    )
    assert 'tenant-skill' in result['auto_install']
    assert result['to_propose'] == []


@pytest.mark.django_db
def test_builder_ignores_unknown_skill(setup):
    p, _ = setup
    from orchestration.composer.skill_proposal_builder import build_proposal
    result = build_proposal(
        project=p,
        suggested_by_agent={'a': ['nonexistent-skill']},
    )
    assert result['unknown'] == ['nonexistent-skill']
    assert result['to_propose'] == []
    assert result['auto_install'] == []
