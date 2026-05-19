"""POST /skill-creator/sessions/{id}/preview/ endpoint (Phase D Task 14)."""
import pytest
from unittest.mock import patch
from rest_framework.test import APIClient
from rest_framework import status


@pytest.mark.django_db
def test_preview_returns_202_with_task_id_and_centrifugo_channel():
    from django.contrib.auth import get_user_model
    from execution.models import SkillCreatorSession
    from tenants.models import Tenant

    User = get_user_model()
    user = User.objects.create(username='wizard-user', password='x')
    tenant = Tenant.objects.create(name='wiz')
    sess = SkillCreatorSession.objects.create(
        user=user, tenant=tenant,
        draft_skill_md_body='# Some skill\n',
        draft_metadata={'name': 'my-skill'},
    )

    client = APIClient()
    client.force_authenticate(user=user)

    with patch(
        'api.views_skill_wizard.unified_skill_pipeline.apply_async',
    ) as mock_apply:
        mock_apply.return_value.id = 'task-uuid-1'
        resp = client.post(
            f'/api/v1/skill-creator/sessions/{sess.id}/preview/',
            data={},
        )

    assert resp.status_code == status.HTTP_202_ACCEPTED
    body = resp.json()
    assert body['task_id'] == 'task-uuid-1'
    assert body['centrifugo_channel'] == f'wizard-preview:{sess.id}'
    assert 'centrifugo_token' in body
    # Task enqueued with correct kwargs
    mock_apply.assert_called_once()
    kwargs = mock_apply.call_args.kwargs['kwargs']
    assert kwargs['mode'] == 'create'  # default for wizard
    assert kwargs['session_id'] == str(sess.id)
    assert kwargs['centrifugo_channel'] == f'wizard-preview:{sess.id}'


@pytest.mark.django_db
def test_preview_rejects_when_draft_missing():
    from django.contrib.auth import get_user_model
    from execution.models import SkillCreatorSession
    from tenants.models import Tenant

    User = get_user_model()
    user = User.objects.create(username='wiz2', password='x')
    tenant = Tenant.objects.create(name='wiz2')
    sess = SkillCreatorSession.objects.create(
        user=user, tenant=tenant,
        draft_skill_md_body='',  # empty
    )
    client = APIClient()
    client.force_authenticate(user=user)

    resp = client.post(
        f'/api/v1/skill-creator/sessions/{sess.id}/preview/',
        data={},
    )
    assert resp.status_code == status.HTTP_409_CONFLICT


@pytest.mark.django_db
def test_preview_with_reuse_feedback_passes_flag():
    from django.contrib.auth import get_user_model
    from execution.models import SkillCreatorSession
    from tenants.models import Tenant
    User = get_user_model()
    user = User.objects.create(username='wiz3', password='x')
    tenant = Tenant.objects.create(name='wiz3')
    sess = SkillCreatorSession.objects.create(
        user=user, tenant=tenant,
        draft_skill_md_body='# x', draft_metadata={'name': 'n'},
    )
    client = APIClient()
    client.force_authenticate(user=user)

    with patch(
        'api.views_skill_wizard.unified_skill_pipeline.apply_async',
    ) as mock_apply:
        mock_apply.return_value.id = 'task-2'
        client.post(
            f'/api/v1/skill-creator/sessions/{sess.id}/preview/',
            data={'reuse_feedback': True},
            format='json',
        )

    kwargs = mock_apply.call_args.kwargs['kwargs']
    assert kwargs['reuse_feedback'] is True
