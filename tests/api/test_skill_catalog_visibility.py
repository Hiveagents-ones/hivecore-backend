import os

# Must precede rest_framework imports — DRF reads settings at class-definition
# time (rest_framework/test.py:138 triggers ``api_settings.TEST_REQUEST_RENDERER_CLASSES``).
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings_test")

import pytest


@pytest.fixture
def make_skill(db):
    from execution.models import SkillRelease

    def _make(**kwargs):
        defaults = {
            'name': 'probe',
            'version': 'v1',
            'oss_key': 'skills/probe/v1.tar.gz',
            'hivecore_type': SkillRelease.HivecoreType.KNOWLEDGE,
            'hivecore_tier': SkillRelease.HivecoreTier.WORKSHOP,
            'is_current': True,
            'is_public': True,
            'tier': SkillRelease.Tier.PRODUCTION,
        }
        defaults.update(kwargs)
        return SkillRelease.objects.create(**defaults)
    return _make


@pytest.mark.django_db
def test_catalog_excludes_experimental_tier(make_skill):
    """experimental tier must not appear in catalog list (Phase B §3.3)."""
    from django.contrib.auth import get_user_model
    from rest_framework.test import APIClient
    from execution.models import SkillRelease

    make_skill(name='exp-skill', version='v1', tier=SkillRelease.Tier.EXPERIMENTAL)
    make_skill(name='beta-skill', version='v1', tier=SkillRelease.Tier.BETA)
    make_skill(name='prod-skill', version='v1', tier=SkillRelease.Tier.PRODUCTION)

    User = get_user_model()
    u = User.objects.create_user(username='reader', password='x')
    client = APIClient()
    client.force_authenticate(user=u)

    resp = client.get('/api/v1/skills/?page_size=50')
    assert resp.status_code == 200
    names = {item['name'] for item in resp.json()['results']}
    assert 'beta-skill' in names
    assert 'prod-skill' in names
    assert 'exp-skill' not in names
