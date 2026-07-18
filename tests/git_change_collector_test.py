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


def test_pure_deletion_lines_not_marked_deleted(tmp_path):
    """Finding 1: a commit that only removes lines (file still present
    in HEAD) must not be classified as change_type='deleted'."""
    repo = tmp_path
    _git(repo, "init")
    _git(repo, "config", "user.email", "a@b.c")
    _git(repo, "config", "user.name", "Agent")
    (repo / "c.txt").write_text("1\n2\n3\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    (repo / "c.txt").write_text("1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "remove lines only")

    changes = collect_git_changes(str(repo))
    assert changes["c.txt"]["change_type"] != "deleted"
    assert (repo / "c.txt").exists()


def test_actually_deleted_file_marked_deleted(tmp_path):
    """A file removed from HEAD should be reported as deleted."""
    repo = _init_repo(tmp_path)
    _git(repo, "rm", "a.txt")
    _git(repo, "commit", "-m", "remove a.txt")

    changes = collect_git_changes(str(repo))
    assert changes["a.txt"]["change_type"] == "deleted"


def test_rename_reports_new_path_no_garbage_key(tmp_path):
    """Finding 2: renamed files must be attributed to the resolved new
    path, not a raw '{old => new}' or 'old => new' string."""
    repo = _init_repo(tmp_path)
    _git(repo, "mv", "a.txt", "c.txt")
    _git(repo, "commit", "-m", "rename a to c")

    changes = collect_git_changes(str(repo))
    for key in changes:
        assert " => " not in key
        assert "{" not in key and "}" not in key
    assert "c.txt" in changes
    assert changes["c.txt"]["change_type"] != "deleted"


def test_patch_truncation_is_byte_accurate_for_multibyte_content(tmp_path):
    """Finding 3: truncation must cap encoded UTF-8 bytes, not chars."""
    repo = tmp_path
    _git(repo, "init")
    _git(repo, "config", "user.email", "a@b.c")
    _git(repo, "config", "user.name", "Agent")
    # Multi-byte (3-byte-per-char) CJK content so char-count truncation
    # would blow past a byte limit.
    (repo / "cjk.txt").write_text("测" * 2000, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add cjk content")

    max_bytes = 500
    patch = render_round_patch(str(repo), max_bytes=max_bytes)
    assert len(patch.encode("utf-8")) <= max_bytes
