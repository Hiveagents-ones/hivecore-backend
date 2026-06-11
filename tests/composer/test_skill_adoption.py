"""Tests for write_adoption_records helper (T19)."""
import pytest

from execution.models import SkillAdoptionRecord, SkillRelease


@pytest.mark.django_db
def test_write_adoption_records_creates_rows():
    from api.models import Project

    from orchestration.composer.skill_adoption import write_adoption_records

    project = Project.objects.create(name='probe-adoption')
    rel = SkillRelease.objects.create(
        name='adoption-skill', version='v1',
        oss_key='skills/adoption-skill/v1.tar.gz',
        hivecore_type='knowledge', hivecore_tier='workshop',
        is_current=True, is_public=True, tier='production',
    )
    count = write_adoption_records(
        project_id=project.id,
        round_seq=1,
        agent_skill_assignments={'Agent-1': ['adoption-skill']},
    )
    assert count == 1
    assert SkillAdoptionRecord.objects.filter(
        project=project, round_seq=1,
    ).count() == 1


@pytest.mark.django_db
def test_write_adoption_records_skips_unknown_skills():
    from api.models import Project

    from orchestration.composer.skill_adoption import write_adoption_records

    project = Project.objects.create(name='probe-unknown')
    count = write_adoption_records(
        project_id=project.id,
        round_seq=1,
        agent_skill_assignments={'Agent-1': ['does-not-exist']},
    )
    assert count == 0


@pytest.mark.django_db
def test_write_adoption_records_empty_mapping_returns_zero():
    from api.models import Project

    from orchestration.composer.skill_adoption import write_adoption_records

    project = Project.objects.create(name='probe-empty')
    assert write_adoption_records(
        project_id=project.id, round_seq=0, agent_skill_assignments={},
    ) == 0
    assert write_adoption_records(
        project_id=project.id, round_seq=0,
        agent_skill_assignments={'Agent-1': []},
    ) == 0
