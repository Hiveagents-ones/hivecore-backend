"""Tests for SkillCreatorSession publish flow with new fields."""
import pytest
from rest_framework.test import APIClient
from django.contrib.auth import get_user_model
from execution.models import SkillCreatorSession, SkillRelease

User = get_user_model()


@pytest.fixture
def authed_client(db):
    user = User.objects.create_user(username='creator-1', password='x')
    client = APIClient()
    client.force_authenticate(user=user)
    return client, user


@pytest.fixture
def ready_session(authed_client):
    _client, user = authed_client
    return SkillCreatorSession.objects.create(
        user=user,
        status=SkillCreatorSession.Status.TEST_DONE,
        draft_metadata={'name': 'data-cleaner', 'hivecore_type': 'knowledge'},
        draft_skill_md_body='# data-cleaner\n\nClean noisy data...',
    )


@pytest.mark.django_db
def test_publish_with_new_fields_writes_to_skill_release(authed_client, ready_session):
    client, _user = authed_client
    resp = client.post(
        f'/api/v1/skill-creator/sessions/{ready_session.id}/publish/',
        {
            'version': 'v1',
            'is_public': False,
            'price_credits': 150,
            'tags': ['数据清洗', 'Python'],
        },
        format='json',
    )
    assert resp.status_code == 201, resp.content
    rel = SkillRelease.objects.get(pk=resp.data['skill_release_id'])
    assert rel.price_credits == 150
    assert rel.tags == ['数据清洗', 'Python']
    assert rel.is_public is False


@pytest.mark.django_db
def test_publish_rejects_too_many_tags(authed_client, ready_session):
    client, _user = authed_client
    resp = client.post(
        f'/api/v1/skill-creator/sessions/{ready_session.id}/publish/',
        {
            'version': 'v1', 'is_public': False, 'price_credits': 0,
            'tags': ['t1', 't2', 't3', 't4', 't5', 't6', 't7', 't8', 't9'],
        },
        format='json',
    )
    assert resp.status_code == 400


@pytest.mark.django_db
def test_publish_rejects_negative_price(authed_client, ready_session):
    client, _user = authed_client
    resp = client.post(
        f'/api/v1/skill-creator/sessions/{ready_session.id}/publish/',
        {
            'version': 'v1', 'is_public': False, 'price_credits': -1,
            'tags': [],
        },
        format='json',
    )
    assert resp.status_code == 400


@pytest.mark.django_db
def test_publish_defaults_when_new_fields_omitted(authed_client, ready_session):
    """向后兼容:旧客户端不传新字段应仍能 publish。"""
    client, _user = authed_client
    resp = client.post(
        f'/api/v1/skill-creator/sessions/{ready_session.id}/publish/',
        {'version': 'v1', 'is_public': False},
        format='json',
    )
    assert resp.status_code == 201, resp.content
    rel = SkillRelease.objects.get(pk=resp.data['skill_release_id'])
    assert rel.price_credits == 0
    assert rel.tags == []
