# -*- coding: utf-8 -*-
"""Tests for ContainerOrchestrator._publish_consensus_decisions /
_publish_round4_task_items — the R3/R4 → Django ingest bridge that
fills ProjectDecision and AgentTaskItem from inside the ECI container.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


@pytest.fixture
def fake_orch():
    """A SimpleNamespace shim with just the attributes the helpers touch.

    Constructing the real ContainerOrchestrator pulls in ECS launcher
    config, anthropic credentials, redis URL etc. — orthogonal to what
    these helpers do, which is parsing dicts and posting to api_client.
    """
    from orchestration.container_orchestrator import ContainerOrchestrator

    orch = SimpleNamespace()
    orch.project_id = "42"
    orch.execution_round_id = "round-uuid-7"
    orch.api_client = SimpleNamespace(
        ingest_timeline_event=AsyncMock(return_value=None)
    )
    # Bind the unbound methods so we can call them with our shim as self.
    orch._publish_consensus_decisions = (
        ContainerOrchestrator._publish_consensus_decisions.__get__(orch)
    )
    orch._publish_round4_task_items = (
        ContainerOrchestrator._publish_round4_task_items.__get__(orch)
    )
    return orch


@pytest.mark.asyncio
async def test_publish_decisions_emits_one_event_per_repo(fake_orch):
    consensus = {
        "repos": [
            {"name": "frontend", "framework": "React 19"},
            {"name": "backend", "framework": "Django 5"},
            {"name": "_blank_no_framework", "framework": ""},  # dropped
        ],
    }
    await fake_orch._publish_consensus_decisions(consensus)

    calls = fake_orch.api_client.ingest_timeline_event.await_args_list
    assert len(calls) == 2
    kinds = [c.kwargs["metadata"]["key"] for c in calls]
    assert "repo:frontend" in kinds
    assert "repo:backend" in kinds
    for c in calls:
        md = c.kwargs["metadata"]
        assert md["category"] == "architecture"
        assert md["round_index"] == 3
        assert md["execution_round_id"] == "round-uuid-7"
        assert c.kwargs["event_type"] == "decision"


@pytest.mark.asyncio
async def test_publish_decisions_emits_api_contracts(fake_orch):
    consensus = {
        "api_contracts": [
            {"path": "/users", "method": "GET", "description": "list"},
            {"path": "/users", "methods": ["GET", "POST"]},
            {"path": "", "method": "GET"},  # dropped (no path)
        ],
    }
    await fake_orch._publish_consensus_decisions(consensus)

    calls = fake_orch.api_client.ingest_timeline_event.await_args_list
    assert len(calls) == 2
    for c in calls:
        md = c.kwargs["metadata"]
        assert md["category"] == "api_design"
    # second event: methods list flattened to "GET,POST"
    methods_vals = [c.kwargs["metadata"]["value"] for c in calls]
    assert "GET,POST" in methods_vals


@pytest.mark.asyncio
async def test_publish_decisions_emits_tech_stack_and_shared_env(fake_orch):
    consensus = {
        "tech_stack": {"language": "Python", "framework": "Django"},
        "shared_env": {"DATABASE_URL": "postgres://..."},
    }
    await fake_orch._publish_consensus_decisions(consensus)

    cats = [
        c.kwargs["metadata"]["category"]
        for c in fake_orch.api_client.ingest_timeline_event.await_args_list
    ]
    assert cats.count("tech_stack") == 2
    assert cats.count("dependency") == 1


@pytest.mark.asyncio
async def test_publish_decisions_noop_on_empty_input(fake_orch):
    await fake_orch._publish_consensus_decisions(None)
    await fake_orch._publish_consensus_decisions({})
    await fake_orch._publish_consensus_decisions({"repos": []})

    assert fake_orch.api_client.ingest_timeline_event.await_count == 0


@pytest.mark.asyncio
async def test_publish_decisions_skipped_when_no_project_id(fake_orch):
    fake_orch.project_id = ""
    await fake_orch._publish_consensus_decisions({
        "repos": [{"name": "x", "framework": "y"}],
    })
    assert fake_orch.api_client.ingest_timeline_event.await_count == 0


@pytest.mark.asyncio
async def test_publish_tasks_emits_one_event_per_agent(fake_orch):
    agent_plans = {
        "Agent-42-1-aaaa": {
            "subtasks": [
                {"id": "t1", "description": "build login page"},
                {"id": "t2", "description": "add validation"},
            ],
        },
        "Agent-42-2-bbbb": {
            "subtasks": [
                {"id": "t3", "description": "create User model"},
            ],
        },
        "Agent-42-3-cccc": {
            "subtasks": [],  # dropped
        },
    }
    await fake_orch._publish_round4_task_items(agent_plans)

    calls = fake_orch.api_client.ingest_timeline_event.await_args_list
    assert len(calls) == 2

    by_agent = {c.kwargs["agent_id"]: c for c in calls}
    assert "Agent-42-1-aaaa" in by_agent
    assert "Agent-42-2-bbbb" in by_agent

    a1 = by_agent["Agent-42-1-aaaa"]
    assert a1.kwargs["event_type"] == "task_board_updated"
    assert len(a1.kwargs["metadata"]["tasks"]) == 2
    assert a1.kwargs["metadata"]["tasks"][0] == {
        "description": "build login page",
        "status": "pending",
    }
    assert a1.kwargs["metadata"]["execution_round_id"] == "round-uuid-7"
    assert a1.kwargs["metadata"]["round_index"] == 4


@pytest.mark.asyncio
async def test_publish_tasks_drops_subtasks_with_blank_description(fake_orch):
    agent_plans = {
        "Agent-99-1-xx": {
            "subtasks": [
                {"id": "ok", "description": "valid task"},
                {"id": "blank", "description": ""},
                {"id": "none"},  # no description key
            ],
        },
    }
    await fake_orch._publish_round4_task_items(agent_plans)

    calls = fake_orch.api_client.ingest_timeline_event.await_args_list
    assert len(calls) == 1
    assert len(calls[0].kwargs["metadata"]["tasks"]) == 1


@pytest.mark.asyncio
async def test_publish_tasks_noop_on_empty_input(fake_orch):
    await fake_orch._publish_round4_task_items(None)
    await fake_orch._publish_round4_task_items({})
    assert fake_orch.api_client.ingest_timeline_event.await_count == 0
