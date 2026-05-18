"""Tests for the SKILL_TEST_USE_REAL_ECI=1 path in run_skill_test_sync."""
import os
import threading
import time
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def skill_release(db):
    from execution.models import SkillRelease
    return SkillRelease.objects.create(
        name='real-eci-probe', version='v1',
        oss_key='skills/real-eci-probe/v1.tar.gz',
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


@pytest.mark.django_db
def test_real_eci_flag_off_uses_llm_emulate(scenario):
    """When the flag is unset (default), behavior is unchanged from Phase 1."""
    from execution.models import SkillTestRun
    from orchestration.composer.skill_test_runner import run_skill_test_sync

    fake_block = MagicMock()
    fake_block.text = 'one, two, three'
    fake_resp = MagicMock()
    fake_resp.content = [fake_block]
    fake_client = MagicMock()
    fake_client.messages.create.return_value = fake_resp

    env_without_flag = {k: v for k, v in os.environ.items() if k != 'SKILL_TEST_USE_REAL_ECI'}
    with patch.dict(os.environ, env_without_flag, clear=True), \
         patch(
             'orchestration._coupling_estimator._llm_client_and_model',
             return_value=(fake_client, 'qwen3.5-plus'),
         ):
        run = run_skill_test_sync(scenario, attempt=0)

    assert run.status == SkillTestRun.Status.COMPLETED
    assert run.output == 'one, two, three'
    # LLM was called, ECI was NOT
    fake_client.messages.create.assert_called_once()


@pytest.mark.django_db(transaction=True)
def test_real_eci_flag_on_calls_launcher_and_polls(scenario):
    """When flag is set, launcher is called and we poll for completion.
    Simulate completion by directly updating the SkillTestRun mid-poll."""
    from execution.models import SkillTestRun
    from orchestration.composer.skill_test_runner import run_skill_test_sync

    # Background thread to simulate ECI callback after the run row is created
    finalize_event = threading.Event()

    def simulate_eci_callback():
        # Wait until the runner has created the row and entered polling
        deadline = time.time() + 10
        while time.time() < deadline:
            latest = SkillTestRun.objects.filter(
                scenario=scenario, attempt_index=0,
            ).first()
            if latest is not None:
                # Mimic what the result endpoint does
                latest.status = SkillTestRun.Status.COMPLETED
                latest.output = 'simulated eci output'
                latest.save(update_fields=['status', 'output'])
                finalize_event.set()
                return
            time.sleep(0.05)

    with patch.dict(os.environ, {
        'SKILL_TEST_USE_REAL_ECI': '1',
        'SKILL_TEST_REAL_ECI_TIMEOUT_SECONDS': '15',
    }), patch(
        'orchestration.composer.skill_test_runner._REAL_ECI_POLL_SECONDS', 0.2,
    ), patch(
        'orchestration._oss_signing.sign_get_url',
        return_value='https://test-hives.oss/probe?Signature=xxx',
    ), patch(
        'orchestration.skill_test_eci_launcher.build_and_launch_skill_test_eci',
        return_value='eci-cg-fake-12345',
    ):
        t = threading.Thread(target=simulate_eci_callback, daemon=True)
        t.start()
        run = run_skill_test_sync(scenario, attempt=0)
        t.join(timeout=5)

    assert finalize_event.is_set(), 'Simulated callback never fired'
    assert run.status == SkillTestRun.Status.COMPLETED
    assert run.output == 'simulated eci output'


@pytest.mark.django_db
def test_real_eci_launch_failure_marks_run_failed(scenario):
    """If the launcher returns None (ECI API error), the run is FAILED."""
    from execution.models import SkillTestRun
    from orchestration.composer.skill_test_runner import run_skill_test_sync

    with patch.dict(os.environ, {'SKILL_TEST_USE_REAL_ECI': '1'}), patch(
        'orchestration._oss_signing.sign_get_url',
        return_value='https://test-hives.oss/probe?Signature=xxx',
    ), patch(
        'orchestration.skill_test_eci_launcher.build_and_launch_skill_test_eci',
        return_value=None,
    ):
        run = run_skill_test_sync(scenario, attempt=0)

    assert run.status == SkillTestRun.Status.FAILED
    assert 'ECI launch failed' in run.error


@pytest.mark.django_db
def test_real_eci_timeout_marks_run_failed(scenario):
    """When ECI never POSTs back, the run is marked FAILED after timeout."""
    from execution.models import SkillTestRun
    from orchestration.composer.skill_test_runner import run_skill_test_sync

    with patch.dict(os.environ, {
        'SKILL_TEST_USE_REAL_ECI': '1',
        'SKILL_TEST_REAL_ECI_TIMEOUT_SECONDS': '1',  # 1 second timeout
    }), patch(
        'orchestration.composer.skill_test_runner._REAL_ECI_POLL_SECONDS', 0.2,
    ), patch(
        'orchestration._oss_signing.sign_get_url',
        return_value='https://test-hives.oss/probe?Signature=xxx',
    ), patch(
        'orchestration.skill_test_eci_launcher.build_and_launch_skill_test_eci',
        return_value='eci-cg-stuck',
    ):
        run = run_skill_test_sync(scenario, attempt=0)

    assert run.status == SkillTestRun.Status.FAILED
    assert 'timed out' in run.error
