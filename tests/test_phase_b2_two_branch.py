"""Integration test for Phase B.2-skills double-branch aggregation (P-G.5)."""

import pytest


def _make_plan(repos_skills_per_agent):
    """Make a dict that looks like the orchestrator's `consensus_plans`."""
    plans = {}
    for agent_id, repos in repos_skills_per_agent.items():
        plans[agent_id] = {
            'subtasks': [
                {'id': 'st-1', 'description': 'x',
                 'parent_requirements': [], 'files': []},
            ],
            'estimated_files': [],
            'repos': repos,
        }
    return plans


def test_aggregate_repos_skills_splits_by_source():
    """P-G.5 §4.4: aggregator separates catalog vs create skills across agents."""
    from orchestration.container_orchestrator import _split_skill_sources

    plans = _make_plan({
        'backend-1': [
            {'name': 'backend', 'skills': [
                {'name': 'django-orm-basics', 'source': 'catalog',
                 'reason': 'query'},
                {'name': 'fastapi-streaming', 'source': 'create',
                 'reason': 'SSE needed'},
            ]},
        ],
        'frontend-1': [
            {'name': 'frontend', 'skills': [
                {'name': 'django-orm-basics', 'source': 'catalog'},
                {'name': 'redis-pubsub-helpers', 'source': 'create',
                 'reason': 'multi-channel pubsub'},
            ]},
        ],
    })

    catalog_by_agent, create_specs = _split_skill_sources(plans)

    # catalog: per-agent dict (used by build_proposal)
    assert set(catalog_by_agent['backend-1']) == {'django-orm-basics'}
    assert set(catalog_by_agent['frontend-1']) == {'django-orm-basics'}

    # create: list of {name, reason, requested_by_agent}
    create_names = {s['name'] for s in create_specs}
    assert create_names == {'fastapi-streaming', 'redis-pubsub-helpers'}


def test_split_handles_no_repos_field():
    """An R4 plan that didn't fill repos[].skills shouldn't crash."""
    from orchestration.container_orchestrator import _split_skill_sources

    plans = {'a': {'subtasks': [{}], 'estimated_files': []}}  # no repos key
    catalog, create = _split_skill_sources(plans)
    assert catalog == {} and create == []


def test_split_drops_invalid_source():
    """Unknown `source` value is logged and skipped (not crash)."""
    from orchestration.container_orchestrator import _split_skill_sources

    plans = _make_plan({
        'a': [
            {'name': 'r1', 'skills': [
                {'name': 'mystery-skill', 'source': '????'},
            ]},
        ],
    })
    catalog, create = _split_skill_sources(plans)
    assert catalog == {} and create == []


def test_single_agent_run_consensus_returns_plan_dict(tmp_path):
    """P-G.5 方案 C: ``_run_consensus`` must return a non-None
    ``consensus_plans`` for single-agent rounds so Phase B.2-skills
    has a single source of plan dicts to split.
    """
    import asyncio
    import os
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from orchestration.container_orchestrator import ContainerOrchestrator

    shared = str(tmp_path / "shared")
    os.makedirs(os.path.join(shared, "contracts"), exist_ok=True)

    orch = object.__new__(ContainerOrchestrator)
    orch.config = {"_incremental_round": False, "acceptance_feedback": None}
    orch.requirement = "Single agent FastAPI streaming server"
    orch._shared_dir = shared
    orch.sse = MagicMock()
    orch.sse.on_progress = MagicMock()
    orch.sse.on_collaboration = MagicMock()

    work_nodes = [{
        "node_id": "req-only",
        "requirement": "Build SSE endpoint",
        "assigned_agent_ids": ["agent-be"],
        "metadata": {"agent_name": "Backend"},
    }]
    config_map = {
        "agent-be": {
            "agent_id": "agent-be",
            "role": "Backend",
            "template": "fastapi",
        },
    }
    llm_config = {
        "anthropic_base_url": "https://test.api/v1",
        "anthropic_api_key": "sk-test",
        "model": "claude-test",
    }

    # R4 mock: agent calls lookup_skills 0 times then submit_plan.
    plan_input = {
        "subtasks": [
            {"id": "sub-1", "description": "build SSE endpoint",
             "parent_requirements": ["req-only"],
             "files": ["src/app.py"]},
        ],
        "estimated_files": ["src/app.py"],
        "repos": [
            {"name": "backend", "skills": [
                {"name": "fastapi-sse", "source": "create",
                 "reason": "need SSE"},
            ]},
        ],
    }

    async def mock_create(**kwargs):
        tools = kwargs.get("tools", []) or []
        names = {t.get("name") if isinstance(t, dict) else "" for t in tools}
        if "submit_plan" in names:
            block = SimpleNamespace(
                type="tool_use", name="submit_plan", id="t1",
                input=plan_input,
            )
            return SimpleNamespace(content=[block], usage=None)
        # Anything else: empty text response.
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text="")],
        )

    with patch("anthropic.AsyncAnthropic") as MockClient:
        instance = MockClient.return_value
        instance.messages = MagicMock()
        instance.messages.create = mock_create
        spec, plans = asyncio.new_event_loop().run_until_complete(
            orch._run_consensus(work_nodes, config_map, llm_config),
        )

    # Plan C invariant: single-agent path must yield real plans.
    assert plans is not None, (
        "single-agent _run_consensus must return a plan dict "
        "(Plan C); got None → Phase B.2-skills cannot read "
        "repos[].skills"
    )
    assert "agent-be" in plans
    repos = plans["agent-be"].get("repos") or []
    assert repos, "R4 plan must carry repos[]"
    skills = repos[0].get("skills") or []
    skill_names = {s.get("name") for s in skills}
    assert "fastapi-sse" in skill_names, (
        "single-agent path must surface repos[].skills from R4 so "
        "_split_skill_sources can route it to Phase B.2-skills"
    )
