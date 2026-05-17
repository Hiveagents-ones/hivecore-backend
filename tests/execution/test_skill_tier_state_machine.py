import pytest
from execution.models import SkillRelease


@pytest.fixture
def make_skill(db):
    def _make(**kwargs):
        defaults = {
            'name': 'fsm-probe',
            'version': 'v1',
            'oss_key': 'skills/fsm-probe/v1.tar.gz',
            'hivecore_type': SkillRelease.HivecoreType.KNOWLEDGE,
            'hivecore_tier': SkillRelease.HivecoreTier.WORKSHOP,
            'is_current': True,
            'is_public': True,
            'tier': SkillRelease.Tier.EXPERIMENTAL,
        }
        defaults.update(kwargs)
        return SkillRelease.objects.create(**defaults)
    return _make


@pytest.mark.django_db
def test_promote_experimental_to_beta(make_skill):
    rel = make_skill(name='exp-skill')
    assert rel.tier == SkillRelease.Tier.EXPERIMENTAL
    rel.promote(to_tier=SkillRelease.Tier.BETA)
    rel.refresh_from_db()
    assert rel.tier == SkillRelease.Tier.BETA
    assert rel.is_current is True


@pytest.mark.django_db
def test_promote_beta_to_production(make_skill):
    rel = make_skill(name='beta-skill', tier=SkillRelease.Tier.BETA)
    rel.promote(to_tier=SkillRelease.Tier.PRODUCTION)
    rel.refresh_from_db()
    assert rel.tier == SkillRelease.Tier.PRODUCTION


@pytest.mark.django_db
def test_one_current_per_name_tier(make_skill):
    """Promote demotes any previous is_current=True in target tier."""
    old = make_skill(name='upgradable-skill', version='v1',
                     tier=SkillRelease.Tier.PRODUCTION, is_current=True)
    new = make_skill(name='upgradable-skill', version='v2',
                     tier=SkillRelease.Tier.EXPERIMENTAL, is_current=True)

    new.promote(to_tier=SkillRelease.Tier.PRODUCTION)

    old.refresh_from_db()
    new.refresh_from_db()
    assert new.tier == SkillRelease.Tier.PRODUCTION
    assert new.is_current is True
    productions = SkillRelease.objects.filter(
        name='upgradable-skill',
        tier=SkillRelease.Tier.PRODUCTION,
        is_current=True,
    )
    assert productions.count() == 1
    assert productions.first().pk == new.pk
