"""Tests for ?with_metrics=true on SkillCatalogViewSet (波 2 Task 4)."""
from datetime import date, timedelta

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient
from execution.models import SkillRelease, SkillDailyMetric

User = get_user_model()


@pytest.mark.django_db
def test_with_metrics_injects_metrics_dict():
    user = User.objects.create_user(username='wm1', password='x')
    rel = SkillRelease.objects.create(
        name='sk-wm', version='v1', oss_key='x',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        tier=SkillRelease.Tier.BETA, is_current=True,
        is_public=True, author_user=user,
    )
    today = date.today()
    for offset in range(3):
        SkillDailyMetric.objects.create(
            skill_release=rel, date=today - timedelta(days=offset),
            invocation_count=50, helpful_count=45,
            credits_earned=500, unique_users=3,
        )
    client = APIClient()
    client.force_authenticate(user=user)
    resp = client.get('/api/v1/skills/?with_metrics=true')
    assert resp.status_code == 200
    items = resp.data.get('results') or resp.data
    match = next((x for x in items if x['name'] == 'sk-wm'), None)
    assert match is not None
    assert 'metrics' in match
    assert match['metrics']['call_count'] == 150  # 50 × 3
    assert match['metrics']['success_count'] == 135  # 45 × 3
    assert match['metrics']['success_rate'] == 90.0
    assert match['metrics']['credits_earned'] == 1500
    assert match['metrics']['unique_users'] == 9  # 3 × 3 (note: sum not distinct)
    assert match['lifecycle'] in ('promotion', 'online')


@pytest.mark.django_db
def test_without_metrics_omits_metrics_dict():
    user = User.objects.create_user(username='wm2', password='x')
    rel = SkillRelease.objects.create(
        name='sk-no-wm', version='v1', oss_key='x',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        tier=SkillRelease.Tier.BETA, is_current=True, is_public=True,
        author_user=user,
    )
    client = APIClient()
    client.force_authenticate(user=user)
    resp = client.get('/api/v1/skills/')
    items = resp.data.get('results') or resp.data
    match = next((x for x in items if x['name'] == 'sk-no-wm'), None)
    assert match is not None
    assert 'metrics' not in match
    assert 'lifecycle' not in match
