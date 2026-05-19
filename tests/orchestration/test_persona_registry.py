"""resolve_persona DB + legacy fallback tests (Phase C Task 4)."""
import pytest


def test_resolve_empty_returns_empty():
    from orchestration.persona_registry import resolve_persona
    assert resolve_persona('') == ''
    assert resolve_persona(None) == ''


@pytest.mark.django_db
def test_resolve_from_personaprofile_table():
    from execution.models import PersonaProfile
    from orchestration.persona_registry import resolve_persona

    PersonaProfile.objects.create(
        persona_id='test-from-db',
        name='From DB',
        description_short='x',
        body_markdown='你是从 DB 加载的人格。',
    )
    body = resolve_persona('test-from-db')
    assert '从 DB 加载' in body


@pytest.mark.django_db
def test_resolve_inactive_persona_still_resolves():
    """is_active=False rows still resolve for back-compat with old TeamMember rows."""
    from execution.models import PersonaProfile
    from orchestration.persona_registry import resolve_persona
    PersonaProfile.objects.create(
        persona_id='deactivated',
        name='Deactivated',
        description_short='x',
        body_markdown='我虽然不活跃但仍可被加载。',
        is_active=False,
    )
    assert '不活跃' in resolve_persona('deactivated')


@pytest.mark.django_db
def test_resolve_unknown_falls_back_to_legacy_hardcoded():
    """Unknown id checks _LEGACY_PERSONAS (transition support)."""
    from orchestration import persona_registry
    persona_registry._LEGACY_PERSONAS['legacy-test-id'] = '我是 legacy 人格。'
    try:
        body = persona_registry.resolve_persona('legacy-test-id')
        assert '我是 legacy 人格' in body
    finally:
        del persona_registry._LEGACY_PERSONAS['legacy-test-id']


@pytest.mark.django_db
def test_resolve_truly_unknown_returns_empty():
    """No DB row + no legacy entry → empty string."""
    from orchestration.persona_registry import resolve_persona
    assert resolve_persona('this-does-not-exist-anywhere') == ''
