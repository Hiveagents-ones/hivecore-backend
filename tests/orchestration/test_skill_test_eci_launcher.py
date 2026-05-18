"""Tests for skill-test ECI launcher (Phase 2 of TODO(eci-launch))."""
from unittest.mock import MagicMock, patch

import pytest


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
        prompt='count to three',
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


@pytest.mark.django_db
def test_launcher_calls_eci_with_inline_command_and_env(run, scenario):
    """build_and_launch_skill_test_eci must call the aliyun SDK with:
       - inline command override (bash -c '<script>')
       - all 6 env vars + ANTHROPIC_API_KEY"""
    from orchestration.skill_test_eci_launcher import (
        build_and_launch_skill_test_eci,
    )

    fake_response = MagicMock()
    fake_response.body.container_group_id = 'eci-cg-fake-12345'

    fake_eci_client = MagicMock()
    fake_eci_client.create_container_group.return_value = fake_response

    with patch(
        'orchestration.skill_test_eci_launcher._get_eci_client',
        return_value=fake_eci_client,
    ):
        cg_id = build_and_launch_skill_test_eci(
            run=run,
            signed_skill_url='https://test-hives.oss/probe?Signature=xxx',
            backend_token='fake-token',
            backend_url='https://testapi.yisuitec.com',
        )

    assert cg_id == 'eci-cg-fake-12345'
    fake_eci_client.create_container_group.assert_called_once()
    request = fake_eci_client.create_container_group.call_args.args[0]

    # Verify env vars
    container = request.container[0]
    env_map = {ev.key: ev.value for ev in container.environment_var}
    assert env_map['SKILL_OSS_URL'] == 'https://test-hives.oss/probe?Signature=xxx'
    assert env_map['SKILL_NAME'] == 'probe-skill'
    assert env_map['SCENARIO_PROMPT'] == 'count to three'
    assert env_map['BACKEND_URL'] == 'https://testapi.yisuitec.com'
    assert env_map['RUN_ID'] == str(run.id)
    assert env_map['BACKEND_TOKEN'] == 'fake-token'

    # Verify inline command (NOT relying on image-baked /opt/agent/scripts)
    assert container.command, 'must use command override for inline script'
    assert container.command[0] == 'bash'
    assert container.command[1] == '-c'
    inline_script = container.command[2]
    assert 'curl' in inline_script
    assert 'claude --print' in inline_script or 'claude' in inline_script
    assert '/result/' in inline_script  # POSTs back


@pytest.mark.django_db
def test_launcher_propagates_anthropic_api_key(run):
    """ANTHROPIC_API_KEY env must be set on the container if it exists in
    orchestrator env (claude CLI requires it)."""
    import os
    from orchestration.skill_test_eci_launcher import (
        build_and_launch_skill_test_eci,
    )

    fake_response = MagicMock()
    fake_response.body.container_group_id = 'eci-cg-xyz'
    fake_eci_client = MagicMock()
    fake_eci_client.create_container_group.return_value = fake_response

    with patch.dict(os.environ, {'ANTHROPIC_API_KEY': 'sk-test-key-123'}), \
         patch(
             'orchestration.skill_test_eci_launcher._get_eci_client',
             return_value=fake_eci_client,
         ):
        build_and_launch_skill_test_eci(
            run=run,
            signed_skill_url='https://x.example/skill.tar.gz',
            backend_token='t',
            backend_url='https://b.example',
        )

    request = fake_eci_client.create_container_group.call_args.args[0]
    env_map = {ev.key: ev.value for ev in request.container[0].environment_var}
    assert env_map.get('ANTHROPIC_API_KEY') == 'sk-test-key-123'


@pytest.mark.django_db
def test_launcher_returns_none_on_eci_failure(run):
    """When create_container_group raises, launcher logs and returns None
    so caller can mark run FAILED gracefully."""
    from orchestration.skill_test_eci_launcher import (
        build_and_launch_skill_test_eci,
    )

    fake_eci_client = MagicMock()
    fake_eci_client.create_container_group.side_effect = RuntimeError(
        'ECI API quota exceeded',
    )

    with patch(
        'orchestration.skill_test_eci_launcher._get_eci_client',
        return_value=fake_eci_client,
    ):
        cg_id = build_and_launch_skill_test_eci(
            run=run,
            signed_skill_url='https://x',
            backend_token='t',
            backend_url='https://b',
        )

    assert cg_id is None
