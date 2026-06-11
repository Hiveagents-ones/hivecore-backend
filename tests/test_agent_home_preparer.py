# -*- coding: utf-8 -*-
"""Tests for orchestration.agent_home_preparer.

P-G.1/P-G.2 — orchestrator writes baked + dynamic skills to the
sidecar's mounted home volume (``/workspace/_agent-homes/{agent_id}/``)
before consensus.  Sidecar sees the same content via ``/home/node/.claude/``.

Note: prepare_agent_home returns a dict (P-G.2 D8) not an int.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

from orchestration.agent_home_preparer import prepare_agent_home


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_baked_skill(root: Path, name: str, body: str = "skill body") -> Path:
    """Create a fake baked skill directory with SKILL.md."""
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(body)
    return skill_dir


# ---------------------------------------------------------------------------
# Default (baked) skills installation
# ---------------------------------------------------------------------------


class TestBakedSkills:
    """Image-baked skills get copied into the home volume."""

    def test_baked_skills_copied_into_home(self, tmp_path: Path):
        baked = tmp_path / "opt-skills"
        _make_baked_skill(baked, "tdd-workflow", "tdd content")
        _make_baked_skill(baked, "commit-gates", "commit content")

        home_root = tmp_path / "agent-homes" / "agent-1"
        report = prepare_agent_home(
            agent_id="agent-1",
            home_root=str(home_root),
            baked_paths=[str(baked)],
        )

        target = home_root / "skills"
        assert (target / "tdd-workflow" / "SKILL.md").read_text() == "tdd content"
        assert (target / "commit-gates" / "SKILL.md").read_text() == "commit content"
        assert report["installed_count"] == 2

    def test_multiple_baked_paths_merge(self, tmp_path: Path):
        """/opt/agent/skills + /opt/skills both copied (real layout)."""
        baked_a = tmp_path / "opt-agent-skills"
        baked_b = tmp_path / "opt-skills"
        _make_baked_skill(baked_a, "verify")
        _make_baked_skill(baked_b, "docx")

        home_root = tmp_path / "homes" / "a-1"
        report = prepare_agent_home(
            agent_id="a-1",
            home_root=str(home_root),
            baked_paths=[str(baked_a), str(baked_b)],
        )

        target = home_root / "skills"
        assert (target / "verify" / "SKILL.md").exists()
        assert (target / "docx" / "SKILL.md").exists()
        assert report["installed_count"] == 2

    def test_missing_baked_path_silently_skipped(self, tmp_path: Path):
        """Non-existent baked path (e.g. only one image has /opt/skills) is fine."""
        baked = tmp_path / "exists"
        _make_baked_skill(baked, "real-skill")
        missing = tmp_path / "does-not-exist"

        home_root = tmp_path / "homes" / "a-1"
        report = prepare_agent_home(
            agent_id="a-1",
            home_root=str(home_root),
            baked_paths=[str(missing), str(baked)],
        )

        assert (home_root / "skills" / "real-skill" / "SKILL.md").exists()
        assert report["installed_count"] == 1


# ---------------------------------------------------------------------------
# Dynamic skills (registry) — stub behaviour for P-G.1
# ---------------------------------------------------------------------------


class TestDynamicSkillsRegistry:
    """P-G.2 wires install_skill_bundle into the dynamic layer."""

    def test_dynamic_skills_empty_by_default(self, tmp_path: Path):
        baked = tmp_path / "baked"
        _make_baked_skill(baked, "x")
        home_root = tmp_path / "h" / "a-1"
        # No dynamic_skills argument → should not raise, only baked installed
        report = prepare_agent_home(
            agent_id="a-1",
            home_root=str(home_root),
            baked_paths=[str(baked)],
        )
        assert report["installed_count"] == 1
        assert report["missing_skills"] == []
        assert report["failed_skills"] == []

    def test_dynamic_skills_unknown_name_goes_to_missing(self, tmp_path: Path):
        """Registry miss (install_skill_bundle returns False) → missing_skills."""
        baked = tmp_path / "baked"
        _make_baked_skill(baked, "x")
        home_root = tmp_path / "h" / "a-1"
        with patch(
            "orchestration.composer.skill_registry.install_skill_bundle",
            return_value=False,
        ):
            report = prepare_agent_home(
                agent_id="a-1",
                home_root=str(home_root),
                baked_paths=[str(baked)],
                dynamic_skills=["react_spa", "django_rest"],
            )
        # Baked: 1, dynamic: both missing
        assert report["installed_count"] == 1
        assert report["missing_skills"] == ["react_spa", "django_rest"]
        assert report["failed_skills"] == []


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------


class TestIdempotent:
    """Re-running prepare_agent_home should be safe (Round 2+ scenario)."""

    def test_rerun_does_not_fail(self, tmp_path: Path):
        baked = tmp_path / "baked"
        _make_baked_skill(baked, "tdd")
        home_root = tmp_path / "h" / "a-1"

        prepare_agent_home(
            agent_id="a-1",
            home_root=str(home_root),
            baked_paths=[str(baked)],
        )
        # Second run with same args should succeed (dirs_exist_ok semantics).
        report2 = prepare_agent_home(
            agent_id="a-1",
            home_root=str(home_root),
            baked_paths=[str(baked)],
        )
        assert report2["installed_count"] == 1
        assert (home_root / "skills" / "tdd" / "SKILL.md").exists()

    def test_rerun_picks_up_updated_baked_content(self, tmp_path: Path):
        """If baked source changed (bundle hot-update), new run reflects it."""
        baked = tmp_path / "baked"
        _make_baked_skill(baked, "tdd", body="v1")
        home_root = tmp_path / "h" / "a-1"

        prepare_agent_home(
            agent_id="a-1",
            home_root=str(home_root),
            baked_paths=[str(baked)],
        )
        # Update baked source (simulate bundle reload)
        (baked / "tdd" / "SKILL.md").write_text("v2")
        prepare_agent_home(
            agent_id="a-1",
            home_root=str(home_root),
            baked_paths=[str(baked)],
        )
        assert (home_root / "skills" / "tdd" / "SKILL.md").read_text() == "v2"
