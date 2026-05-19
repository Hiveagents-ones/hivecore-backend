"""GET /skill-creator/sessions/{id}/preview/ — status polling endpoint."""
import pytest
from rest_framework.test import APIClient
from rest_framework import status


@pytest.mark.django_db
def test_preview_status_returns_db_state():
    from django.contrib.auth import get_user_model
    from execution.models import SkillCreatorSession
    from tenants.models import Tenant

    User = get_user_model()
    user = User.objects.create(username='status-u', password='x')
    tenant = Tenant.objects.create(name='t')
    sess = SkillCreatorSession.objects.create(
        user=user, tenant=tenant,
        preview_html_url='https://signed/x',
        benchmark={'pass_rate': 0.8},
        eval_log=[
            {'stage': 'drafting_evals', 'ts': '2026-05-19T10:00:00Z'},
            {'stage': 'done', 'ts': '2026-05-19T10:05:00Z'},
        ],
    )
    client = APIClient()
    client.force_authenticate(user=user)

    resp = client.get(f'/api/v1/skill-creator/sessions/{sess.id}/preview/')
    assert resp.status_code == status.HTTP_200_OK
    body = resp.json()
    assert body['preview_html_url'] == 'https://signed/x'
    assert body['benchmark']['pass_rate'] == 0.8
    assert len(body['eval_log']) == 2
    assert body['status'] == 'done'  # derived from latest eval_log stage


@pytest.mark.django_db
def test_preview_status_when_no_eval_log_yet():
    from django.contrib.auth import get_user_model
    from execution.models import SkillCreatorSession
    from tenants.models import Tenant
    User = get_user_model()
    user = User.objects.create(username='status-u2', password='x')
    tenant = Tenant.objects.create(name='t2')
    sess = SkillCreatorSession.objects.create(
        user=user, tenant=tenant, eval_log=[],
    )
    client = APIClient()
    client.force_authenticate(user=user)
    resp = client.get(f'/api/v1/skill-creator/sessions/{sess.id}/preview/')
    body = resp.json()
    assert body['status'] == 'pending'
    assert body['preview_html_url'] == ''
