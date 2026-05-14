"""Unit tests for _flatten_consensus_skills helper (B.7 / P-G.3).

Tests cover the module-level helper that converts a Manager consensus
dict into an agent_id → skill names map used by the second-pass
prepare_agent_home call inside _execute_task_graph.
"""
import logging

import pytest

from orchestration.container_orchestrator import (
    _flatten_consensus_skills,
    _merge_skill_install_reports,
)


def test_flatten_skills_simple():
    """Each repo's agents get exactly its skill list."""
    consensus = {
        "consensus": {
            "repos": [
                {"name": "backend", "agents": ["a1"], "skills": ["django-orm"]},
                {"name": "frontend", "agents": ["a2"], "skills": ["react-knowledge"]},
            ],
        },
    }
    out = _flatten_consensus_skills(consensus)
    assert out == {"a1": ["django-orm"], "a2": ["react-knowledge"]}


def test_flatten_skills_multi_agent_per_repo():
    """Multiple agents in one repo all inherit the same skill list."""
    consensus = {
        "consensus": {
            "repos": [
                {"name": "be", "agents": ["a1", "a2"], "skills": ["s1", "s2"]},
            ],
        },
    }
    out = _flatten_consensus_skills(consensus)
    assert out == {"a1": ["s1", "s2"], "a2": ["s1", "s2"]}


def test_flatten_skills_missing_field_returns_empty():
    """A repo without a 'skills' key is silently skipped."""
    out = _flatten_consensus_skills(
        {"consensus": {"repos": [{"name": "x", "agents": ["a"]}]}}
    )
    assert out == {}


def test_flatten_skills_non_list_emits_warning_and_skips(caplog):
    """A non-list 'skills' value emits a WARNING and is skipped."""
    consensus = {
        "consensus": {
            "repos": [
                {"name": "x", "agents": ["a"], "skills": "django-orm"},  # str not list
            ],
        },
    }
    with caplog.at_level(logging.WARNING):
        out = _flatten_consensus_skills(consensus)
    assert out == {}
    assert any("not a list" in record.message for record in caplog.records)


def test_flatten_skills_empty_repos_list():
    """An empty repos list returns an empty map."""
    assert _flatten_consensus_skills({"consensus": {"repos": []}}) == {}


def test_flatten_skills_missing_consensus_key():
    """Missing top-level 'consensus' key returns an empty map."""
    assert _flatten_consensus_skills({}) == {}


def test_flatten_skills_agent_accumulates_from_multiple_repos():
    """An agent appearing in multiple repos accumulates all their skills."""
    consensus = {
        "consensus": {
            "repos": [
                {"name": "be", "agents": ["a1"], "skills": ["s1"]},
                {"name": "shared", "agents": ["a1"], "skills": ["s2", "s3"]},
            ],
        },
    }
    out = _flatten_consensus_skills(consensus)
    assert out == {"a1": ["s1", "s2", "s3"]}


def test_flatten_skills_empty_skills_list_skipped():
    """A repo with an explicit empty skills list is silently skipped."""
    out = _flatten_consensus_skills(
        {"consensus": {"repos": [{"name": "x", "agents": ["a"], "skills": []}]}}
    )
    assert out == {}


def test_merge_reports_sums_installed_count():
    """installed_count fields are summed across A-1.6 and B.2-skills reports."""
    a = {
        "installed_count": 30,
        "missing_skills": [],
        "failed_skills": [],
    }
    b = {
        "installed_count": 2,
        "missing_skills": ["x"],
        "failed_skills": [],
    }
    out = _merge_skill_install_reports(a, b)
    assert out["installed_count"] == 32
    assert out["missing_skills"] == ["x"]
    assert out["failed_skills"] == []


def test_merge_reports_concats_missing_and_failed():
    """List fields (missing_skills, failed_skills) are concatenated."""
    a = {
        "installed_count": 1,
        "missing_skills": ["m1"],
        "failed_skills": ["f1"],
    }
    b = {
        "installed_count": 1,
        "missing_skills": ["m2"],
        "failed_skills": [],
    }
    out = _merge_skill_install_reports(a, b)
    assert out["missing_skills"] == ["m1", "m2"]
    assert out["failed_skills"] == ["f1"]
    assert out["installed_count"] == 2


def test_merge_reports_no_existing_returns_new():
    """When existing is None, new report is returned as-is."""
    new = {
        "installed_count": 3,
        "missing_skills": [],
        "failed_skills": [],
    }
    assert _merge_skill_install_reports(None, new) == new
