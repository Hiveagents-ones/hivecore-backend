import pytest
from execution.models import SkillRelease


@pytest.fixture
def make_skill(db):
    def _make(**kwargs):
        defaults = {
            'name': 'probe',
            'version': 'v1',
            'oss_key': 'skills/probe/v1.tar.gz',
            'hivecore_type': SkillRelease.HivecoreType.KNOWLEDGE,
            'hivecore_tier': SkillRelease.HivecoreTier.WORKSHOP,
            'for_templates': [],
            'is_public': True,
            'is_current': True,
            'tier': SkillRelease.Tier.PRODUCTION,
            'description_short': 'probe description',
        }
        defaults.update(kwargs)
        return SkillRelease.objects.create(**defaults)
    return _make


@pytest.mark.django_db
def test_pre_filter_excludes_private_skills(make_skill):
    """is_public=False skills must not appear in dedup candidates."""
    make_skill(name='public-a', version='v1')
    make_skill(name='private-b', version='v1', is_public=False)

    from orchestration.composer.skill_dedup import candidate_skills_for_dedup
    qs = candidate_skills_for_dedup({
        'hivecore_type': SkillRelease.HivecoreType.KNOWLEDGE,
        'for_templates': [],
    })
    names = set(qs.values_list('name', flat=True))
    assert 'public-a' in names
    assert 'private-b' not in names


@pytest.mark.django_db
def test_pre_filter_excludes_different_hivecore_type(make_skill):
    """Skills with different hivecore_type must not be candidates."""
    make_skill(name='knowledge-a', version='v1',
               hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE)
    make_skill(name='gates-b', version='v1',
               hivecore_type=SkillRelease.HivecoreType.GATES)

    from orchestration.composer.skill_dedup import candidate_skills_for_dedup
    qs = candidate_skills_for_dedup({
        'hivecore_type': SkillRelease.HivecoreType.KNOWLEDGE,
        'for_templates': [],
    })
    names = set(qs.values_list('name', flat=True))
    assert 'knowledge-a' in names
    assert 'gates-b' not in names


@pytest.mark.django_db
def test_pre_filter_universal_template_matches_any(make_skill):
    """Empty for_templates is universal, matches everything."""
    make_skill(name='universal', version='v1', for_templates=[])
    make_skill(name='backend-only', version='v1', for_templates=['code-backend'])

    from orchestration.composer.skill_dedup import candidate_skills_for_dedup
    qs = candidate_skills_for_dedup({
        'hivecore_type': SkillRelease.HivecoreType.KNOWLEDGE,
        'for_templates': ['code-frontend'],
    })
    names = set(qs.values_list('name', flat=True))
    assert 'universal' in names
    assert 'backend-only' not in names
