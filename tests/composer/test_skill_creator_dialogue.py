"""Tests for orchestration.composer.skill_creator_dialogue (G5 T6)."""
from unittest.mock import MagicMock

import pytest


@pytest.mark.django_db
def test_advance_session_turn_emits_ask_action():
    from django.contrib.auth import get_user_model

    from execution.models import SkillCreatorSession
    from orchestration.composer.skill_creator_dialogue import (
        advance_session_turn_sync,
    )

    u = get_user_model().objects.create_user('d1', 'd1@x.com', 'p')
    session = SkillCreatorSession.objects.create(user=u)

    fake_block = MagicMock()
    fake_block.type = 'tool_use'
    fake_block.input = {'action': 'ask', 'message': 'What task?'}
    fake_resp = MagicMock()
    fake_resp.content = [fake_block]
    fake_client = MagicMock()
    fake_client.messages.create.return_value = fake_resp

    out = advance_session_turn_sync(
        session=session,
        user_message='translation',
        llm_client=fake_client,
        llm_model='qwen3.5-plus',
    )
    assert out['action'] == 'ask'
    assert 'task' in out['message'].lower()


def test_apply_action_to_session_records_history_and_draft():
    from execution.models import SkillCreatorSession
    from orchestration.composer.skill_creator_dialogue import (
        apply_action_to_session,
    )

    session = SkillCreatorSession()
    session.history = []
    session.draft_metadata = {}
    session.draft_skill_md_body = ''

    apply_action_to_session(session, {
        'action': 'generate_draft',
        'message': 'Draft generated',
        'draft_update': {'name': 'translation-helper'},
        'skill_md_body': '# Translation\n...',
    })

    assert len(session.history) == 1
    assert session.history[0]['action'] == 'generate_draft'
    assert session.draft_metadata['name'] == 'translation-helper'
    assert session.draft_skill_md_body.startswith('# Translation')
    assert session.status == session.Status.DRAFT_READY


def test_apply_action_extracts_name_from_h1_when_llm_omits():
    """LLM forgets to set draft_update.name but writes SKILL.md with H1
    — apply_action_to_session should auto-extract the H1 as slug name
    so publish doesn't KeyError on md['name'] later.
    """
    from execution.models import SkillCreatorSession
    from orchestration.composer.skill_creator_dialogue import (
        apply_action_to_session,
    )

    session = SkillCreatorSession()
    session.history = []
    session.draft_metadata = {}
    session.draft_skill_md_body = ''

    apply_action_to_session(session, {
        'action': 'generate_draft',
        'message': 'ok',
        'draft_update': None,
        'skill_md_body': '# CSV to JSONL Data Cleaner\n\nbody...',
    })

    assert session.draft_metadata['name'] == 'csv-to-jsonl-data-cleaner'


def test_apply_action_does_not_override_existing_name():
    """If draft_metadata already has a name, H1 fallback must NOT overwrite."""
    from execution.models import SkillCreatorSession
    from orchestration.composer.skill_creator_dialogue import (
        apply_action_to_session,
    )

    session = SkillCreatorSession()
    session.history = []
    session.draft_metadata = {'name': 'explicit-name'}
    session.draft_skill_md_body = ''

    apply_action_to_session(session, {
        'action': 'generate_draft',
        'message': 'ok',
        'draft_update': None,
        'skill_md_body': '# Different Title\n\nbody.',
    })

    assert session.draft_metadata['name'] == 'explicit-name'


def test_apply_action_no_h1_leaves_name_empty():
    """SKILL.md without H1 → name stays absent, publish surfaces clear error."""
    from execution.models import SkillCreatorSession
    from orchestration.composer.skill_creator_dialogue import (
        apply_action_to_session,
    )

    session = SkillCreatorSession()
    session.history = []
    session.draft_metadata = {}
    session.draft_skill_md_body = ''

    apply_action_to_session(session, {
        'action': 'generate_draft',
        'message': 'ok',
        'draft_update': None,
        'skill_md_body': 'No heading just text.',
    })

    assert 'name' not in (session.draft_metadata or {})
