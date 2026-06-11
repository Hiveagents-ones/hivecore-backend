"""Tests for POST /api/v1/skill-test-runs/<run_id>/result/."""
import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings_test")

import pytest
from rest_framework.test import APIClient


@pytest.fixture
def skill_release(db):
    from execution.models import SkillRelease
    return SkillRelease.objects.create(
        name='probe-skill', version='v1',
        oss_key='skills/probe-skill/v1.tar.gz',
        hivecore_type='knowledge', hivecore_tier='workshop',
        is_current=True, is_public=True, tier='production',
    )


@pytest.fixture
def scenario(skill_release):
    from execution.models import SkillTestScenario
    return SkillTestScenario.objects.create(
        skill_release=skill_release, scenario_name='s1',
        prompt='do thing',
    )


@pytest.fixture
def run(scenario):
    from django.utils import timezone
    from execution.models import SkillTestRun
    return SkillTestRun.objects.create(
        scenario=scenario, attempt_index=0,
        status=SkillTestRun.Status.RUNNING,
        started_at=timezone.now(),
    )


@pytest.fixture
def issued_token(run):
    from api._skill_test_run_auth import mint_token
    return mint_token(run_id=run.id, ttl_seconds=600)


@pytest.mark.django_db
def test_post_with_output_marks_completed(run, issued_token):
    from execution.models import SkillTestRun
    client = APIClient()
    resp = client.post(
        f'/api/v1/skill-test-runs/{run.id}/result/',
        data={'output': 'scenario complete: did the thing'},
        format='json',
        HTTP_AUTHORIZATION=f'Bearer {issued_token}',
    )
    assert resp.status_code == 200, resp.content
    run.refresh_from_db()
    assert run.status == SkillTestRun.Status.COMPLETED
    assert run.output == 'scenario complete: did the thing'
    assert run.completed_at is not None


@pytest.mark.django_db
def test_post_with_error_marks_failed(run, issued_token):
    from execution.models import SkillTestRun
    client = APIClient()
    resp = client.post(
        f'/api/v1/skill-test-runs/{run.id}/result/',
        data={'error': 'claude CLI exited 1'},
        format='json',
        HTTP_AUTHORIZATION=f'Bearer {issued_token}',
    )
    assert resp.status_code == 200, resp.content
    run.refresh_from_db()
    assert run.status == SkillTestRun.Status.FAILED
    assert 'claude CLI exited 1' in run.error


@pytest.mark.django_db
def test_post_truncates_huge_output(run, issued_token):
    from execution.models import SkillTestRun
    client = APIClient()
    resp = client.post(
        f'/api/v1/skill-test-runs/{run.id}/result/',
        data={'output': 'x' * 50000},
        format='json',
        HTTP_AUTHORIZATION=f'Bearer {issued_token}',
    )
    assert resp.status_code == 200
    run.refresh_from_db()
    assert len(run.output) == 10000  # capped


@pytest.mark.django_db
def test_post_rejects_missing_token(run):
    client = APIClient()
    resp = client.post(
        f'/api/v1/skill-test-runs/{run.id}/result/',
        data={'output': 'x'}, format='json',
    )
    assert resp.status_code == 401


@pytest.mark.django_db
def test_post_rejects_scope_mismatch(run, issued_token):
    """Token bound to run.id but URL has different id → 403."""
    client = APIClient()
    # Use a different integer id that won't match — large enough to avoid collision
    other_id = run.id + 9999
    resp = client.post(
        f'/api/v1/skill-test-runs/{other_id}/result/',
        data={'output': 'x'}, format='json',
        HTTP_AUTHORIZATION=f'Bearer {issued_token}',
    )
    assert resp.status_code in (403, 404)


@pytest.mark.django_db
def test_post_returns_409_on_already_finalized(run, issued_token):
    """Second POST for the same run after COMPLETED returns 409 (idempotency)."""
    from execution.models import SkillTestRun
    client = APIClient()
    # First POST → COMPLETED
    client.post(
        f'/api/v1/skill-test-runs/{run.id}/result/',
        data={'output': 'first'}, format='json',
        HTTP_AUTHORIZATION=f'Bearer {issued_token}',
    )
    # Second POST → 409
    resp = client.post(
        f'/api/v1/skill-test-runs/{run.id}/result/',
        data={'output': 'second'}, format='json',
        HTTP_AUTHORIZATION=f'Bearer {issued_token}',
    )
    assert resp.status_code == 409
    run.refresh_from_db()
    assert run.output == 'first'  # unchanged
