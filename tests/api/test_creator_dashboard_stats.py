"""Tests for GET /api/v1/me/dashboard-stats/ (波 2 Task 3)."""
from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from execution.models import SkillDailyMetric, SkillRelease

User = get_user_model()


@pytest.fixture
def authed_client(db):
    user = User.objects.create_user(username='c-d-1', password='x')
    client = APIClient()
    client.force_authenticate(user=user)
    return client, user


@pytest.mark.django_db
def test_dashboard_stats_zero_when_no_skills(authed_client):
    client, _ = authed_client
    resp = client.get('/api/v1/me/dashboard-stats/')
    assert resp.status_code == 200
    assert resp.data['total_calls'] == 0
    assert resp.data['online_count'] == 0
    assert resp.data['total_users'] == 0
    assert resp.data['total_income'] == 0
    assert resp.data['pending_income'] == 0
    assert resp.data['promotion_count'] == 0


@pytest.mark.django_db
def test_dashboard_stats_aggregates_last_7d(authed_client):
    client, user = authed_client
    rel = SkillRelease.objects.create(
        name='sk-dash', version='v1', oss_key='x',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        tier=SkillRelease.Tier.BETA, is_current=True,
        author_user=user, price_credits=100,
        royalty_percent=Decimal('20.0'),
    )
    today = date.today()
    # 3 days inside the 7-day window
    for offset in [0, 1, 2]:
        SkillDailyMetric.objects.create(
            skill_release=rel, date=today - timedelta(days=offset),
            invocation_count=10, helpful_count=9,
            credits_earned=1000, unique_users=2,
        )
    # 1 day in prev 7-day window (for WoW)
    SkillDailyMetric.objects.create(
        skill_release=rel, date=today - timedelta(days=10),
        invocation_count=20, helpful_count=15,
        credits_earned=2000, unique_users=3,
    )
    resp = client.get('/api/v1/me/dashboard-stats/')
    assert resp.status_code == 200
    assert resp.data['total_calls'] == 30  # 10×3 in last 7d
    assert resp.data['total_users'] == 6   # 2×3
    assert resp.data['total_income'] == 3000  # 1000×3
    assert resp.data['online_count'] == 1
    # pending_income = 3000 × 20/100 = 600
    assert resp.data['pending_income'] == 600
    # trend: cur=30 / prev=20 → +50%
    assert resp.data['total_calls_trend_pct'] == 50.0


@pytest.mark.django_db
def test_dashboard_stats_promotion_count(authed_client):
    """promotion_count = online skills with last-30d invocations < threshold."""
    client, user = authed_client
    rel_low = SkillRelease.objects.create(
        name='sk-low', version='v1', oss_key='x',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        tier=SkillRelease.Tier.BETA, is_current=True,
        author_user=user,
    )
    rel_high = SkillRelease.objects.create(
        name='sk-high', version='v1', oss_key='x',
        hivecore_type=SkillRelease.HivecoreType.WORKFLOW,
        tier=SkillRelease.Tier.BETA, is_current=True,
        author_user=user,
    )
    today = date.today()
    # low: 30-day total < 1000 → promotion
    SkillDailyMetric.objects.create(
        skill_release=rel_low, date=today,
        invocation_count=50, helpful_count=40,
    )
    # high: 30-day total >= 1000 → online
    SkillDailyMetric.objects.create(
        skill_release=rel_high, date=today,
        invocation_count=2000, helpful_count=1800,
    )
    resp = client.get('/api/v1/me/dashboard-stats/')
    assert resp.data['online_count'] == 2
    assert resp.data['promotion_count'] == 1
