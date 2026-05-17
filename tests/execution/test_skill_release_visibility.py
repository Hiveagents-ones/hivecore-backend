import pytest
from execution.models import SkillRelease


@pytest.mark.django_db
def test_skillrelease_has_visibility_and_quality_fields():
    rel = SkillRelease.objects.create(
        name='probe-skill',
        version='v1',
        oss_key='skills/probe/v1.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
    )
    assert rel.is_public is False  # default False per spec D2/D3
    assert rel.quality_score is None
    assert rel.evaluated_at is None
    assert rel.evaluation_failure == ''


@pytest.mark.django_db
def test_platform_skills_marked_public_after_migration():
    """Verify the data migration ran on existing platform skills."""
    platform_skills = SkillRelease.objects.filter(
        author_user__isnull=True,
        created_by_tenant__isnull=True,
    )
    if not platform_skills.exists():
        pytest.skip('No platform skills present in this DB.')
    for skill in platform_skills:
        assert skill.is_public, f"{skill.name} platform skill should have is_public=True"
