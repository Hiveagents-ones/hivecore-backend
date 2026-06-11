"""POST /skills/{name}/eval-and-preview/ — ECI fire-and-forget endpoint."""
import pytest
from unittest.mock import patch
from rest_framework.test import APIClient
from rest_framework import status


@pytest.mark.django_db
def test_eval_and_preview_enqueues_task_and_returns_202():
    from execution.models import SkillRelease
    from tenants.models import Tenant
    from django.contrib.auth import get_user_model

    User = get_user_model()
    user = User.objects.create(username='eci-caller', password='x')
    tenant = Tenant.objects.create(name='t')
    rel = SkillRelease.objects.create(
        name='auto-skill', version='v1',
        oss_key='skills/auto-skill/v1.tar.gz',
        hivecore_type='knowledge', hivecore_tier='workshop',
        description='# x',
        created_by_tenant=tenant,
        is_current=True,
    )

    client = APIClient()
    client.force_authenticate(user=user)

    with patch(
        'api.views_skills_preview.unified_skill_pipeline.apply_async',
    ) as mock_apply:
        mock_apply.return_value.id = 'task-eci-1'
        resp = client.post(
            f'/api/v1/skills/{rel.name}/eval-and-preview/',
            data={'reason': 'R4 auto-create', 'round_id': 'r-1'},
            format='json',
        )

    assert resp.status_code == status.HTTP_202_ACCEPTED
    body = resp.json()
    assert body['task_id'] == 'task-eci-1'
    assert body['status'] == 'queued'

    kwargs = mock_apply.call_args.kwargs['kwargs']
    assert kwargs['mode'] == 'evaluate'
    assert kwargs['skill_release_id'] == str(rel.id)
    assert kwargs['centrifugo_channel'] is None  # ECI has no SSE consumer
    assert kwargs['reason'] == 'R4 auto-create'


@pytest.mark.django_db
def test_eval_and_preview_404_when_skill_missing():
    from django.contrib.auth import get_user_model
    User = get_user_model()
    user = User.objects.create(username='eci2', password='x')
    client = APIClient()
    client.force_authenticate(user=user)
    resp = client.post('/api/v1/skills/nope/eval-and-preview/', data={})
    assert resp.status_code == status.HTTP_404_NOT_FOUND
