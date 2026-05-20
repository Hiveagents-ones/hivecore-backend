"""Tests for daily_skill_evaluation_task (T20)."""
import uuid
from datetime import date, timedelta

import pytest
from django.utils import timezone


@pytest.mark.django_db
def test_daily_skill_evaluation_aggregates_records():
    from api.models import Project
    from execution.models import (
        SkillAdoptionRecord,
        SkillDailyMetric,
        SkillRelease,
    )

    project = Project.objects.create(name='probe-daily')
    rel = SkillRelease.objects.create(
        name='daily-skill', version='v1',
        oss_key='skills/daily-skill/v1.tar.gz',
        hivecore_type='knowledge', hivecore_tier='workshop',
        is_current=True, is_public=True, tier='production',
    )
    yesterday = date.today() - timedelta(days=1)
    # Create adoption records dated yesterday (back-dating via update()
    # since recorded_at is auto_now_add).
    for i in range(3):
        rec = SkillAdoptionRecord.objects.create(
            skill_release=rel, project=project,
            round_seq=i, agent_runtime_id=f'Agent-{i}',
            invocation_count=1,
        )
        backdated = timezone.now().replace(
            year=yesterday.year, month=yesterday.month, day=yesterday.day,
        )
        SkillAdoptionRecord.objects.filter(pk=rec.pk).update(
            recorded_at=backdated,
        )

    from orchestration.tasks import daily_skill_evaluation_task

    result = daily_skill_evaluation_task.run(yesterday.isoformat())
    assert result['skills_processed'] == 1

    metric = SkillDailyMetric.objects.get(skill_release=rel, date=yesterday)
    assert metric.invocation_count == 3


@pytest.mark.django_db
def test_daily_skill_evaluation_empty_returns_zero():
    from orchestration.tasks import daily_skill_evaluation_task

    target = (date.today() - timedelta(days=2)).isoformat()
    result = daily_skill_evaluation_task.run(target)
    assert result == {'date': target, 'skills_processed': 0}


# ---------------------------------------------------------------------------
# Wave 2 Task 2: credits_earned + unique_users fixtures and tests
# ---------------------------------------------------------------------------


@pytest.fixture
def create_adoption_fixture(db):
    """Create SkillAdoptionRecord rows for a single project, backdated to yesterday."""

    def _make(invocation_counts):
        from api.models import Project
        from execution.models import SkillAdoptionRecord, SkillRelease
        from tenants.models import Tenant

        slug = uuid.uuid4().hex[:12]
        tenant = Tenant.objects.create(name=f'tenant-{slug}', slug=slug)
        proj = Project.objects.create(name='p', tenant=tenant)
        rel = SkillRelease.objects.create(
            name=f'sk-{uuid.uuid4().hex[:6]}',
            version='v1',
            oss_key='x',
            hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        )
        yesterday = date.today() - timedelta(days=1)
        records = []
        for i, inv_count in enumerate(invocation_counts):
            rec = SkillAdoptionRecord.objects.create(
                skill_release=rel,
                project=proj,
                round_seq=i,
                agent_runtime_id=f'agt-{i}-{slug}',
                invocation_count=inv_count,
            )
            backdated = timezone.now().replace(
                year=yesterday.year, month=yesterday.month, day=yesterday.day,
            )
            SkillAdoptionRecord.objects.filter(pk=rec.pk).update(recorded_at=backdated)
            records.append(rec)
        return rel, proj

    return _make


@pytest.fixture
def create_adoption_fixture_users(db):
    """Create SkillAdoptionRecord rows from multiple distinct tenants, backdated to yesterday."""

    def _make(owner_count, records_per_owner):
        from api.models import Project
        from execution.models import SkillAdoptionRecord, SkillRelease
        from tenants.models import Tenant

        rel = SkillRelease.objects.create(
            name=f'sk-{uuid.uuid4().hex[:6]}',
            version='v1',
            oss_key='x',
            hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        )
        yesterday = date.today() - timedelta(days=1)
        all_records = []
        round_seq = 0
        for owner_idx in range(owner_count):
            slug = uuid.uuid4().hex[:12]
            tenant = Tenant.objects.create(name=f'tenant-{slug}', slug=slug)
            proj = Project.objects.create(name=f'proj-{slug}', tenant=tenant)
            count = records_per_owner[owner_idx] if owner_idx < len(records_per_owner) else 1
            for _ in range(count):
                rec = SkillAdoptionRecord.objects.create(
                    skill_release=rel,
                    project=proj,
                    round_seq=round_seq,
                    agent_runtime_id=f'agt-{round_seq}-{slug}',
                    invocation_count=1,
                )
                backdated = timezone.now().replace(
                    year=yesterday.year, month=yesterday.month, day=yesterday.day,
                )
                SkillAdoptionRecord.objects.filter(pk=rec.pk).update(recorded_at=backdated)
                all_records.append(rec)
                round_seq += 1
        return rel, all_records

    return _make


@pytest.mark.django_db
def test_daily_aggregation_computes_credits_earned(create_adoption_fixture):
    """credits_earned = Σ(price_credits × invocation_count) for the day."""
    from execution.models import SkillDailyMetric
    from orchestration.tasks import daily_skill_evaluation_task

    # Set up: 1 skill with price_credits=150, 2 adoption records with inv_count 5 + 3
    rel, _proj = create_adoption_fixture(invocation_counts=[5, 3])
    rel.price_credits = 150
    rel.save(update_fields=['price_credits'])

    yesterday = (date.today() - timedelta(days=1)).isoformat()
    daily_skill_evaluation_task.run(yesterday)

    m = SkillDailyMetric.objects.get(skill_release=rel, date=yesterday)
    assert m.invocation_count == 8
    assert m.credits_earned == 150 * 8  # 1200


@pytest.mark.django_db
def test_daily_aggregation_counts_unique_users(create_adoption_fixture_users):
    """unique_users = distinct Project.tenant_id for the day."""
    from execution.models import SkillDailyMetric
    from orchestration.tasks import daily_skill_evaluation_task

    # Set up: 3 adoption records from 2 distinct tenants (owners)
    rel, _records = create_adoption_fixture_users(owner_count=2, records_per_owner=[2, 1])

    yesterday = (date.today() - timedelta(days=1)).isoformat()
    daily_skill_evaluation_task.run(yesterday)

    m = SkillDailyMetric.objects.get(skill_release=rel, date=yesterday)
    assert m.unique_users == 2
