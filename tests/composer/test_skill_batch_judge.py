"""Tests for run_batch_judge_sync (Roadmap §3.3 G3 daily-judge)."""
from unittest.mock import MagicMock, patch

import pytest


@pytest.mark.django_db
def test_run_batch_judge_returns_score_and_failure_modes():
    from execution.models import SkillRelease
    from orchestration.composer.skill_judge import run_batch_judge_sync

    rel = SkillRelease.objects.create(
        name='batch-judge-probe', version='v1',
        oss_key='skills/batch-judge-probe/v1.tar.gz',
        hivecore_type='knowledge', hivecore_tier='workshop',
        is_current=True, is_public=True, tier='production',
        description_short='probe skill',
    )

    fake_block = MagicMock()
    fake_block.type = 'tool_use'
    fake_block.input = {
        'overall_score': 0.78,
        'failure_modes': ['cuts off mid-response'],
    }
    fake_resp = MagicMock()
    fake_resp.content = [fake_block]
    fake_client = MagicMock()
    fake_client.messages.create.return_value = fake_resp

    with patch(
        'orchestration._coupling_estimator._llm_client_and_model',
        return_value=(fake_client, 'qwen3.5-plus'),
    ):
        verdict = run_batch_judge_sync(
            skill_release=rel,
            sample_outputs=[
                {'scenario_name': 's1', 'attempt_index': 0, 'output': 'good output'},
                {'scenario_name': 's2', 'attempt_index': 0, 'output': 'ok output'},
            ],
        )

    assert verdict['overall_score'] == pytest.approx(0.78)
    assert verdict['failure_modes'] == ['cuts off mid-response']


def test_run_batch_judge_returns_nulls_when_no_samples():
    from orchestration.composer.skill_judge import run_batch_judge_sync
    verdict = run_batch_judge_sync(skill_release=None, sample_outputs=[])
    assert verdict == {'overall_score': None, 'failure_modes': []}


@pytest.mark.django_db
def test_run_batch_judge_swallows_llm_errors():
    from execution.models import SkillRelease
    from orchestration.composer.skill_judge import run_batch_judge_sync

    rel = SkillRelease.objects.create(
        name='judge-err-probe', version='v1',
        oss_key='skills/judge-err-probe/v1.tar.gz',
        hivecore_type='knowledge', hivecore_tier='workshop',
        is_current=True, is_public=True, tier='production',
    )

    fake_client = MagicMock()
    fake_client.messages.create.side_effect = RuntimeError('LLM offline')

    with patch(
        'orchestration._coupling_estimator._llm_client_and_model',
        return_value=(fake_client, 'qwen3.5-plus'),
    ):
        verdict = run_batch_judge_sync(
            skill_release=rel,
            sample_outputs=[{'scenario_name': 's1', 'attempt_index': 0, 'output': 'x'}],
        )

    assert verdict == {'overall_score': None, 'failure_modes': []}
