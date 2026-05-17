"""Tests for Creator Dashboard API 套 3 (T22)."""
import os

# Must precede rest_framework imports — DRF reads settings at class-definition
# time (rest_framework/test.py triggers TEST_REQUEST_RENDERER_CLASSES).
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings_test")

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from execution.models import SkillRelease


@pytest.mark.django_db
def test_authored_skills_lists_user_owned():
    user_model = get_user_model()
    me = user_model.objects.create_user('me', 'me@x.com', 'p')
    other = user_model.objects.create_user('other', 'other@x.com', 'p')

    SkillRelease.objects.create(
        name='mine', version='v1',
        oss_key='skills/mine/v1.tar.gz',
        hivecore_type='knowledge', hivecore_tier='workshop',
        is_current=True, tier='production',
        author_user=me,
    )
    SkillRelease.objects.create(
        name='theirs', version='v1',
        oss_key='skills/theirs/v1.tar.gz',
        hivecore_type='knowledge', hivecore_tier='workshop',
        is_current=True, tier='production',
        author_user=other,
    )
    client = APIClient()
    client.force_authenticate(user=me)
    resp = client.get('/api/v1/me/authored-skills/')
    assert resp.status_code == 200
    names = {item['name'] for item in resp.json()['results']}
    assert names == {'mine'}


@pytest.mark.django_db
def test_adoption_curve_returns_empty_for_no_authored():
    user_model = get_user_model()
    me = user_model.objects.create_user('me2', 'me2@x.com', 'p')
    client = APIClient()
    client.force_authenticate(user=me)
    resp = client.get('/api/v1/me/skill-adoption-curve/?days=7')
    assert resp.status_code == 200
    body = resp.json()
    assert body['overall']['invocations_total'] == 0
    assert body['per_day'] == []


@pytest.mark.django_db
def test_failure_modes_empty_when_no_failed_runs():
    user_model = get_user_model()
    me = user_model.objects.create_user('me3', 'me3@x.com', 'p')
    client = APIClient()
    client.force_authenticate(user=me)
    resp = client.get('/api/v1/me/skill-failure-modes/')
    assert resp.status_code == 200
    assert resp.json()['failure_modes'] == []
