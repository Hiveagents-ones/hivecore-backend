"""Tests for SkillTestScenario / SkillTestRun / SkillAdoptionRecord / SkillDailyMetric.

Roadmap 阶段 2 G2 + G3 (T9, T18).
"""
from datetime import date

import pytest
from django.contrib.auth import get_user_model
from django.db import IntegrityError

from execution.models import (
    SkillAdoptionRecord,
    SkillDailyMetric,
    SkillRelease,
    SkillTestRun,
    SkillTestScenario,
)


def _make_skill(name='test-skill', version='v1'):
    return SkillRelease.objects.create(
        name=name,
        version=version,
        oss_key=f'skills/{name}/{version}.tar.gz',
        hivecore_type='knowledge',
        hivecore_tier='workshop',
        is_current=True,
        is_public=True,
        tier='production',
    )


def _make_project(name='probe'):
    from api.models import Project
    return Project.objects.create(name=name)


# ---------------------------------------------------------------------------
# SkillTestScenario
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_scenario_defaults():
    sk = _make_skill()
    sc = SkillTestScenario.objects.create(
        skill_release=sk,
        scenario_name='basic-flow',
        prompt='Use the skill to do X.',
    )
    assert sc.expected_keywords == []
    assert sc.created_at is not None


@pytest.mark.django_db
def test_scenario_unique_per_release():
    sk = _make_skill()
    SkillTestScenario.objects.create(
        skill_release=sk, scenario_name='dup', prompt='p',
    )
    with pytest.raises(IntegrityError):
        SkillTestScenario.objects.create(
            skill_release=sk, scenario_name='dup', prompt='p2',
        )


# ---------------------------------------------------------------------------
# SkillTestRun
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_run_defaults_queued():
    sk = _make_skill()
    sc = SkillTestScenario.objects.create(
        skill_release=sk, scenario_name='s1', prompt='p',
    )
    run = SkillTestRun.objects.create(scenario=sc, attempt_index=0)
    assert run.status == SkillTestRun.Status.QUEUED
    assert run.output == ''
    assert run.llm_score is None


@pytest.mark.django_db
def test_run_unique_per_attempt():
    sk = _make_skill()
    sc = SkillTestScenario.objects.create(
        skill_release=sk, scenario_name='s1', prompt='p',
    )
    SkillTestRun.objects.create(scenario=sc, attempt_index=0)
    with pytest.raises(IntegrityError):
        SkillTestRun.objects.create(scenario=sc, attempt_index=0)


# ---------------------------------------------------------------------------
# SkillAdoptionRecord
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_adoption_record_default_was_helpful_null():
    sk = _make_skill()
    proj = _make_project()
    rec = SkillAdoptionRecord.objects.create(
        skill_release=sk,
        project=proj,
        round_seq=1,
        agent_runtime_id='Agent-1',
    )
    assert rec.was_helpful is None
    assert rec.invocation_count == 0
    assert rec.recorded_at is not None


@pytest.mark.django_db
def test_adoption_record_multiple_per_round():
    """No uniqueness on (project, round_seq, agent) — multiple skills per agent."""
    sk1 = _make_skill('skill-a')
    sk2 = _make_skill('skill-b')
    proj = _make_project()
    SkillAdoptionRecord.objects.create(
        skill_release=sk1, project=proj, round_seq=1, agent_runtime_id='A',
    )
    SkillAdoptionRecord.objects.create(
        skill_release=sk2, project=proj, round_seq=1, agent_runtime_id='A',
    )
    assert SkillAdoptionRecord.objects.filter(project=proj).count() == 2


# ---------------------------------------------------------------------------
# SkillDailyMetric
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_daily_metric_defaults():
    sk = _make_skill()
    m = SkillDailyMetric.objects.create(skill_release=sk, date=date(2026, 5, 17))
    assert m.invocation_count == 0
    assert m.helpful_count == 0
    assert m.llm_quality_score is None
    assert m.common_failure_modes == []


@pytest.mark.django_db
def test_daily_metric_unique_per_day():
    sk = _make_skill()
    d = date(2026, 5, 17)
    SkillDailyMetric.objects.create(skill_release=sk, date=d)
    with pytest.raises(IntegrityError):
        SkillDailyMetric.objects.create(skill_release=sk, date=d)
