"""API tests for Skill Assembly 套 4 (Roadmap §3.2, T8)."""
import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from execution.models import SkillRelease


@pytest.fixture
def project_factory(db):
    from api.models import Project

    def _make(name='probe'):
        return Project.objects.create(name=name)

    return _make


@pytest.mark.django_db
def test_recommend_returns_presets(project_factory):
    SkillRelease.objects.create(
        name='probe-skill', version='v1',
        oss_key='skills/probe-skill/v1.tar.gz',
        hivecore_type='knowledge', hivecore_tier='workshop',
        is_current=True, is_public=True, tier='production',
        for_templates=['code-backend'],
    )
    u = get_user_model().objects.create_user('a1', 'a1@x.com', 'p')
    project = project_factory()
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.post(
        f'/api/v1/projects/{project.pk}/recommend-skills/',
        {'requirement': 'build a Django app', 'target_role': 'code-backend'},
        format='json',
    )
    assert resp.status_code == 200
    body = resp.json()
    assert 'presets' in body
    assert len(body['presets']) >= 1
    assert 'probe-skill' in body['presets'][0]['skill_ids']


@pytest.mark.django_db
def test_preview_returns_warnings_for_unknown(project_factory):
    u = get_user_model().objects.create_user('a2', 'a2@x.com', 'p')
    project = project_factory()
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.post(
        f'/api/v1/projects/{project.pk}/preview-assembly/',
        {'skill_ids': ['does-not-exist'], 'role': 'code-backend'},
        format='json',
    )
    assert resp.status_code == 200
    body = resp.json()
    codes = [w['code'] for w in body['warnings']]
    assert 'unresolved' in codes


@pytest.mark.django_db
def test_preview_derives_max_body_tier(project_factory):
    SkillRelease.objects.create(
        name='reader-skill', version='v1',
        oss_key='skills/reader-skill/v1.tar.gz',
        hivecore_type='knowledge', hivecore_tier='reader',
        is_current=True, is_public=True, tier='production',
    )
    SkillRelease.objects.create(
        name='workshop-skill', version='v1',
        oss_key='skills/workshop-skill/v1.tar.gz',
        hivecore_type='tools', hivecore_tier='workshop',
        is_current=True, is_public=True, tier='production',
    )
    u = get_user_model().objects.create_user('a4', 'a4@x.com', 'p')
    project = project_factory()
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.post(
        f'/api/v1/projects/{project.pk}/preview-assembly/',
        {
            'skill_ids': ['reader-skill', 'workshop-skill'],
            'role': 'code-backend',
        },
        format='json',
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body['derived_body_tier'] == 'workshop'
    assert body['mcp_servers_count'] == 1
    assert body['skill_files_count'] == 1


@pytest.mark.django_db
def test_confirm_writes_adoption_records(project_factory):
    SkillRelease.objects.create(
        name='confirm-probe', version='v1',
        oss_key='skills/confirm-probe/v1.tar.gz',
        hivecore_type='knowledge', hivecore_tier='workshop',
        is_current=True, is_public=True, tier='production',
    )
    u = get_user_model().objects.create_user('a3', 'a3@x.com', 'p')
    project = project_factory()
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.post(
        f'/api/v1/projects/{project.pk}/confirm-skills/',
        {'agent_runtime_id': 'Agent-1', 'skill_ids': ['confirm-probe']},
        format='json',
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body['count'] == 1
    assert body['unresolved'] == []
    from execution.models import SkillAdoptionRecord
    assert SkillAdoptionRecord.objects.filter(project=project).count() == 1


@pytest.mark.django_db
def test_confirm_unresolved_lists_missing(project_factory):
    u = get_user_model().objects.create_user('a5', 'a5@x.com', 'p')
    project = project_factory()
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.post(
        f'/api/v1/projects/{project.pk}/confirm-skills/',
        {'agent_runtime_id': 'Agent-1', 'skill_ids': ['ghost-skill']},
        format='json',
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body['count'] == 0
    assert 'ghost-skill' in body['unresolved']


@pytest.mark.django_db
def test_confirm_404_when_project_missing():
    u = get_user_model().objects.create_user('a6', 'a6@x.com', 'p')
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.post(
        '/api/v1/projects/99999/confirm-skills/',
        {'agent_runtime_id': 'Agent-1', 'skill_ids': []},
        format='json',
    )
    assert resp.status_code == 404
