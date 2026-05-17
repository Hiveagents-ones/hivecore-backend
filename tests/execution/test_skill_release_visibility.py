import os
from unittest.mock import patch, MagicMock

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


def test_agent_embedding_config_falls_back_to_dashscope_env():
    """When LLMConfig row is missing api_key, env fallback should look for
    DASHSCOPE_EMBED_MODEL (Phase B D4)."""
    with patch.dict(os.environ, {
        'API_KEY': 'dummy-key',
        'DASHSCOPE_EMBED_MODEL': 'text-embedding-v4',
    }, clear=False):
        with patch('agentscope.scripts._llm_config.get_embedding_config') as mock_cfg:
            mock_cfg.return_value = {}
            from execution.services.agent_embedding import _get_embedding_config
            cfg = _get_embedding_config()
            assert cfg['model'] == 'text-embedding-v4'
            assert 'dashscope' in cfg['base_url'] or cfg['base_url'].endswith('/v1')


def test_embed_query_text_sync_returns_vector(monkeypatch):
    """embed_query_text_sync calls DashScope HTTP API and returns the vector."""
    fake_resp = MagicMock()
    fake_resp.json.return_value = {
        'data': [{'embedding': [0.1] * 2048, 'index': 0}],
    }
    fake_resp.raise_for_status = lambda: None

    monkeypatch.setattr('requests.post', lambda *a, **kw: fake_resp)
    monkeypatch.setattr(
        'execution.services.skill_embedding._get_embedding_endpoint',
        lambda: ('https://example.test/v1', 'sk-test', 'text-embedding-v4'),
    )

    from execution.services.skill_embedding import embed_query_text_sync
    vec = embed_query_text_sync(
        name='django-rest-helpers',
        description_short='Use when building Django REST APIs.',
    )
    assert len(vec) == 2048
    assert vec[0] == 0.1


def test_search_similar_skills_sync_empty_candidates_short_circuits():
    """search_similar_skills_sync returns [] without DB call when no candidates."""
    from execution.services.skill_embedding import search_similar_skills_sync
    out = search_similar_skills_sync(
        query_embedding=[0.0] * 2048,
        candidate_doc_ids=[],
    )
    assert out == []
