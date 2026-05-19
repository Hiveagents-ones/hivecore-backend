"""ECI launcher persona env helper (Phase F Task 9)."""
import pytest


@pytest.mark.django_db
def test_build_persona_env_pairs_for_agents():
    """The helper returns a {runtime_id: {ID, BODY}} mapping for each agent."""
    from execution.models import PersonaProfile
    from orchestration.tasks import _build_persona_env_pairs

    PersonaProfile.objects.create(
        persona_id='env-test',
        name='X',
        description_short='x',
        body_markdown='你是 env 测试人格。',
    )
    out = _build_persona_env_pairs([
        ('Agent-A', 'env-test'),
        ('Agent-B', ''),
        ('Agent-C', 'unknown-id'),
    ])

    assert out['Agent-A']['AGENT_PERSONA_ID'] == 'env-test'
    assert '你是 env 测试人格' in out['Agent-A']['AGENT_PERSONA_BODY']
    assert out['Agent-B']['AGENT_PERSONA_ID'] == ''
    assert out['Agent-B']['AGENT_PERSONA_BODY'] == ''
    assert out['Agent-C']['AGENT_PERSONA_ID'] == 'unknown-id'
    assert out['Agent-C']['AGENT_PERSONA_BODY'] == ''


@pytest.mark.django_db
def test_build_persona_env_pairs_uses_resolve_persona():
    """Indirect check: uses resolve_persona, which has the legacy fallback path."""
    from orchestration import persona_registry
    from orchestration.tasks import _build_persona_env_pairs

    persona_registry._LEGACY_PERSONAS['legacy-only'] = '从 legacy 加载。'
    try:
        out = _build_persona_env_pairs([('Agent-Z', 'legacy-only')])
        assert '从 legacy 加载' in out['Agent-Z']['AGENT_PERSONA_BODY']
    finally:
        del persona_registry._LEGACY_PERSONAS['legacy-only']
