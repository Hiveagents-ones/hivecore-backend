# -*- coding: utf-8 -*-
"""Unit tests for the three plan-efficiency fixes.

Problem 4: additive-only subtasks skip the plan-critique adversarial loop.
Problem 5: planner uses forced tool_use as the primary path (prose fallback).
Problem 6: the plan tool loop injects a submit-now constraint near budget end.
"""
from __future__ import annotations

import asyncio

import pytest

from orchestration.container_orchestrator import (
    _inject_plan_submit_constraint,
    _passed_reqs_file_set,
    _should_run_plan_critique,
    _subtask_file_list,
)
from orchestration import _plan_critique as pc
from orchestration._plan_arbiter import ParseResult


# ── Problem 4: additive-only skip ───────────────────────────────────


def _cfg(snapshot, incremental=True):
    return {
        "_incremental_round": incremental,
        "_passed_reqs_snapshot": snapshot,
    }


def _snap(req_id, file=None, hint_files=None):
    e = {"req_id": req_id, "passed": True, "hints": {}}
    if file:
        e["file"] = file
        e["hints"]["file"] = file
    if hint_files:
        e["hints"]["files"] = hint_files
    return e


def test_passed_reqs_file_set_collects_top_and_hints():
    snap = [
        _snap("r1", file="./src/Foo.tsx"),
        _snap("r2", hint_files=["src/Bar.ts", "src/Baz.ts"]),
        {"req_id": "r3", "hints": {"file": "api/x.py"}},
        "not-a-dict",
    ]
    files = _passed_reqs_file_set(snap)
    assert "src/Foo.tsx" in files  # leading ./ stripped
    assert {"src/Bar.ts", "src/Baz.ts", "api/x.py"} <= files


def test_subtask_file_list_from_metadata_string():
    st = {"metadata": {"files": "src/A.ts, src/B.ts"}}
    assert _subtask_file_list(st) == ["src/A.ts", "src/B.ts"]


def test_subtask_file_list_from_toplevel_list():
    st = {"files": ["src/A.ts", "", "  "]}
    assert _subtask_file_list(st) == ["src/A.ts"]


def test_skip_when_additive_only_disjoint_files():
    cfg = _cfg([_snap("r1", file="src/Existing.tsx")])
    st = {"task_id": "sub-9", "files": ["src/BrandNew.tsx"]}
    assert _should_run_plan_critique(cfg, st) is False


def test_run_when_files_overlap():
    cfg = _cfg([_snap("r1", file="src/Shared.tsx")])
    st = {"task_id": "sub-9", "files": ["src/Shared.tsx"]}
    assert _should_run_plan_critique(cfg, st) is True


def test_run_when_basename_overlap():
    # Same basename in different dir — conservative: don't skip.
    cfg = _cfg([_snap("r1", file="pkgA/util.ts")])
    st = {"task_id": "sub-9", "files": ["pkgB/util.ts"]}
    assert _should_run_plan_critique(cfg, st) is True


def test_conservative_run_when_subtask_has_no_files():
    cfg = _cfg([_snap("r1", file="src/Existing.tsx")])
    st = {"task_id": "sub-9"}  # no files declared
    assert _should_run_plan_critique(cfg, st) is True


def test_conservative_run_when_no_passed_file_anchors():
    cfg = _cfg([{"req_id": "r1", "passed": True, "hints": {}}])
    st = {"task_id": "sub-9", "files": ["src/BrandNew.tsx"]}
    assert _should_run_plan_critique(cfg, st) is True


def test_r1_never_runs_regardless_of_files():
    cfg = _cfg([_snap("r1", file="src/E.tsx")], incremental=False)
    st = {"task_id": "sub-9", "files": ["src/BrandNew.tsx"]}
    assert _should_run_plan_critique(cfg, st) is False


# ── Problem 1: direction-sensitive additive-only skip ───────────────


