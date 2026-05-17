"""Tests for daily_skill_evaluation_task (T20)."""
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
