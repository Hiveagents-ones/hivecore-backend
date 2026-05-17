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