def test_new_file_overlap_does_not_trigger_loop(tmp_path):
    """Subtask touches a file whose basename overlaps a passed req but
    the file does NOT exist in the worktree → pure addition → skip."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "Existing.tsx").write_text("x")
    cfg = _cfg([_snap("r1", file="src/Existing.tsx")])
    # subtask declares a brand-new file that shares nothing on disk.
    st = {"task_id": "sub-9", "files": ["src/BrandNew.tsx"]}
    assert _should_run_plan_critique(cfg, st, repo_path=str(tmp_path)) is False


def test_modifying_existing_passed_file_triggers_loop(tmp_path):
    """Subtask modifies a passed req's file that EXISTS in the worktree
    → can regress it → run the adversarial loop."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "Shared.tsx").write_text("x")
    cfg = _cfg([_snap("r1", file="src/Shared.tsx")])
    st = {"task_id": "sub-9", "files": ["src/Shared.tsx"]}
    assert _should_run_plan_critique(cfg, st, repo_path=str(tmp_path)) is True


def test_overlap_but_all_new_files_skips(tmp_path):
    """Overlap on basename with a passed file, but every overlapping
    subtask file is absent from the worktree → additive-only → skip."""
    (tmp_path / "pkgA").mkdir()
    (tmp_path / "pkgA" / "util.ts").write_text("x")
    cfg = _cfg([_snap("r1", file="pkgA/util.ts")])
    # same basename, different (nonexistent) path — a new file.
    st = {"task_id": "sub-9", "files": ["pkgB/util.ts"]}
    assert _should_run_plan_critique(cfg, st, repo_path=str(tmp_path)) is False


def test_repo_prefixed_path_resolves_under_workspace_root(tmp_path):
    """Repo-name-prefixed subtask path resolves against the generic
    /workspace-style root via the parent-join fallback → treated as
    existing → run."""
    (tmp_path / "frontend" / "src").mkdir(parents=True)
    (tmp_path / "frontend" / "src" / "App.tsx").write_text("x")
    repo = tmp_path / "frontend"
    cfg = _cfg([_snap("r1", file="frontend/src/App.tsx")])
    st = {"task_id": "sub-9", "files": ["frontend/src/App.tsx"]}
    # repo_path is the specific repo; parent-join finds the prefixed path.
    assert _should_run_plan_critique(cfg, st, repo_path=str(repo)) is True


def test_unresolved_repo_path_is_conservative_run(tmp_path):
    """Path resolution failure (repo dir missing) must keep the current
    behavior: run the loop rather than risk a false skip."""
    cfg = _cfg([_snap("r1", file="src/Shared.tsx")])
    st = {"task_id": "sub-9", "files": ["src/Shared.tsx"]}
    missing = str(tmp_path / "does-not-exist")
    assert _should_run_plan_critique(cfg, st, repo_path=missing) is True
    # None repo_path (default) is likewise conservative.
    assert _should_run_plan_critique(cfg, st, repo_path=None) is True


def test_repo_file_exists_join_strategies(tmp_path):
    from orchestration.container_orchestrator import _repo_file_exists
    (tmp_path / "frontend" / "src").mkdir(parents=True)
    (tmp_path / "frontend" / "src" / "App.tsx").write_text("x")
    repo = str(tmp_path / "frontend")
    # bare repo-relative path
    assert _repo_file_exists("src/App.tsx", repo) is True
    # repo-name-prefixed path via parent join
    assert _repo_file_exists("frontend/src/App.tsx", repo) is True
    # genuinely absent
    assert _repo_file_exists("src/Missing.tsx", repo) is False
    assert _repo_file_exists("", repo) is False
    assert _repo_file_exists("src/App.tsx", "") is False


# ── Problem 5: planner forced tool_use primary ──────────────────────


def _good_plan():
    return {
        "plan": [
            {"step": 1, "action": "edit", "file": "a.ts", "what": "fix x"},
        ],
        "mitigations": {},
        "self_score": {
            "completeness": 8, "break_risk": 2,
            "complexity": 3, "test_coverage": 6,
        },
        "rationale": "ok",
    }


