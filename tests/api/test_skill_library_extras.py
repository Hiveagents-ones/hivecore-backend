"""Tests for SkillCatalogViewSet usage-stats + test-report extras (T17)."""
import os

# Must precede rest_framework imports — DRF reads settings at class-definition
# time (rest_framework/test.py triggers TEST_REQUEST_RENDERER_CLASSES).
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings_test")

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from execution.models import SkillRelease


@pytest.mark.django_db
def test_usage_stats_returns_empty_for_unused_skill():
    rel = SkillRelease.objects.create(
        name='probe-usage', version='v1',
        oss_key='skills/probe-usage/v1.tar.gz',
        hivecore_type='knowledge', hivecore_tier='workshop',
        is_current=True, is_public=True, tier='production',
    )
    u = get_user_model().objects.create_user('lib1', 'lib1@x.com', 'p')
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.get(f'/api/v1/skills/{rel.id}/usage-stats/?days=7')
    assert resp.status_code == 200
    body = resp.json()
    assert body['invocation_count_total'] == 0
    assert body['daily_series'] == []


@pytest.mark.django_db
def test_test_report_404_when_no_scenarios():
    rel = SkillRelease.objects.create(
        name='probe-report', version='v1',
        oss_key='skills/probe-report/v1.tar.gz',
        hivecore_type='knowledge', hivecore_tier='workshop',
        is_current=True, is_public=True, tier='production',
    )
    u = get_user_model().objects.create_user('lib2', 'lib2@x.com', 'p')
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.get(f'/api/v1/skills/{rel.id}/test-report/')
    assert resp.status_code == 404
