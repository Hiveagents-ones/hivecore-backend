"""API tests for the Skill Wizard (G5 T7)."""
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient


@pytest.mark.django_db
def test_create_session_201():
    u = get_user_model().objects.create_user('w1', 'w1@x.com', 'p')
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.post('/api/v1/skill-creator/sessions/', {}, format='json')
    assert resp.status_code == 201
    body = resp.json()
    assert body['status'] == 'in_progress'
    assert body['history'] == []


@pytest.mark.django_db
def test_submit_turn_advances_state():
    u = get_user_model().objects.create_user('w2', 'w2@x.com', 'p')
    client = APIClient()
    client.force_authenticate(user=u)
    create_resp = client.post('/api/v1/skill-creator/sessions/', {}, format='json')
    sid = create_resp.json()['id']

    fake_block = MagicMock()
    fake_block.type = 'tool_use'
    fake_block.input = {'action': 'ask', 'message': 'tell me more'}
    fake_resp = MagicMock()
    fake_resp.content = [fake_block]
    fake_client = MagicMock()
    fake_client.messages.create.return_value = fake_resp

    with patch(
        'orchestration._coupling_estimator._llm_client_and_model',
        return_value=(fake_client, 'qwen3.5-plus'),
    ):
        turn_resp = client.post(
            f'/api/v1/skill-creator/sessions/{sid}/turn/',
            {'message': 'I want translation'},
            format='json',
        )
    assert turn_resp.status_code == 200
    body = turn_resp.json()
    assert body['assistant_action'] == 'ask'
    assert body['status'] == 'in_progress'


@pytest.mark.django_db
def test_publish_requires_draft_ready():
    u = get_user_model().objects.create_user('w3', 'w3@x.com', 'p')
    client = APIClient()
    client.force_authenticate(user=u)
    create_resp = client.post('/api/v1/skill-creator/sessions/', {}, format='json')
    sid = create_resp.json()['id']
    pub_resp = client.post(
        f'/api/v1/skill-creator/sessions/{sid}/publish/',
        {'version': 'v1', 'is_public': False},
        format='json',
    )
    assert pub_resp.status_code == 409  # not DRAFT_READY
