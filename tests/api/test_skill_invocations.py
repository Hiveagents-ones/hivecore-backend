"""Tests for POST /api/v1/skill-invocations/ — sidecar Stop hook callback."""
import pytest
from rest_framework.test import APIClient


@pytest.fixture
def project(db):
    from api.models import Project
    return Project.objects.create(name='inv-test-project')


@pytest.fixture
def skill_release(db):
    from execution.models import SkillRelease
    return SkillRelease.objects.create(
        name='django-orm-basics', version='v1',
        oss_key='skills/django-orm-basics/v1.tar.gz',
        hivecore_type='knowledge', hivecore_tier='workshop',
        is_current=True, is_public=True, tier='production',
    )


@pytest.fixture
def issued_token(project):
    from api._skill_invocation_auth import mint_token
    return mint_token(
        project_id=project.id,
        round_seq=1,
        agent_id='agent-1',
        ttl_seconds=600,
    )


@pytest.mark.django_db
def test_post_creates_adoption_record_with_invocation_count(
    project, skill_release, issued_token,
):
    from execution.models import SkillAdoptionRecord
    client = APIClient()
    resp = client.post(
        '/api/v1/skill-invocations/',
        data={
            'agent_id': 'agent-1',
            'round_seq': 1,
            'project_id': project.id,
            'skill_invocations': {'django-orm-basics': 3},
        },
        format='json',
        HTTP_AUTHORIZATION=f'Bearer {issued_token}',
    )
    assert resp.status_code == 200, resp.content
    assert resp.json() == {'updated': 1}

    rec = SkillAdoptionRecord.objects.get(
        project=project, round_seq=1,
        agent_runtime_id='agent-1',
        skill_release=skill_release,
    )
    assert rec.invocation_count == 3


@pytest.mark.django_db
def test_post_accumulates_on_second_call(
    project, skill_release, issued_token,
):
    """Second POST adds, not replaces (F() + N semantics)."""
    from execution.models import SkillAdoptionRecord
    SkillAdoptionRecord.objects.create(
        project=project, round_seq=1,
        agent_runtime_id='agent-1',
        skill_release=skill_release,
        invocation_count=2,
    )
    client = APIClient()
    resp = client.post(
        '/api/v1/skill-invocations/',
        data={
            'agent_id': 'agent-1',
            'round_seq': 1,
            'project_id': project.id,
            'skill_invocations': {'django-orm-basics': 5},
        },
        format='json',
        HTTP_AUTHORIZATION=f'Bearer {issued_token}',
    )
    assert resp.status_code == 200, resp.content
    rec = SkillAdoptionRecord.objects.get(
        project=project, round_seq=1,
        agent_runtime_id='agent-1', skill_release=skill_release,
    )
    assert rec.invocation_count == 7  # 2 + 5


@pytest.mark.django_db
def test_post_rejects_missing_token(project):
    client = APIClient()
    resp = client.post(
        '/api/v1/skill-invocations/',
        data={
            'agent_id': 'a', 'round_seq': 1,
            'project_id': project.id, 'skill_invocations': {},
        },
        format='json',
    )
    assert resp.status_code == 401


@pytest.mark.django_db
def test_post_rejects_scope_mismatch(project, skill_release, issued_token):
    """Token bound to (project, 1, agent-1) but body says agent-2 → reject."""
    client = APIClient()
    resp = client.post(
        '/api/v1/skill-invocations/',
        data={
            'agent_id': 'agent-2',  # mismatch
            'round_seq': 1,
            'project_id': project.id,
            'skill_invocations': {'django-orm-basics': 1},
        },
        format='json',
        HTTP_AUTHORIZATION=f'Bearer {issued_token}',
    )
    assert resp.status_code == 403


@pytest.mark.django_db
def test_post_ignores_unknown_skill_names(project, issued_token):
    """Skill names with no current SkillRelease → silently skip, don't 500."""
    client = APIClient()
    resp = client.post(
        '/api/v1/skill-invocations/',
        data={
            'agent_id': 'agent-1',
            'round_seq': 1,
            'project_id': project.id,
            'skill_invocations': {'no-such-skill': 99},
        },
        format='json',
        HTTP_AUTHORIZATION=f'Bearer {issued_token}',
    )
    assert resp.status_code == 200, resp.content
    assert resp.json() == {'updated': 0}


@pytest.mark.django_db
def test_post_skips_zero_and_negative_counts(
    project, skill_release, issued_token,
):
    """count <= 0 → skipped, no row created."""
    from execution.models import SkillAdoptionRecord
    client = APIClient()
    resp = client.post(
        '/api/v1/skill-invocations/',
        data={
            'agent_id': 'agent-1',
            'round_seq': 1,
            'project_id': project.id,
            'skill_invocations': {'django-orm-basics': 0},
        },
        format='json',
        HTTP_AUTHORIZATION=f'Bearer {issued_token}',
    )
    assert resp.status_code == 200, resp.content
    assert resp.json() == {'updated': 0}
    assert not SkillAdoptionRecord.objects.filter(
        skill_release=skill_release,
    ).exists()
