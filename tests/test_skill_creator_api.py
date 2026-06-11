"""Tests for POST /api/v1/skills/ (P-G.5 Task 1).

ECI orchestrator container registers a freshly-created SkillRelease over
HTTP after uploading the tarball to OSS. Platform skills only
(``author_user=None``, ``created_by_tenant=None``). Duplicate names yield
409 with a structured reason so the LLM can rename and retry.
"""
import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from execution.models import SkillRelease
from tenants.models import Tenant, TenantUser

User = get_user_model()


@pytest.fixture
def tenant_user(db):
    t = Tenant.objects.create(name='t', slug='t')
    u = User.objects.create_user(username='u', email='u@x.com', password='pw')
    TenantUser.objects.create(tenant=t, user=u, role='owner')
    return t, u


@pytest.mark.django_db
def test_create_skill_registers_release_as_platform(tenant_user):
    """P-G.5 Task 1: ECI container POSTs to register a created SkillRelease."""
    _, u = tenant_user
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.post(
        '/api/v1/skills/',
        {
            'name': 'fastapi-streaming-patterns',
            'version': '2026-05-15-001',
            'oss_key': 'skills/fastapi-streaming-patterns/2026-05-15-001.tar.gz',
            'sha256': 'a' * 64,
            'hivecore_type': 'knowledge',
            'hivecore_tier': 'workshop',
            'description_short': 'FastAPI streaming patterns (SSE/WebSocket).',
            'for_templates': ['code-backend'],
        },
        format='json',
    )
    assert resp.status_code == 201, resp.content
    body = resp.json()
    assert body['name'] == 'fastapi-streaming-patterns'
    # Author is platform (None) per P-G.5 B decision.
    rel = SkillRelease.objects.get(pk=body['id'])
    assert rel.author_user_id is None
    assert rel.created_by_tenant_id is None
    assert rel.is_current is True  # auto-current within tier
    assert rel.tier == 'production'  # platform creates land on production tier


@pytest.mark.django_db
def test_create_skill_duplicate_name_returns_409_with_reason(tenant_user):
    """P-G.5 P1: duplicate name → 409 with structured reason for LLM rename."""
    _, u = tenant_user
    SkillRelease.objects.create(
        name='taken-skill', version='2026-01-01-001',
        oss_key='skills/taken-skill/v1.tar.gz',
        hivecore_type='knowledge', is_current=True, tier='production',
    )
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.post(
        '/api/v1/skills/',
        {
            'name': 'taken-skill',
            'version': '2026-05-15-001',
            'oss_key': 'skills/taken-skill/2026-05-15-001.tar.gz',
            'sha256': 'b' * 64,
            'hivecore_type': 'knowledge',
            'hivecore_tier': 'workshop',
            'description_short': 'Duplicate.',
        },
        format='json',
    )
    assert resp.status_code == 409
    body = resp.json()
    assert 'name' in body
    assert 'taken-skill' in str(body)
    # Reason text must be specific enough for LLM to act on it.
    assert 'already' in str(body).lower() or 'exists' in str(body).lower()


@pytest.mark.django_db
def test_create_skill_requires_auth():
    """Anonymous POST rejected."""
    resp = APIClient().post('/api/v1/skills/', {}, format='json')
    assert resp.status_code in (401, 403)


@pytest.mark.django_db
def test_create_skill_rejects_invalid_sha256(tenant_user):
    """sha256 must be 64 hex chars (review item #3)."""
    _, u = tenant_user
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.post(
        '/api/v1/skills/',
        {
            'name': 'short-sha-test',
            'version': '2026-05-15-001',
            'oss_key': 'skills/short-sha-test/v1.tar.gz',
            'sha256': 'tooshort',  # invalid
            'hivecore_type': 'knowledge',
            'hivecore_tier': 'workshop',
            'description_short': 'x',
        },
        format='json',
    )
    assert resp.status_code == 400
    assert 'sha256' in resp.json()


@pytest.mark.django_db
def test_create_skill_409_uses_code_not_message_text(tenant_user):
    """Review item #1: 409 detection must survive serializer message edits.

    The view's 409-vs-400 branch should key off an exception code or
    class, not the literal English message text.
    """
    _, u = tenant_user
    SkillRelease.objects.create(
        name='taken', version='v1', oss_key='x',
        hivecore_type='knowledge', is_current=True, tier='production',
    )
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.post(
        '/api/v1/skills/',
        {
            'name': 'taken',
            'version': '2026-05-15-001',
            'oss_key': 'y',
            'sha256': 'a' * 64,
            'hivecore_type': 'knowledge',
            'hivecore_tier': 'workshop',
            'description_short': 'x',
        },
        format='json',
    )
    assert resp.status_code == 409
