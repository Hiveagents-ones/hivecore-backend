import os

# Must precede rest_framework imports — DRF reads settings at class-definition
# time (rest_framework/test.py:138 triggers ``api_settings.TEST_REQUEST_RENDERER_CLASSES``).
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings_test")

import pytest
from rest_framework import status


@pytest.mark.django_db
def test_skill_create_serializer_accepts_is_public():
    from api.serializers_skill_creator import SkillCreateSerializer
    payload = {
        'name': 'sample-skill-' + 'a' * 4,
        'version': 'v1',
        'oss_key': 'skills/sample/v1.tar.gz',
        'sha256': 'a' * 64,
        'hivecore_type': 'knowledge',
        'hivecore_tier': 'workshop',
        'description': 'sample',
        'description_short': 'use when sampling',
        'is_public': True,
    }
    s = SkillCreateSerializer(data=payload)
    assert s.is_valid(), s.errors
    assert s.validated_data['is_public'] is True


from unittest.mock import patch
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient


@pytest.mark.django_db
def test_create_skill_returns_409_on_semantic_duplicate(settings):
    """When check_duplicate_sync flags duplicate, POST /skills/ returns 409
    with the structured contract."""
    settings.SKILL_DEDUP_ENABLED = True
    settings.SKILL_EVALUATION_ENABLED = False  # avoid Celery dependency

    from execution.models import SkillRelease
    existing = SkillRelease.objects.create(
        name='django-rest-best-practices',
        version='v1',
        oss_key='skills/django-rest-best-practices/v1.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
        is_public=True,
        is_current=True,
        tier=SkillRelease.Tier.PRODUCTION,
        description_short='Django REST endpoints, viewsets, serializers.',
    )

    User = get_user_model()
    user = User.objects.create_user(username='probe', password='x')
    client = APIClient()
    client.force_authenticate(user=user)

    payload = {
        'name': 'django-rest-fancy',
        'version': 'v1',
        'oss_key': 'skills/django-rest-fancy/v1.tar.gz',
        'sha256': 'a' * 64,
        'hivecore_type': 'knowledge',
        'hivecore_tier': 'workshop',
        'description': 'Use when building Django REST APIs.',
        'description_short': 'Use when building Django REST APIs.',
        'is_public': True,
    }

    with patch(
        'orchestration.composer.skill_dedup.check_duplicate_sync',
        return_value={
            'is_duplicate': True,
            'similar_to': existing,
            'cosine_similarity': 0.78,
            'judge_reason': 'Both cover Django REST.',
        },
    ):
        resp = client.post('/api/v1/skills/', payload, format='json')

    assert resp.status_code == status.HTTP_409_CONFLICT
    body = resp.json()
    assert body['code'] == 'SEMANTIC_DUPLICATE'
    assert body['similar_to']['name'] == 'django-rest-best-practices'
    assert 0.7 < body['similar_to']['cosine_similarity'] < 0.9


@pytest.mark.django_db
def test_create_skill_fails_open_when_judge_errors(settings):
    """If check_duplicate_sync raises, fall back to creating the skill (U2 fail-open)."""
    settings.SKILL_DEDUP_ENABLED = True
    settings.SKILL_EVALUATION_ENABLED = False

    User = get_user_model()
    user = User.objects.create_user(username='probe2', password='x')
    client = APIClient()
    client.force_authenticate(user=user)

    payload = {
        'name': 'new-skill-foo',
        'version': 'v1',
        'oss_key': 'skills/new-skill-foo/v1.tar.gz',
        'sha256': 'b' * 64,
        'hivecore_type': 'knowledge',
        'hivecore_tier': 'workshop',
        'description': 'Use when foo.',
        'description_short': 'Use when foo.',
        'is_public': True,
    }
    with patch(
        'orchestration.composer.skill_dedup.check_duplicate_sync',
        side_effect=RuntimeError('DashScope quota exceeded'),
    ):
        resp = client.post('/api/v1/skills/', payload, format='json')
    assert resp.status_code == status.HTTP_201_CREATED
