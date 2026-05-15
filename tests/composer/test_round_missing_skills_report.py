"""Tests for B.7b: _build_skill_install_report helper on ContainerOrchestrator.

Verifies that the per-agent skill-install data accumulated during Phase
A-1.6 / B.2-skills is correctly aggregated into a round-level summary
dict (D8 diagnosability requirement).
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest


def _make_orchestrator():
    """Construct a minimal ContainerOrchestrator-like object for unit
    testing the helper without invoking the heavy __init__."""
    from orchestration.container_orchestrator import ContainerOrchestrator

    # __init__ may be too heavy; bypass it
    o = ContainerOrchestrator.__new__(ContainerOrchestrator)
    o._skill_install_reports = {}
    return o


def test_build_report_empty():
    o = _make_orchestrator()
    report = o._build_skill_install_report()
    # P-G.4 added ``approved_skills`` + ``rejected_skills`` to the
    # report shape (consent-gate outcome). P-G.5 added
    # ``created_skills`` + ``failed_create_skills`` (auto-create branch
    # outcome). Empty defaults are safe via getattr fallback when
    # ``__init__`` was bypassed.
    assert report == {
        "by_agent": {},
        "missing_skills_union": [],
        "failed_skills_union": [],
        "approved_skills": [],
        "rejected_skills": [],
        "created_skills": [],
        "failed_create_skills": [],
    }


def test_build_report_single_agent():
    o = _make_orchestrator()
    o._skill_install_reports = {
        "a1": {
            "installed_count": 30,
            "missing_skills": ["x"],
            "failed_skills": [],
        },
    }
    report = o._build_skill_install_report()
    assert report["by_agent"] == o._skill_install_reports
    assert report["missing_skills_union"] == ["x"]
    assert report["failed_skills_union"] == []


def test_build_report_unions_dedup_and_sort():
    o = _make_orchestrator()
    o._skill_install_reports = {
        "a1": {"installed_count": 1, "missing_skills": ["b", "a"], "failed_skills": ["x"]},
        "a2": {"installed_count": 1, "missing_skills": ["a", "c"], "failed_skills": ["y"]},
    }
    report = o._build_skill_install_report()
    assert report["missing_skills_union"] == ["a", "b", "c"]  # dedup + sort
    assert report["failed_skills_union"] == ["x", "y"]  # dedup + sort


def test_build_report_handles_none_lists():
    """A poorly-shaped report (e.g. None instead of []) shouldn't crash."""
    o = _make_orchestrator()
    o._skill_install_reports = {
        "a1": {"installed_count": 0, "missing_skills": None, "failed_skills": None},
    }
    report = o._build_skill_install_report()
    assert report["missing_skills_union"] == []
    assert report["failed_skills_union"] == []


def test_build_report_missing_keys_in_inner_dict():
    """A report dict with missing keys shouldn't crash."""
    o = _make_orchestrator()
    o._skill_install_reports = {"a1": {}}
    report = o._build_skill_install_report()
    assert report["missing_skills_union"] == []
    assert report["failed_skills_union"] == []
