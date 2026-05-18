"""Tests for the LLM-emulated skill execution path (TODO(eci-launch) Phase 1)."""
from unittest.mock import MagicMock, patch

import pytest


@pytest.mark.django_db
def test_run_skill_test_sync_uses_llm_output():
    """run_skill_test_sync now invokes the LLM emulate path and writes the
    LLM's response into SkillTestRun.output."""
    from execution.models import SkillRelease, SkillTestScenario, SkillTestRun
    from orchestration.composer.skill_test_runner import run_skill_test_sync

    rel = SkillRelease.objects.create(
        name='llm-emulate-probe', version='v1',
        oss_key='skills/llm-emulate-probe/v1.tar.gz',
        hivecore_type='knowledge', hivecore_tier='workshop',
        is_current=True, is_public=True, tier='production',
        description='# Probe Skill\nHelp the user count to three.',
    )
    scenario = SkillTestScenario.objects.create(
        skill_release=rel, scenario_name='count-three',
        prompt='count to three',
        expected_keywords=['1', '2', '3'],
    )

    fake_text_block = MagicMock()
    fake_text_block.text = 'one, two, three'
    fake_resp = MagicMock()
    fake_resp.content = [fake_text_block]
    fake_client = MagicMock()
    fake_client.messages.create.return_value = fake_resp

    with patch(
        'orchestration._coupling_estimator._llm_client_and_model',
        return_value=(fake_client, 'qwen3.5-plus'),
    ):
        run = run_skill_test_sync(scenario, attempt=0)

    assert run.status == SkillTestRun.Status.COMPLETED
    assert run.output == 'one, two, three'
    fake_client.messages.create.assert_called_once()


@pytest.mark.django_db
def test_run_skill_test_sync_handles_llm_failure_gracefully():
    """LLM offline → run still persists with structured runner-error output."""
    from execution.models import SkillRelease, SkillTestScenario, SkillTestRun
    from orchestration.composer.skill_test_runner import run_skill_test_sync

    rel = SkillRelease.objects.create(
        name='llm-fail-probe', version='v1',
        oss_key='skills/llm-fail-probe/v1.tar.gz',
        hivecore_type='knowledge', hivecore_tier='workshop',
        is_current=True, is_public=True, tier='production',
    )
    scenario = SkillTestScenario.objects.create(
        skill_release=rel, scenario_name='basic', prompt='hello',
    )

    fake_client = MagicMock()
    fake_client.messages.create.side_effect = RuntimeError('LLM offline')

    with patch(
        'orchestration._coupling_estimator._llm_client_and_model',
        return_value=(fake_client, 'qwen3.5-plus'),
    ):
        run = run_skill_test_sync(scenario, attempt=0)

    # Status still COMPLETED — runner persists the LLM-error message
    # in run.output so the judge can see what happened.
    assert run.status == SkillTestRun.Status.COMPLETED
    assert '[runner-error]' in run.output
