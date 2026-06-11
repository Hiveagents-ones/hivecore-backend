"""GET /api/v1/personas/ catalog tests (Phase B Task 3)."""
import pytest
from rest_framework.test import APIClient
from rest_framework import status


@pytest.mark.django_db
def test_persona_catalog_lists_active_personas():
    from django.contrib.auth import get_user_model
    User = get_user_model()
    user = User.objects.create(username='catalog-user', password='x')
    client = APIClient()
    client.force_authenticate(user=user)
    resp = client.get('/api/v1/personas/')
    assert resp.status_code == status.HTTP_200_OK
    body = resp.json()
    items = body.get('results') if isinstance(body, dict) and 'results' in body else body
    ids = {p['persona_id'] for p in items}
    assert 'evidence-driven' in ids
    assert 'pragmatic-shipper' in ids
    assert len(ids) >= 8


@pytest.mark.django_db
def test_persona_catalog_detail_returns_body_markdown():
    from django.contrib.auth import get_user_model
    User = get_user_model()
    user = User.objects.create(username='catalog-user2', password='x')
    client = APIClient()
    client.force_authenticate(user=user)
    resp = client.get('/api/v1/personas/evidence-driven/')
    assert resp.status_code == status.HTTP_200_OK
    body = resp.json()
    assert body['persona_id'] == 'evidence-driven'
    assert body['name'] == '证据驱动'
    assert '证据' in body['body_markdown']
    assert 'rigorous' in body['tags']


@pytest.mark.django_db
def test_persona_catalog_hides_inactive():
    from django.contrib.auth import get_user_model
    from execution.models import PersonaProfile
    PersonaProfile.objects.create(
        persona_id='hidden',
        name='Hidden',
        description_short='not visible',
        body_markdown='nope',
        is_active=False,
    )
    User = get_user_model()
    user = User.objects.create(username='catalog-user3', password='x')
    client = APIClient()
    client.force_authenticate(user=user)
    resp = client.get('/api/v1/personas/')
    body = resp.json()
    items = body.get('results') if isinstance(body, dict) and 'results' in body else body
    ids = {p['persona_id'] for p in items}
    assert 'hidden' not in ids


@pytest.mark.django_db
def test_persona_catalog_rejects_post():
    """POST not implemented in this phase — should return 405."""
    from django.contrib.auth import get_user_model
    User = get_user_model()
    user = User.objects.create(username='post-user', password='x')
    client = APIClient()
    client.force_authenticate(user=user)
    resp = client.post(
        '/api/v1/personas/',
        data={
            'persona_id': 'new', 'name': 'X',
            'description_short': '', 'body_markdown': '',
        },
        format='json',
    )
    assert resp.status_code == status.HTTP_405_METHOD_NOT_ALLOWED
