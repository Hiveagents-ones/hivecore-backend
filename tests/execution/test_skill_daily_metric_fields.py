"""Tests for SkillDailyMetric.credits_earned + unique_users (波 2 Task 1)."""
from datetime import date

import pytest
from execution.models import SkillDailyMetric, SkillRelease


@pytest.fixture
def release(db):
    return SkillRelease.objects.create(
        name='wave2-metric-t', version='v1',
        oss_key='skills/wave2-metric-t/v1.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
    )


@pytest.mark.django_db
def test_skill_daily_metric_defaults_zero(release):
    m = SkillDailyMetric.objects.create(skill_release=release, date=date(2026, 5, 19))
    assert m.credits_earned == 0
    assert m.unique_users == 0


@pytest.mark.django_db
def test_skill_daily_metric_accepts_credits_and_users(release):
    m = SkillDailyMetric.objects.create(
        skill_release=release, date=date(2026, 5, 19),
        invocation_count=10, helpful_count=8,
        credits_earned=1500, unique_users=4,
    )
    m.refresh_from_db()
    assert m.credits_earned == 1500
    assert m.unique_users == 4
