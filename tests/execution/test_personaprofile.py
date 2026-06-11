"""PersonaProfile model tests (Phase A Task 1)."""
import pytest


@pytest.mark.django_db
def test_personaprofile_creates_with_defaults():
    from execution.models import PersonaProfile
    p = PersonaProfile.objects.create(
        persona_id='test-id',
        name='测试人格',
        description_short='for unit test',
        body_markdown='你是测试人格。',
    )
    assert p.persona_id == 'test-id'
    assert p.tags == []
    assert p.tier == 'production'
    assert p.is_active is True
    assert p.created_at is not None


@pytest.mark.django_db
def test_personaprofile_persists_tags_and_tier():
    from execution.models import PersonaProfile
    PersonaProfile.objects.create(
        persona_id='tagged',
        name='标签人格',
        description_short='x',
        body_markdown='y',
        tags=['defensive', 'backend-friendly'],
        tier='beta',
        is_active=False,
    )
    p = PersonaProfile.objects.get(persona_id='tagged')
    assert p.tags == ['defensive', 'backend-friendly']
    assert p.tier == 'beta'
    assert p.is_active is False


@pytest.mark.django_db
def test_personaprofile_id_is_primary_key():
    """persona_id is the PK — duplicate creates raise IntegrityError."""
    from execution.models import PersonaProfile
    from django.db import IntegrityError
    PersonaProfile.objects.create(
        persona_id='dup',
        name='A',
        description_short='a',
        body_markdown='a',
    )
    with pytest.raises(IntegrityError):
        PersonaProfile.objects.create(
            persona_id='dup',
            name='B',
            description_short='b',
            body_markdown='b',
        )
