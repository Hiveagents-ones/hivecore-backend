"""Tests for skill_scenario_test (Roadmap 阶段 2 G2 Task 12)."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from execution.models import SkillRelease, SkillTestRun, SkillTestScenario


@pytest.mark.django_db
def test_auto_generate_scenarios_creates_db_rows():
    from orchestration.composer.skill_scenario_test import (
        auto_generate_scenarios_for_skill,
    )

    rel = SkillRelease.objects.create(
        name='auto-gen-skill',
        version='v1',
        oss_key='skills/auto-gen-skill/v1.tar.gz',
        hivecore_type='knowledge',
        hivecore_tier='workshop',
        is_current=True,
        is_public=True,
        tier='production',
        description_short='Test skill for auto-gen',
    )
    fake_block = MagicMock()
    fake_block.type = 'tool_use'
    fake_block.input = {
        'scenarios': [
            {'name': 's1', 'prompt': 'p1', 'expected_keywords': ['a']},
            {'name': 's2', 'prompt': 'p2', 'expected_keywords': []},
        ],
    }
    fake_resp = MagicMock()
    fake_resp.content = [fake_block]
    fake_client = MagicMock()
    fake_client.messages.create.return_value = fake_resp

    scenarios = auto_generate_scenarios_for_skill(
        rel, llm_client=fake_client, llm_model='m', count=2,
    )
    assert len(scenarios) == 2
    assert SkillTestScenario.objects.filter(skill_release=rel).count() == 2


def test_aggregate_test_report_empty_runs():
    from orchestration.composer.skill_scenario_test import aggregate_test_report

    report = aggregate_test_report([])
    assert report['pass_rate'] == 0.0
    assert report['per_scenario'] == []


@pytest.mark.django_db
def test_aggregate_test_report_with_scores():
    from orchestration.composer.skill_scenario_test import aggregate_test_report

    rel = SkillRelease.objects.create(
        name='agg-skill',
        version='v1',
        oss_key='skills/agg-skill/v1.tar.gz',
        hivecore_type='knowledge',
        hivecore_tier='workshop',
    )
    scen = SkillTestScenario.objects.create(
        skill_release=rel, scenario_name='s1', prompt='p',
    )
    runs = [
        SkillTestRun.objects.create(
            scenario=scen,
            attempt_index=i,
            status='completed',
            llm_score=0.5 + i * 0.1,
            llm_reason=f'r{i}',
        )
        for i in range(3)
    ]
    report = aggregate_test_report(runs)
    assert 0.5 <= report['p50_score'] <= 0.7
    assert report['total_runs'] == 3