def test_planner_output_gaps_flags_empty_plan():
    missing, empty = pc._planner_output_gaps(
        {"plan": [{"step": 1, "action": "read", "what": "look"}],
         "mitigations": {}},
        set(),
    )
    assert empty is True
    assert missing == []


def test_planner_output_gaps_accepts_actionable():
    missing, empty = pc._planner_output_gaps(_good_plan(), set())
    assert empty is False and missing == []


def test_planner_output_gaps_missing_mitigation():
    missing, empty = pc._planner_output_gaps(
        _good_plan(), {"req-99"},
    )
    assert "req-99" in missing


def test_plan_tool_schema_requires_mitigations():
    tool = pc._make_planner_plan_tool()
    assert tool["name"] == "submit_plan_critique"
    req = tool["input_schema"]["required"]
    assert "mitigations" in req and "plan" in req and "self_score" in req


def test_planner_retry_uses_tool_use_primary(monkeypatch):
    calls = {"tool_use": 0, "invoker": 0}

    async def fake_tool_use(prompt, cli_config):
        calls["tool_use"] += 1
        return ParseResult(ok=True, data=_good_plan())

    async def fake_invoker(prompt):
        calls["invoker"] += 1
        return "should not be called"

    monkeypatch.setattr(pc, "_invoke_planner_tool_use", fake_tool_use)
    r = asyncio.run(pc._invoke_planner_with_retry(
        fake_invoker, "prompt", cli_config={},
    ))
    assert r.ok
    assert calls["tool_use"] == 1
    # prose sidecar invoker never called when tool_use succeeds cleanly.
    assert calls["invoker"] == 0


def test_planner_falls_back_to_prose_on_gapped_tool_use(monkeypatch):
    calls = {"invoker": 0}

    async def fake_tool_use(prompt, cli_config):
        # gapped: read-only plan → empty_plan True
        return ParseResult(ok=True, data={
            "plan": [{"step": 1, "action": "read", "what": "look"}],
            "mitigations": {},
            "self_score": {},
        })

    async def fake_invoker(prompt):
        calls["invoker"] += 1
        return "中文散文 plan"

    async def fake_format(prose, cli_config):
        return ParseResult(ok=True, data=_good_plan())

    monkeypatch.setattr(pc, "_invoke_planner_tool_use", fake_tool_use)
    monkeypatch.setattr(pc, "_format_planner_prose", fake_format)
    r = asyncio.run(pc._invoke_planner_with_retry(
        fake_invoker, "prompt", cli_config={},
    ))
    assert r.ok
    # fell back → prose sidecar invoker was called.
    assert calls["invoker"] >= 1


# ── Problem 6: submit-now constraint injection ──────────────────────


def test_no_injection_before_threshold():
    msgs = [{"role": "user", "content": "hi"}]
    _inject_plan_submit_constraint(msgs, iteration=6)
    assert msgs[-1]["content"] == "hi"


def test_injection_on_string_content():
    msgs = [{"role": "user", "content": "hi"}]
    _inject_plan_submit_constraint(msgs, iteration=7)
    assert "HARD CONSTRAINT" in msgs[-1]["content"]
    assert msgs[-1]["content"].startswith("hi")


def test_injection_on_list_content_appends_text_block():
    msgs = [{
        "role": "user",
        "content": [
            {"type": "tool_result", "tool_use_id": "x", "content": "res"},
        ],
    }]
    _inject_plan_submit_constraint(msgs, iteration=8)
    content = msgs[-1]["content"]
    assert content[-1]["type"] == "text"
    assert "HARD CONSTRAINT" in content[-1]["text"]
    # original tool_result preserved.
    assert content[0]["type"] == "tool_result"


def test_no_injection_when_last_is_assistant():
    msgs = [{"role": "assistant", "content": "thinking"}]
    _inject_plan_submit_constraint(msgs, iteration=9)
    assert msgs[-1]["content"] == "thinking"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
