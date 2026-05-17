"""Conversational Skill Creator dialogue engine (Roadmap §3.3 G5).

State machine over :class:`execution.models.SkillCreatorSession` driven
by an Anthropic-compatible LLM via ``tool_use``.

The engine is intentionally stateless at the module level; each call
takes a session, the latest user message, and an LLM client/model, and
returns an action dict that the caller can apply via
:func:`apply_action_to_session` before persisting.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


_DIALOGUE_TOOL = {
    "name": "emit_dialogue_action",
    "description": "Decide what to do next in the skill creation dialogue.",
    "input_schema": {
        "type": "object",
        "required": ["action", "message"],
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "ask",
                    "request_upload",
                    "generate_draft",
                    "trigger_test",
                    "finalize",
                ],
            },
            "message": {"type": "string"},
            "draft_update": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "description_short": {"type": "string"},
                    "hivecore_type": {"type": "string"},
                    "for_templates": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                },
            },
            "skill_md_body": {"type": "string"},
        },
    },
}


_SYSTEM_PROMPT = """You are HiveCore's Skill Wizard — a helpful assistant
helping a user create a new Claude Skill via conversation.

Phases (use the emit_dialogue_action tool):
1. ask: Clarify what the user wants — task, trigger, expected output, agent type
2. request_upload: Ask for materials (docs, scripts, examples) if useful
3. generate_draft: Produce a SKILL.md body once you have enough info
4. trigger_test: After draft, suggest running multi-scenario test
5. finalize: User accepts draft + test passes → ready to publish

Be concise. Always answer via emit_dialogue_action."""


def advance_session_turn_sync(
    *,
    session,
    user_message: str,
    llm_client: Any,
    llm_model: str,
) -> dict:
    """Run one LLM turn over the session's history + new user message.

    Args:
        session (`SkillCreatorSession`):
            Persisted session whose ``history`` provides prior turns.
        user_message (`str`):
            The latest user-supplied message for this turn.
        llm_client (`Any`):
            An Anthropic-compatible client exposing ``messages.create``.
        llm_model (`str`):
            Model id passed through to the LLM client.

    Returns:
        `dict`:
            ``{action, message, draft_update, skill_md_body}`` — the
            decision parsed out of the LLM's tool_use block. Caller is
            responsible for applying it via :func:`apply_action_to_session`.
    """
    msgs = []
    for h in (session.history or []):
        role = h.get("role", "user")
        content = h.get("content", "")
        if role in ("user", "assistant") and content:
            msgs.append({"role": role, "content": content})
    msgs.append({"role": "user", "content": user_message})

    resp = llm_client.messages.create(
        model=llm_model,
        max_tokens=2000,
        system=_SYSTEM_PROMPT,
        tools=[_DIALOGUE_TOOL],
        tool_choice={"type": "tool", "name": "emit_dialogue_action"},
        thinking={"type": "disabled"},
        messages=msgs,
    )

    for block in resp.content:
        if getattr(block, "type", None) == "tool_use":
            payload = dict(block.input)
            return {
                'action': payload.get('action', 'ask'),
                'message': payload.get('message', ''),
                'draft_update': payload.get('draft_update'),
                'skill_md_body': payload.get('skill_md_body'),
            }

    logger.warning('[skill-dialogue] no tool_use block')
    return {
        'action': 'ask',
        'message': 'Could you tell me more about what you want this skill to do?',
        'draft_update': None,
        'skill_md_body': None,
    }


def apply_action_to_session(session, action: dict) -> None:
    """Mutate ``session`` in-place to reflect ``action``.

    The caller must call ``session.save()`` after invocation.

    Args:
        session (`SkillCreatorSession`):
            Target session (may be unsaved/new).
        action (`dict`):
            Decision dict as produced by :func:`advance_session_turn_sync`.
    """
    session.history.append({
        "role": "assistant",
        "content": action.get('message', ''),
        "action": action.get('action'),
    })
    if action.get('draft_update'):
        session.draft_metadata = {
            **(session.draft_metadata or {}),
            **action['draft_update'],
        }
    if action.get('skill_md_body'):
        session.draft_skill_md_body = action['skill_md_body']
        if session.status == session.Status.IN_PROGRESS:
            session.status = session.Status.DRAFT_READY
