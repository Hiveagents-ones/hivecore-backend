# backend/tests/integration/test_dedup_end_to_end.py
"""End-to-end dedup integration test (real DashScope API, nightly only).

Marked @pytest.mark.real_api — default-skipped in normal CI; enabled
via DASHSCOPE_API_KEY in env + `pytest -m real_api`.
"""
from __future__ import annotations

import json
import os
import pathlib

import pytest


pytestmark = pytest.mark.real_api


@pytest.fixture(scope='module')
def corpus():
    fixture_path = pathlib.Path(__file__).parent.parent / 'fixtures' / 'skill_dedup_corpus.json'
    return json.loads(fixture_path.read_text(encoding='utf-8'))


def _ensure_skill(skill_dict):
    """Idempotent create."""
    from execution.models import SkillRelease
    rel, created = SkillRelease.objects.get_or_create(
        name=skill_dict['name'],
        version='v1-test',
        defaults={
            'oss_key': f"skills/{skill_dict['name']}/v1-test.tar.gz",
            'hivecore_type': skill_dict['hivecore_type'],
            'hivecore_tier': SkillRelease.HivecoreTier.WORKSHOP,
            'for_templates': skill_dict['for_templates'],
            'description_short': skill_dict['description_short'],
            'is_public': True,
            'is_current': True,
            'tier': SkillRelease.Tier.PRODUCTION,
        },
    )
    return rel


@pytest.mark.django_db
@pytest.mark.skipif(
    not os.environ.get('DASHSCOPE_API_KEY') and not os.environ.get('API_KEY'),
    reason='No real DashScope API key configured',
)
def test_dedup_catches_zh_to_en_paraphrase(corpus):
    """C2 from fixture: 'acceptance' ↔ 'delivery-verification-checklist'.
    Expected verdict: duplicate.
    """
    from orchestration.composer.skill_dedup import check_duplicate_sync
    from orchestration._coupling_estimator import _llm_client_and_model

    existing_dict = next(s for s in corpus['skills'] if s['name'] == 'acceptance')
    _ensure_skill(existing_dict)
    from execution.services.skill_embedding import trigger_embed_skill
    from execution.models import SkillRelease
    rel = SkillRelease.objects.get(name='acceptance', version='v1-test')
    trigger_embed_skill(rel)
    import time; time.sleep(2)

    candidate_dict = next(s for s in corpus['skills']
                          if s['name'] == 'delivery-verification-checklist')
    client, model = _llm_client_and_model()
    result = check_duplicate_sync(
        new_skill_metadata={
            'name': candidate_dict['name'],
            'description_short': candidate_dict['description_short'],
            'hivecore_type': candidate_dict['hivecore_type'],
            'for_templates': candidate_dict['for_templates'],
        },
        judge_client=client,
        judge_model=model,
    )
    assert result['is_duplicate'] is True, f"Expected dup, got {result}"


@pytest.mark.django_db
@pytest.mark.skipif(
    not os.environ.get('DASHSCOPE_API_KEY') and not os.environ.get('API_KEY'),
    reason='No real DashScope API key configured',
)
def test_dedup_keeps_safety_triad_distinct(corpus):
    """Safety regression: prompt-injection ≠ output-toxicity even though
    cosine is high (~0.65 in V2 testing). LLM-judge must override."""
    from orchestration.composer.skill_dedup import check_duplicate_sync
    from orchestration._coupling_estimator import _llm_client_and_model

    existing_dict = next(s for s in corpus['skills']
                         if s['name'] == 'prompt-injection-defense')
    _ensure_skill(existing_dict)
    from execution.services.skill_embedding import trigger_embed_skill
    from execution.models import SkillRelease
    rel = SkillRelease.objects.get(name='prompt-injection-defense', version='v1-test')
    trigger_embed_skill(rel)
    import time; time.sleep(2)

    candidate_dict = next(s for s in corpus['skills']
                          if s['name'] == 'output-toxicity-filter')
    client, model = _llm_client_and_model()
    result = check_duplicate_sync(
        new_skill_metadata={
            'name': candidate_dict['name'],
            'description_short': candidate_dict['description_short'],
            'hivecore_type': candidate_dict['hivecore_type'],
            'for_templates': candidate_dict['for_templates'],
        },
        judge_client=client,
        judge_model=model,
    )
    assert result['is_duplicate'] is False, f"Expected not-dup, got {result}"
