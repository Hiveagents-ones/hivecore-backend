import os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings_test")

from unittest.mock import patch
import pytest


@pytest.mark.django_db
def test_evaluate_task_promotes_when_score_above_threshold():
    """Score >= 0.6 → tier flips to beta, evaluation_failure cleared."""
    from execution.models import SkillRelease
    rel = SkillRelease.objects.create(
        name='probe-x',
        version='v1',
        oss_key='skills/probe-x/v1.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
        is_public=True,
        is_current=True,
        tier=SkillRelease.Tier.EXPERIMENTAL,
    )

    with patch(
        'orchestration.composer.skill_judge.run_quality_judge_sync',
        return_value=(0.72, 'Good quality.'),
    ):
        from orchestration.tasks import evaluate_skill_release_task
        evaluate_skill_release_task.run(rel.id)

    rel.refresh_from_db()
    assert rel.quality_score == pytest.approx(0.72)
    assert rel.tier == SkillRelease.Tier.BETA
    assert rel.evaluation_failure == ''


@pytest.mark.django_db
def test_evaluate_task_keeps_experimental_when_score_low():
    """Score < 0.6 → tier stays experimental, failure reason recorded."""
    from execution.models import SkillRelease
    rel = SkillRelease.objects.create(
        name='low-quality',
        version='v1',
        oss_key='skills/low-quality/v1.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
        is_public=True,
        is_current=True,
        tier=SkillRelease.Tier.EXPERIMENTAL,
    )

    with patch(
        'orchestration.composer.skill_judge.run_quality_judge_sync',
        return_value=(0.45, 'Body lacks actionable steps.'),
    ):
        from orchestration.tasks import evaluate_skill_release_task
        evaluate_skill_release_task.run(rel.id)

    rel.refresh_from_db()
    assert rel.quality_score == pytest.approx(0.45)
    assert rel.tier == SkillRelease.Tier.EXPERIMENTAL
    assert 'actionable' in rel.evaluation_failure


@pytest.mark.django_db
def test_evaluate_task_skips_when_already_promoted():
    """If tier is already beta/production (e.g. operator promoted), skip."""
    from execution.models import SkillRelease
    rel = SkillRelease.objects.create(
        name='already-promoted',
        version='v1',
        oss_key='skills/already-promoted/v1.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
        is_public=True,
        is_current=True,
        tier=SkillRelease.Tier.BETA,
    )

    with patch(
        'orchestration.composer.skill_judge.run_quality_judge_sync',
    ) as mock_judge:
        from orchestration.tasks import evaluate_skill_release_task
        evaluate_skill_release_task.run(rel.id)
        mock_judge.assert_not_called()
