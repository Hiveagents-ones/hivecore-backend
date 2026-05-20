"""Tests for SkillCreatorSession materials presigned-upload action."""
import pytest
from unittest.mock import patch, MagicMock
from rest_framework.test import APIClient
from django.contrib.auth import get_user_model
from execution.models import SkillCreatorSession

User = get_user_model()


@pytest.fixture
def authed_client(db):
    user = User.objects.create_user(username='m1', password='x')
    client = APIClient()
    client.force_authenticate(user=user)
    return client, user


@pytest.fixture
def in_progress_session(authed_client):
    _, user = authed_client
    return SkillCreatorSession.objects.create(
        user=user, status=SkillCreatorSession.Status.IN_PROGRESS,
    )


@pytest.mark.django_db
def test_presigned_upload_returns_url_and_key(authed_client, in_progress_session):
    client, _ = authed_client
    fake_url = 'https://hive-preview-cache.oss-cn-hangzhou.aliyuncs.com/x?sig=…'
    with patch(
        'api.views_skill_wizard._sign_oss_put',
        return_value=(fake_url, '2026-05-20T10:30:00Z'),
    ):
        resp = client.post(
            f'/api/v1/skill-creator/sessions/{in_progress_session.id}/materials/presigned-upload/',
            {'filename': 'data.py', 'size_bytes': 4096, 'mime_type': 'text/x-python'},
            format='json',
        )
    assert resp.status_code == 200, resp.content
    assert resp.data['upload_url'] == fake_url
    assert 'skill-creator/' in resp.data['oss_key']
    assert resp.data['oss_key'].endswith('-data.py')


@pytest.mark.django_db
def test_presigned_upload_rejects_oversize(authed_client, in_progress_session):
    client, _ = authed_client
    resp = client.post(
        f'/api/v1/skill-creator/sessions/{in_progress_session.id}/materials/presigned-upload/',
        {'filename': 'huge.py', 'size_bytes': 10 * 1024 * 1024,
         'mime_type': 'text/x-python'},
        format='json',
    )
    assert resp.status_code == 413


@pytest.mark.django_db
def test_presigned_upload_rejects_bad_mime(authed_client, in_progress_session):
    client, _ = authed_client
    resp = client.post(
        f'/api/v1/skill-creator/sessions/{in_progress_session.id}/materials/presigned-upload/',
        {'filename': 'evil.exe', 'size_bytes': 1024,
         'mime_type': 'application/x-msdownload'},
        format='json',
    )
    assert resp.status_code == 415


@pytest.mark.django_db
def test_presigned_upload_rejects_terminal_session(authed_client):
    client, user = authed_client
    s = SkillCreatorSession.objects.create(
        user=user, status=SkillCreatorSession.Status.PUBLISHED,
    )
    with patch(
        'api.views_skill_wizard._sign_oss_put',
        return_value=('https://x', '2026-05-20T10:30:00Z'),
    ):
        resp = client.post(
            f'/api/v1/skill-creator/sessions/{s.id}/materials/presigned-upload/',
            {'filename': 'data.py', 'size_bytes': 100, 'mime_type': 'text/x-python'},
            format='json',
        )
    assert resp.status_code == 409
