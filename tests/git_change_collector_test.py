"""Pure-function tests for the in-container git change collector."""
import subprocess

from orchestration._git_change_collector import collect_git_changes, render_round_patch


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _init_repo(tmp_path):
    _git(tmp_path, "init"); _git(tmp_path, "config", "user.email", "a@b.c")
    _git(tmp_path, "config", "user.name", "前端 Agent")
    (tmp_path / "a.txt").write_text("1\n2\n")
    _git(tmp_path, "add", "."); _git(tmp_path, "commit", "-m", "init")
    (tmp_path / "a.txt").write_text("1\n2\n3\n")
    (tmp_path / "b.txt").write_text("new\n")
    _git(tmp_path, "add", "."); _git(tmp_path, "commit", "-m", "change")
    return tmp_path


def test_collect_reports_added_and_modified(tmp_path):
    repo = _init_repo(tmp_path)
    changes = collect_git_changes(str(repo))
    assert changes["b.txt"]["change_type"] == "added"
    assert changes["a.txt"]["additions"] >= 1
    assert changes["a.txt"]["author_agent_name"] == "前端 Agent"


def test_collect_non_git_dir_returns_empty(tmp_path):
    assert collect_git_changes(str(tmp_path)) == {}


def test_render_round_patch_contains_diff(tmp_path):
    repo = _init_repo(tmp_path)
    patch = render_round_patch(str(repo))
    assert "+3" in patch or "b.txt" in patch
