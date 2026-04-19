# -*- coding: utf-8 -*-
"""v103 #2: tech stack locked after R1; R2+ Consensus honors it."""
import json
import os
import tempfile


def test_write_tech_stack_lock_captures_frameworks():
    from orchestration.container_orchestrator import _write_tech_stack_lock
    with tempfile.TemporaryDirectory() as shared_dir:
        repos = [
            {"name": "backend", "framework": "Express", "port": 8000},
            {"name": "frontend", "framework": "Vite", "port": 3000},
        ]
        _write_tech_stack_lock(shared_dir, repos, round_num=1)
        lock_path = os.path.join(shared_dir, "tech_stack.lock")
        assert os.path.exists(lock_path)
        with open(lock_path, encoding="utf-8") as f:
            data = json.load(f)
        assert set(data["frameworks"]) == {"Express", "Vite"}
        assert data["round_locked"] == 1
        assert "locked_at" in data


def test_read_tech_stack_lock_when_missing_returns_none():
    from orchestration.container_orchestrator import _read_tech_stack_lock
    with tempfile.TemporaryDirectory() as shared_dir:
        assert _read_tech_stack_lock(shared_dir) is None


def test_read_tech_stack_lock_when_present_returns_dict():
    from orchestration.container_orchestrator import (
        _read_tech_stack_lock, _write_tech_stack_lock,
    )
    with tempfile.TemporaryDirectory() as shared_dir:
        _write_tech_stack_lock(
            shared_dir,
            [{"name": "be", "framework": "Django", "port": 8000}],
            round_num=1,
        )
        data = _read_tech_stack_lock(shared_dir)
        assert data is not None
        assert data["frameworks"] == ["Django"]


def test_tech_stack_lock_round_num_is_persisted_from_first_write():
    """
    Second write MUST NOT overwrite frameworks / round_locked.
    Only timestamp refreshes.  Semantics: first-round wins.
    """
    from orchestration.container_orchestrator import (
        _read_tech_stack_lock, _write_tech_stack_lock,
    )
    with tempfile.TemporaryDirectory() as shared_dir:
        _write_tech_stack_lock(
            shared_dir,
            [{"name": "be", "framework": "Django"}],
            round_num=1,
        )
        _write_tech_stack_lock(
            shared_dir,
            [{"name": "be", "framework": "Rails"}],  # LLM tried to flip
            round_num=2,
        )
        data = _read_tech_stack_lock(shared_dir)
        assert data["frameworks"] == ["Django"]
        assert data["round_locked"] == 1


def test_consensus_prompt_includes_lock_when_present():
    from orchestration.container_orchestrator import (
        _compose_stack_lock_prompt,
    )
    with tempfile.TemporaryDirectory() as shared_dir:
        lock_path = os.path.join(shared_dir, "tech_stack.lock")
        with open(lock_path, "w", encoding="utf-8") as f:
            json.dump({
                "frameworks": ["Express", "Vite"],
                "round_locked": 1,
                "locked_at": "2026-04-19T00:00:00",
            }, f)
        prompt = _compose_stack_lock_prompt(shared_dir)
        assert "Express" in prompt
        assert "Vite" in prompt
        assert "Round 1" in prompt or "round 1" in prompt.lower()
        # Must mark as hard constraint
        assert "must" in prompt.lower() or "不得" in prompt


def test_consensus_prompt_empty_when_no_lock():
    from orchestration.container_orchestrator import (
        _compose_stack_lock_prompt,
    )
    with tempfile.TemporaryDirectory() as shared_dir:
        assert _compose_stack_lock_prompt(shared_dir) == ""


def test_empty_shared_dir_no_crash():
    """Passing empty string / None for shared_dir must not crash."""
    from orchestration.container_orchestrator import (
        _read_tech_stack_lock, _compose_stack_lock_prompt,
        _write_tech_stack_lock,
    )
    assert _read_tech_stack_lock("") is None
    assert _read_tech_stack_lock(None) is None
    assert _compose_stack_lock_prompt("") == ""
    # Write should silently no-op, not raise
    _write_tech_stack_lock("", [{"framework": "X"}], round_num=1)


def test_write_skips_repos_with_empty_framework():
    from orchestration.container_orchestrator import (
        _read_tech_stack_lock, _write_tech_stack_lock,
    )
    with tempfile.TemporaryDirectory() as shared_dir:
        repos = [
            {"name": "a", "framework": "Express"},
            {"name": "b", "framework": ""},
            {"name": "c"},  # no framework key
            {"name": "d", "framework": "Vite"},
        ]
        _write_tech_stack_lock(shared_dir, repos, round_num=1)
        data = _read_tech_stack_lock(shared_dir)
        assert data["frameworks"] == ["Express", "Vite"]
