"""Regression tests for authoritative clone finalisation on reuse."""

from __future__ import annotations

import builtins
import json
import os
import subprocess

import pytest

from orchestration.workspace_manager import WorkspaceManager


def _manager_with_two_commit_clone(tmp_path, agent_id="reuse-agent"):
    manager = WorkspaceManager(
        repo_dir=str(tmp_path / "legacy"),
        worktree_base=str(tmp_path),
    )
    manager.init_delivery_repo("main")
    clone_path = manager.create_agent_clone(
        agent_id,
        "backend developer",
        repos=["main"],
        template="code-backend",
    )
    for index in (1, 2):
        filename = f"commit-{index}.txt"
        with open(os.path.join(clone_path, filename), "w") as output:
            output.write(f"{index}\n")
        subprocess.run(
            ["git", "add", filename],
            cwd=clone_path,
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["git", "commit", "-m", f"commit {index}"],
            cwd=clone_path,
            check=True,
            capture_output=True,
            text=True,
        )
    return manager, clone_path


def test_reused_clone_refreshes_authoritative_agent_configuration(
    tmp_path, monkeypatch,
):
    """A >1-commit clone must run the same authoritative finish as new."""
    agent_id = "reuse-agent"
    manager, clone_path = _manager_with_two_commit_clone(tmp_path, agent_id)

    settings_path = os.path.join(
        clone_path, ".claude", "settings.local.json",
    )
    with open(settings_path, "w", encoding="utf-8") as settings_file:
        json.dump({"stale": "unguarded"}, settings_file)
    with open(os.path.join(clone_path, "CLAUDE.md"), "w") as claude_file:
        claude_file.write("stale backend template")

    allowed_path = tmp_path / "repos" / "main.git" / "allowed_agents"
    allowed_path.unlink(missing_ok=True)

    def link_shared_contracts(target_dir):
        contracts_dir = os.path.join(target_dir, ".hivecore", "contracts")
        os.makedirs(contracts_dir, exist_ok=True)
        with open(os.path.join(contracts_dir, "current.contract"), "w") as marker:
            marker.write("linked")

    monkeypatch.setattr(
        WorkspaceManager,
        "_link_shared_contracts",
        staticmethod(link_shared_contracts),
    )
    monkeypatch.setenv("AGENT_SIDECAR_MODE", "true")

    reused_path = manager.create_agent_clone(
        agent_id,
        "frontend developer",
        repos=["main"],
        template="code-frontend",
    )

    assert reused_path == clone_path
    assert manager._agent_repos[agent_id] == ["main"]
    assert manager.get_clone_path(agent_id) == clone_path
    assert allowed_path.read_text().strip() == agent_id
    assert os.path.isfile(
        os.path.join(clone_path, ".hivecore", "contracts", "current.contract"),
    )

    remote = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=clone_path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert remote == "git://localhost:9418/main.git"

    with open(settings_path, encoding="utf-8") as settings_file:
        settings = json.load(settings_file)
    session_start = settings["hooks"]["SessionStart"][0]["hooks"][0][
        "command"
    ]
    pretool_commands = {
        hook["command"]
        for registration in settings["hooks"]["PreToolUse"]
        for hook in registration["hooks"]
    }
    assert f"AGENT_ID={agent_id}" in session_start
    assert "AGENT_ROLE=code-frontend" in session_start
    assert any("shared-readonly-guard.sh" in cmd for cmd in pretool_commands)
    assert any("service-guard.sh" in cmd for cmd in pretool_commands)
    assert any("pretool-image-guard.sh" in cmd for cmd in pretool_commands)
    assert any("contract-check-gate.sh" in cmd for cmd in pretool_commands)
    with open(
        os.path.join(clone_path, "CLAUDE.md"), encoding="utf-8",
    ) as claude_file:
        claude_content = claude_file.read()
    assert "职能模板：**code-frontend**" in claude_content


def test_reused_clone_fails_closed_when_guard_settings_cannot_be_written(
    tmp_path, monkeypatch,
):
    """A settings write failure must prevent registration of a reused clone."""
    agent_id = "reuse-agent"
    manager, clone_path = _manager_with_two_commit_clone(
        tmp_path, agent_id,
    )
    assert manager.get_clone_path(agent_id) == clone_path
    real_open = builtins.open

    def fail_guard_settings(path, mode="r", *args, **kwargs):
        if (
            os.fspath(path).endswith(".claude/settings.local.json")
            and "w" in mode
        ):
            raise OSError("settings volume is read-only")
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fail_guard_settings)

    with pytest.raises(OSError, match="settings volume is read-only"):
        manager.create_agent_clone(
            agent_id,
            "frontend developer",
            repos=["main"],
            template="code-frontend",
        )

    assert os.path.isdir(os.path.join(clone_path, ".git"))
    assert manager.get_clone_path(agent_id) is None


def test_peer_push_explicit_disable_skips_guard_settings_write(
    tmp_path, monkeypatch,
):
    """HIVECORE_PEER_PUSH=0 removes stale generated hook settings."""
    manager, clone_path = _manager_with_two_commit_clone(tmp_path)
    settings_path = os.path.join(
        clone_path, ".claude", "settings.local.json",
    )
    assert os.path.isfile(settings_path)
    real_open = builtins.open

    def fail_guard_settings(path, mode="r", *args, **kwargs):
        if (
            os.fspath(path).endswith(".claude/settings.local.json")
            and "w" in mode
        ):
            raise AssertionError("disabled peer push must not write settings")
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setenv("HIVECORE_PEER_PUSH", "0")
    monkeypatch.setattr(builtins, "open", fail_guard_settings)

    assert manager.create_agent_clone(
        "reuse-agent",
        "frontend developer",
        repos=["main"],
        template="code-frontend",
    ) == clone_path
    assert not os.path.exists(settings_path)
