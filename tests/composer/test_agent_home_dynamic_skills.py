# -*- coding: utf-8 -*-
"""Tests for the P-G.2 dynamic skill layer in prepare_agent_home.

D8 decision: prepare_agent_home returns a dict with installed_count,
missing_skills, and failed_skills so that B.7b's round-result reporting
can surface install problems to the caller.
"""
from __future__ import annotations
from pathlib import Path
from unittest.mock import patch

import pytest

from orchestration.agent_home_preparer import prepare_agent_home


def test_dynamic_skill_installed(tmp_path: Path):
    def _fake_install(*, name, dest_dir, tier):
        target = Path(dest_dir) / name / "SKILL.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"# {name}")
        return True

    with patch(
        "orchestration.composer.skill_registry.install_skill_bundle",
        side_effect=_fake_install,
    ) as inst:
        report = prepare_agent_home(
            agent_id="a1",
            home_root=str(tmp_path),
            baked_paths=[],  # skip baked layer, dynamic only
            dynamic_skills=["react-knowledge", "django-orm"],
        )

    assert inst.call_count == 2
    assert report["installed_count"] == 2
    assert report["missing_skills"] == []
    assert report["failed_skills"] == []
    assert (tmp_path / "skills" / "react-knowledge" / "SKILL.md").exists()


def test_dynamic_skill_one_failure_does_not_block_rest(tmp_path: Path):
    def _flaky(*, name, dest_dir, tier):
        if name == "broken":
            raise RuntimeError("OSS 500")
        Path(dest_dir, name).mkdir(parents=True, exist_ok=True)
        return True

    with patch(
        "orchestration.composer.skill_registry.install_skill_bundle",
        side_effect=_flaky,
    ):
        report = prepare_agent_home(
            agent_id="a1", home_root=str(tmp_path), baked_paths=[],
            dynamic_skills=["broken", "ok"],
        )
    assert report["installed_count"] == 1
    assert report["missing_skills"] == []
    # D8 — exception → failed_skills (distinct from "registry miss")
    assert report["failed_skills"] == ["broken"]
    assert (tmp_path / "skills" / "ok").is_dir()


def test_dynamic_skill_not_registered_goes_to_missing(tmp_path: Path):
    with patch(
        "orchestration.composer.skill_registry.install_skill_bundle",
        return_value=False,  # registry miss
    ):
        report = prepare_agent_home(
            agent_id="a1", home_root=str(tmp_path), baked_paths=[],
            dynamic_skills=["does-not-exist"],
        )
    assert report["installed_count"] == 0
    assert report["missing_skills"] == ["does-not-exist"]
    assert report["failed_skills"] == []


def test_no_dynamic_skills_returns_zero_report(tmp_path: Path):
    """Return shape must be a complete dict even when dynamic_skills is None."""
    report = prepare_agent_home(
        agent_id="a1", home_root=str(tmp_path), baked_paths=[],
    )
    assert isinstance(report, dict)
    assert report["installed_count"] == 0
    assert report["missing_skills"] == []
    assert report["failed_skills"] == []
