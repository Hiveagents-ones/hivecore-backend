"""Tests for SkillCatalogSerializer exposing new fields (波 1 Task 5)."""
import pytest
from rest_framework.test import APIClient
from django.contrib.auth import get_user_model
from execution.models import SkillRelease

User = get_user_model()


@pytest.mark.django_db
def test_catalog_serializer_exposes_price_tags_is_public():
    user = User.objects.create_user(username='c1', password='x')
    rel = SkillRelease.objects.create(
        name='catalog-t', version='v1',
        oss_key='skills/catalog-t/v1.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        tier=SkillRelease.Tier.BETA,
        is_public=True, is_current=True,
        price_credits=200,
        tags=['demo', 'test'],
    )
    client = APIClient()
    client.force_authenticate(user=user)
    resp = client.get('/api/v1/skills/')
    assert resp.status_code == 200
    items = resp.data.get('results') or resp.data
    match = next((x for x in items if x['name'] == 'catalog-t'), None)
    assert match is not None, f'catalog-t not in {items!r}'
    assert match['price_credits'] == 200
    assert match['tags'] == ['demo', 'test']
    assert match['is_public'] is True
