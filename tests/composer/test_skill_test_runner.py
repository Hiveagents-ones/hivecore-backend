"""Tests for SkillTestRunner stub (Roadmap 阶段 2 G1 Task 10)."""
from __future__ import annotations

import pytest

from execution.models import SkillRelease, SkillTestRun, SkillTestScenario


@pytest.mark.django_db
def test_run_skill_test_sync_creates_completed_run():
    rel = SkillRelease.objects.create(
        name='test-skill',
        version='v1',
        oss_key='skills/test-skill/v1.tar.gz',
        hivecore_type='knowledge',
        hivecore_tier='workshop',
        is_current=True,
        is_public=True,
        tier='production',
    )
    scenario = SkillTestScenario.objects.create(
        skill_release=rel,
        scenario_name='basic',
        prompt='Test the skill basics',
        expected_keywords=['basic'],
    )
    from orchestration.composer.skill_test_runner import run_skill_test_sync

    run = run_skill_test_sync(scenario, attempt=0)
    assert run.status == SkillTestRun.Status.COMPLETED
    assert 'test-skill' in run.output
    assert run.completed_at is not None
