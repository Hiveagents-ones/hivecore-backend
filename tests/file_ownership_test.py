# -*- coding: utf-8 -*-
"""v104 #1-A: file ownership map from consensus.repos."""


def test_build_map_empty_repos_returns_empty():
    from orchestration._acceptance import _build_file_ownership_map
    assert _build_file_ownership_map([]) == {}
    assert _build_file_ownership_map(None) == {}


def test_build_map_single_repo_single_agent():
    from orchestration._acceptance import _build_file_ownership_map
    repos = [{"name": "backend", "agents": ["Agent-2"]}]
    m = _build_file_ownership_map(repos)
    assert m == {"backend": ["Agent-2"]}


def test_build_map_multi_repo():
    from orchestration._acceptance import _build_file_ownership_map
    repos = [
        {"name": "backend", "agents": ["Agent-2"]},
        {"name": "frontend", "agents": ["Agent-1"]},
        {"name": "design", "agents": ["Agent-3"]},
    ]
    m = _build_file_ownership_map(repos)
    assert m == {
        "backend": ["Agent-2"],
        "frontend": ["Agent-1"],
        "design": ["Agent-3"],
    }


def test_build_map_multiple_agents_per_repo():
    from orchestration._acceptance import _build_file_ownership_map
    repos = [{"name": "frontend", "agents": ["Agent-1", "Agent-3"]}]
    m = _build_file_ownership_map(repos)
    assert m["frontend"] == ["Agent-1", "Agent-3"]


def test_resolve_owner_matches_prefix():
    from orchestration._acceptance import _resolve_owner_for_file
    m = {
        "backend": ["Agent-2"],
        "frontend": ["Agent-1"],
    }
    assert _resolve_owner_for_file("backend/src/routes/foo.ts", m) == "Agent-2"
    assert _resolve_owner_for_file("frontend/src/App.tsx", m) == "Agent-1"


def test_resolve_owner_multiple_agents_returns_first():
    from orchestration._acceptance import _resolve_owner_for_file
    m = {"frontend": ["Agent-1", "Agent-3"]}
    assert _resolve_owner_for_file("frontend/x.tsx", m) == "Agent-1"


def test_resolve_owner_no_match_returns_none():
    from orchestration._acceptance import _resolve_owner_for_file
    m = {"backend": ["Agent-2"]}
    assert _resolve_owner_for_file("unknown/foo.py", m) is None
    assert _resolve_owner_for_file("", m) is None
    assert _resolve_owner_for_file(None, m) is None


def test_resolve_owner_leading_slash_tolerated():
    """File paths sometimes come with leading / — strip before matching."""
    from orchestration._acceptance import _resolve_owner_for_file
    m = {"backend": ["Agent-2"]}
    assert _resolve_owner_for_file("/backend/src/x.ts", m) == "Agent-2"
