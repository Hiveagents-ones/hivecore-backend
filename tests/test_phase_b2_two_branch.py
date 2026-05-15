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
