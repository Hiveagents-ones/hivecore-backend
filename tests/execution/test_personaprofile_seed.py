"""PersonaProfile seed migration tests (Phase A Task 2)."""
import pytest


@pytest.mark.django_db
def test_seed_creates_eight_personas():
    from execution.models import PersonaProfile
    active = PersonaProfile.objects.filter(is_active=True).count()
    assert active >= 8, (
        f'expected 8+ active persona rows after seed, got {active}'
    )


@pytest.mark.django_db
def test_seed_includes_evidence_driven_with_body():
    from execution.models import PersonaProfile
    p = PersonaProfile.objects.get(persona_id='evidence-driven')
    assert p.is_active is True
    assert p.tier == 'production'
    assert 150 <= len(p.body_markdown) <= 500
    assert '证据' in p.body_markdown
    assert 'rigorous' in p.tags


@pytest.mark.django_db
def test_seed_includes_pragmatic_shipper():
    from execution.models import PersonaProfile
    p = PersonaProfile.objects.get(persona_id='pragmatic-shipper')
    assert '跑起来' in p.body_markdown or 'ship' in p.body_markdown.lower()


@pytest.mark.django_db
def test_seed_personas_all_have_unique_id_and_name():
    from execution.models import PersonaProfile
    ids = list(PersonaProfile.objects.values_list('persona_id', flat=True))
    names = list(PersonaProfile.objects.values_list('name', flat=True))
    assert len(ids) == len(set(ids)), 'persona_id must be unique (PK)'
    assert len(names) == len(set(names)), 'name should be unique'
