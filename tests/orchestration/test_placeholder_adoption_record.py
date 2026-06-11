"""Test SkillAdoptionRecord placeholder semantics and uniqueness.

After T6:
  - write_adoption_records creates rows with invocation_count=0 (not 1)
  - Calling it twice for the same (project, round, agent, skill) does
    not duplicate rows.
"""
import pytest


@pytest.fixture
def project(db):
    from api.models import Project
    return Project.objects.create(name='t6-test-project')


@pytest.fixture
def skill_release(db):
    from execution.models import SkillRelease
    return SkillRelease.objects.create(
        name='probe-skill', version='v1',
        oss_key='skills/probe-skill/v1.tar.gz',
        hivecore_type='knowledge', hivecore_tier='workshop',
        is_current=True, is_public=True, tier='production',
    )


@pytest.mark.django_db
def test_write_adoption_records_creates_placeholders_with_zero(
    project, skill_release,
):
    from execution.models import SkillAdoptionRecord
    from orchestration.composer.skill_adoption import write_adoption_records

    n = write_adoption_records(
        project_id=project.id,
        round_seq=1,
        agent_skill_assignments={'agent-1': ['probe-skill']},
    )
    assert n == 1
    rec = SkillAdoptionRecord.objects.get(
        project=project, round_seq=1,
        agent_runtime_id='agent-1', skill_release=skill_release,
    )
    assert rec.invocation_count == 0  # placeholder, NOT 1


@pytest.mark.django_db
def test_write_adoption_records_idempotent_on_replay(
    project, skill_release,
):
    """Calling twice with same assignments must NOT duplicate rows."""
    from execution.models import SkillAdoptionRecord
    from orchestration.composer.skill_adoption import write_adoption_records

    write_adoption_records(
        project_id=project.id, round_seq=1,
        agent_skill_assignments={'agent-1': ['probe-skill']},
    )
    write_adoption_records(
        project_id=project.id, round_seq=1,
        agent_skill_assignments={'agent-1': ['probe-skill']},
    )
    assert SkillAdoptionRecord.objects.filter(
        project=project, round_seq=1,
        agent_runtime_id='agent-1', skill_release=skill_release,
    ).count() == 1


@pytest.mark.django_db
def test_write_adoption_records_skips_unknown_skill_names(
    project,
):
    """Names with no SkillRelease row are silently skipped (existing behavior)."""
    from execution.models import SkillAdoptionRecord
    from orchestration.composer.skill_adoption import write_adoption_records
    n = write_adoption_records(
        project_id=project.id, round_seq=1,
        agent_skill_assignments={'agent-1': ['no-such-skill']},
    )
    assert n == 0
    assert SkillAdoptionRecord.objects.count() == 0
