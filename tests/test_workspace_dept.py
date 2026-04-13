# -*- coding: utf-8 -*-
"""Tests for create_dept_workspace() module-level function."""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

from orchestration.workspace_manager import create_dept_workspace


def test_create_dept_workspace():
    """Verify all directories created: repos, deliverables, agent homes, shared/acceptance, shared/contracts."""
    with tempfile.TemporaryDirectory() as base_dir:
        result = create_dept_workspace(
            base_dir=base_dir,
            dept_name="backend",
            agent_ids=["agent-1", "agent-2"],
            qa_agent_id="qa-agent",
        )

        dept_dir = Path(result["dept_dir"])

        assert dept_dir.is_dir(), "dept_dir should exist"
        assert (dept_dir / "repos").is_dir()
        assert (dept_dir / "deliverables").is_dir()
        assert (dept_dir / "shared" / "contracts").is_dir()
        assert (dept_dir / "shared" / "acceptance").is_dir()
        assert (dept_dir / "_agent-homes" / "agent-1").is_dir()
        assert (dept_dir / "_agent-homes" / "agent-2").is_dir()
        assert (dept_dir / "_agent-homes" / "qa-agent").is_dir()


def test_create_dept_workspace_global_shared():
    """Verify global shared/ with contracts/, deliverables/, events/ subdirs."""
    with tempfile.TemporaryDirectory() as base_dir:
        result = create_dept_workspace(
            base_dir=base_dir,
            dept_name="frontend",
            agent_ids=["fe-agent"],
            qa_agent_id="qa-fe",
        )

        shared_dir = Path(result["shared_dir"])

        assert shared_dir.is_dir(), "shared_dir should exist"
        assert (shared_dir / "contracts").is_dir()
        assert (shared_dir / "deliverables").is_dir()
        assert (shared_dir / "events").is_dir()


def test_create_multiple_dept_workspaces():
    """Call twice with different dept names — isolated dept dirs but same shared dir."""
    with tempfile.TemporaryDirectory() as base_dir:
        result_a = create_dept_workspace(
            base_dir=base_dir,
            dept_name="alpha",
            agent_ids=["a1"],
            qa_agent_id="qa-a",
        )
        result_b = create_dept_workspace(
            base_dir=base_dir,
            dept_name="beta",
            agent_ids=["b1"],
            qa_agent_id="qa-b",
        )

        assert result_a["dept_dir"] != result_b["dept_dir"], "dept dirs must be isolated"
        assert result_a["shared_dir"] == result_b["shared_dir"], "shared dir must be same"

        assert Path(result_a["dept_dir"]).is_dir()
        assert Path(result_b["dept_dir"]).is_dir()


def test_dept_config_json_written():
    """Pass dept_config dict, verify JSON file written correctly."""
    config = {"team": "backend", "max_agents": 3, "timeout": 600}

    with tempfile.TemporaryDirectory() as base_dir:
        result = create_dept_workspace(
            base_dir=base_dir,
            dept_name="myteam",
            agent_ids=["ag1"],
            qa_agent_id="qa-1",
            dept_config=config,
        )

        config_file = Path(result["dept_dir"]) / "dept-config.json"
        assert config_file.is_file(), "dept-config.json should exist"

        written = json.loads(config_file.read_text(encoding="utf-8"))
        assert written == config
