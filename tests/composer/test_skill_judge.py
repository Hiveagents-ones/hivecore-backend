from unittest.mock import MagicMock
import pytest


@pytest.mark.django_db
def test_llm_judge_returns_duplicate_verdict():
    from execution.models import SkillRelease
    from orchestration.composer.skill_judge import llm_judge_is_duplicate_sync

    existing = SkillRelease.objects.create(
        name='django-rest-best-practices',
        version='v1',
        oss_key='skills/django-rest-best-practices/v1.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
        description_short='Use when designing Django REST endpoints.',
    )

    fake_block = MagicMock()
    fake_block.type = 'tool_use'
    fake_block.input = {'is_duplicate': True, 'reason': 'Both cover Django REST patterns.'}
    fake_resp = MagicMock()
    fake_resp.content = [fake_block]

    fake_client = MagicMock()
    fake_client.messages.create.return_value = fake_resp

    verdict = llm_judge_is_duplicate_sync(
        client=fake_client,
        model='qwen3.5-plus',
        new={
            'name': 'django-rest-fancy',
            'description_short': 'Use when building Django REST APIs.',
        },
        existing=existing,
    )
    assert verdict['is_duplicate'] is True
    assert 'django' in verdict['reason'].lower() or 'rest' in verdict['reason'].lower()


@pytest.mark.django_db
def test_llm_judge_returns_not_duplicate_for_safety_pair():
    """Safety triad regression test (V2 finding)."""
    from execution.models import SkillRelease
    from orchestration.composer.skill_judge import llm_judge_is_duplicate_sync

    existing = SkillRelease.objects.create(
        name='prompt-injection-defense',
        version='v1',
        oss_key='skills/prompt-injection-defense/v1.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.GATES,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
        description_short='Use when accepting untrusted text into LLM prompts.',
    )

    fake_block = MagicMock()
    fake_block.type = 'tool_use'
    fake_block.input = {
        'is_duplicate': False,
        'reason': 'Different concerns: input sanitisation vs output filtering.',
    }
    fake_resp = MagicMock()
    fake_resp.content = [fake_block]

    fake_client = MagicMock()
    fake_client.messages.create.return_value = fake_resp

    verdict = llm_judge_is_duplicate_sync(
        client=fake_client,
        model='qwen3.5-plus',
        new={
            'name': 'output-toxicity-filter',
            'description_short': 'Use when LLM output may contain unsafe content.',
        },
        existing=existing,
    )
    assert verdict['is_duplicate'] is False
