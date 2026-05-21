# -*- coding: utf-8 -*-
"""Tests for P0-C: _dual_write_snapshot must fall back to
``metadata.sender_agent_id`` when ``agent_id`` is blank.

Staging history shows 2849 collaboration_message TimelineEvent rows with
``agentscope_agent_id=''`` and the real sender stored only in
``metadata.sender_agent_id``. Pre-fix, _dual_write_snapshot bailed out at
the ``if not agent_id: return`` guard, so the snapshot table stayed at
38 rows (the only ones that ever had agent_id populated).
"""

from __future__ import annotations

import pytest

from api.models import Agent, AgentCollaboration, Project, TeamMember
from observability.views import IngestTimelineView


def _setup_project_with_agent(name: str, agent_no: str = "Agent-99-1-aaaa"):
    project = Project.objects.create(name=name)
    agent = Agent.objects.create(name="前端开发工程师", agent_no=agent_no)
    TeamMember.objects.create(project=project, agent=agent)
    return project, agent


@pytest.mark.django_db
def test_dual_write_collab_uses_sender_agent_id_when_agent_id_blank():
    """The realistic staging shape: agent_id='' + metadata.sender_agent_id set."""
    project, agent = _setup_project_with_agent("P-collab-fallback")
    view = IngestTimelineView()

    view._dual_write_snapshot(
        event_type="collaboration_message",
        project_id_str=str(project.id),
        agent_id="",  # empty — must fall back
        message="我建议用 React 19",
        metadata={
            "sender_agent_id": "Agent-99-1-aaaa",
            "sender_role": "前端工程师",
            "msg_type": "broadcast",
            "content": "我建议用 React 19",
        },
    )

    collab = AgentCollaboration.objects.filter(project=project).first()
    assert collab is not None
    assert collab.agent_id == agent.id
    assert collab.content == "我建议用 React 19"


@pytest.mark.django_db
def test_dual_write_collab_skips_when_both_agent_id_and_sender_blank():
    """If neither agent_id nor metadata.sender_agent_id is set, skip silently."""
    project, _ = _setup_project_with_agent("P-collab-noskip-noop")
    view = IngestTimelineView()

    view._dual_write_snapshot(
        event_type="collaboration_message",
        project_id_str=str(project.id),
        agent_id="",
        message="orphan message",
        metadata={"content": "orphan", "msg_type": "broadcast"},
    )

    assert AgentCollaboration.objects.filter(project=project).count() == 0


@pytest.mark.django_db
def test_dual_write_thinking_falls_back_to_metadata_agent_name():
    """thinking events with blank agent_id should look in metadata.agent_name."""
    from api.models import AgentThinking

    project, agent = _setup_project_with_agent(
        "P-think-fallback", agent_no="Agent-42-1-bbbb"
    )
    view = IngestTimelineView()

    view._dual_write_snapshot(
        event_type="agent_thinking",
        project_id_str=str(project.id),
        agent_id="",
        message="I am reasoning about the task",
        metadata={
            "agent_name": "前端开发工程师",
            "thinking_content": "I am reasoning about the task",
            "thinking_type": "reasoning",
        },
    )

    th = AgentThinking.objects.filter(project=project).first()
    assert th is not None
    assert th.agent_id == agent.id
