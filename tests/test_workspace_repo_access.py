"""Tests for pre-receive hook robustness against email format variation.

Regression: pre-receive hook used `sed s/@hivecore//` which doesn't
strip @localhost suffix. Combined with case-sensitive grep, agents
committing with `agent-X@localhost` were rejected even when
allowed_agents had `Agent-X` (capital A).
"""
import os
import subprocess
import tempfile


def test_pre_receive_strips_localhost_suffix():
    """Email like agent-X@localhost should match allowed entry agent-X.

    Also verifies case-insensitive match for capital-A emails and
    rejection for unknown agents.
    """
    hook_script = """#!/bin/sh
ALLOWED="{allowed}"
[ ! -f "$ALLOWED" ] && exit 0
EMAIL="{email}"
AGENT=$(echo "$EMAIL" | sed -E "s/@.*$//" | tr '[:upper:]' '[:lower:]')
if ! grep -qFi "$AGENT" "$ALLOWED" 2>/dev/null; then
  echo "REJECTED: $AGENT not authorized"
  exit 1
fi
exit 0
"""

    with tempfile.TemporaryDirectory() as tmpdir:
        allowed_path = os.path.join(tmpdir, "allowed_agents")
        with open(allowed_path, "w") as f:
            f.write("agent-323-1-2cc959\n")

        # Test 1: @localhost email matches lowercase entry
        s = hook_script.format(
            allowed=allowed_path, email="agent-323-1-2cc959@localhost",
        )
        r = subprocess.run(
            ["sh", "-c", s], capture_output=True, text=True,
        )
        assert r.returncode == 0, (
            f"localhost email rejected: {r.stdout} {r.stderr}"
        )

        # Test 2: capital-A email matches lowercase entry (case insensitive)
        s = hook_script.format(
            allowed=allowed_path, email="Agent-323-1-2cc959@hivecore",
        )
        r = subprocess.run(
            ["sh", "-c", s], capture_output=True, text=True,
        )
        assert r.returncode == 0, (
            f"capital-A email rejected: {r.stdout} {r.stderr}"
        )

        # Test 3: unknown agent rejected
        s = hook_script.format(
            allowed=allowed_path, email="hacker@evil.com",
        )
        r = subprocess.run(
            ["sh", "-c", s], capture_output=True, text=True,
        )
        assert r.returncode == 1, "hacker should be rejected"


def test_install_repo_access_hook_writes_permissive_logic():
    """The actual installed hook script should contain the permissive
    AGENT extraction (any @suffix, lowercase) — regression guard."""
    from orchestration.workspace_manager import WorkspaceManager
    wm = WorkspaceManager.__new__(WorkspaceManager)
    with tempfile.TemporaryDirectory() as tmpdir:
        wm._install_repo_access_hook(tmpdir)
        hook_path = os.path.join(tmpdir, "hooks", "pre-receive")
        assert os.path.exists(hook_path)
        with open(hook_path) as f:
            content = f.read()
        # Must use permissive @-suffix strip (any TLD, not just @hivecore)
        # Look for sed with @.* pattern (or sed -E)
        assert "@.*" in content or '@[^"]*' in content, (
            f"Hook lacks permissive @-suffix strip: {content}"
        )
        # Must use case-insensitive grep
        assert "grep -qFi" in content or "grep -qf -i" in content, (
            f"Hook lacks case-insensitive grep: {content}"
        )
        # Must NOT use the buggy sed "s/@hivecore//" alone
        # (it can be PART of permissive logic but not the only stripping)
        assert (
            'sed "s/@hivecore//"' not in content or '@.*' in content
        )


def test_update_repo_access_writes_lowercase():
    """_update_repo_access should write agent_id in lowercase to
    allowed_agents (defense in depth, even though hook is now
    case-insensitive)."""
    from orchestration.workspace_manager import WorkspaceManager
    wm = WorkspaceManager.__new__(WorkspaceManager)
    with tempfile.TemporaryDirectory() as tmpdir:
        wm._delivery_repos = {"frontend": tmpdir}
        wm._update_repo_access("frontend", "Agent-X-CapsHash")
        allowed_path = os.path.join(tmpdir, "allowed_agents")
        assert os.path.exists(allowed_path)
        with open(allowed_path) as f:
            content = f.read().strip()
        assert content == "agent-x-capshash", f"got: {content!r}"


def test_delivery_repo_rejects_force_push_over_newer_main():
    """One agent cannot erase another agent's accepted main commit."""
    from orchestration.workspace_manager import WorkspaceManager

    with tempfile.TemporaryDirectory() as tmpdir:
        manager = WorkspaceManager(
            repo_dir=os.path.join(tmpdir, "legacy"),
            worktree_base=tmpdir,
        )
        bare = manager.init_delivery_repo("frontend")
        clone_a = os.path.join(tmpdir, "clone-a")
        clone_b = os.path.join(tmpdir, "clone-b")

        subprocess.run(
            ["git", "clone", bare, clone_a],
            capture_output=True,
            text=True,
            check=True,
        )
        subprocess.run(["git", "checkout", "-b", "main"], cwd=clone_a, check=True)
        subprocess.run(["git", "config", "user.name", "Agent A"], cwd=clone_a, check=True)
        subprocess.run(["git", "config", "user.email", "agent-a@hivecore"], cwd=clone_a, check=True)
        with open(os.path.join(clone_a, "app.txt"), "w") as output:
            output.write("base\n")
        subprocess.run(["git", "add", "app.txt"], cwd=clone_a, check=True)
        subprocess.run(["git", "commit", "-m", "base"], cwd=clone_a, check=True)
        subprocess.run(["git", "push", "origin", "main"], cwd=clone_a, check=True)

        subprocess.run(
            ["git", "clone", bare, clone_b],
            capture_output=True,
            text=True,
            check=True,
        )
        subprocess.run(["git", "config", "user.name", "Agent B"], cwd=clone_b, check=True)
        subprocess.run(["git", "config", "user.email", "agent-b@hivecore"], cwd=clone_b, check=True)

        with open(os.path.join(clone_a, "app.txt"), "w") as output:
            output.write("newer-a\n")
        subprocess.run(["git", "commit", "-am", "newer a"], cwd=clone_a, check=True)
        subprocess.run(["git", "push", "origin", "main"], cwd=clone_a, check=True)

        with open(os.path.join(clone_b, "app.txt"), "w") as output:
            output.write("stale-b\n")
        subprocess.run(["git", "commit", "-am", "stale b"], cwd=clone_b, check=True)
        forced = subprocess.run(
            ["git", "push", "--force", "origin", "main"],
            cwd=clone_b,
            capture_output=True,
            text=True,
        )

        assert forced.returncode != 0


def test_ensure_all_pushed_fails_closed_on_content_conflict():
    """Fallback delivery must not silently choose one agent's content."""
    from orchestration.workspace_manager import WorkspaceManager

    with tempfile.TemporaryDirectory() as tmpdir:
        manager = WorkspaceManager(
            repo_dir=os.path.join(tmpdir, "legacy"),
            worktree_base=tmpdir,
        )
        manager.init_delivery_repo("frontend")
        clone_a = manager.create_agent_clone(
            "agent-a", "frontend", repos=["frontend"],
        )

        with open(os.path.join(clone_a, "app.txt"), "w") as output:
            output.write("base\n")
        subprocess.run(["git", "add", "app.txt"], cwd=clone_a, check=True)
        subprocess.run(["git", "commit", "-m", "base"], cwd=clone_a, check=True)
        subprocess.run(["git", "push", "origin", "main"], cwd=clone_a, check=True)

        clone_b = manager.create_agent_clone(
            "agent-b", "frontend", repos=["frontend"],
        )
        with open(os.path.join(clone_a, "app.txt"), "w") as output:
            output.write("newer-a\n")
        subprocess.run(["git", "commit", "-am", "newer a"], cwd=clone_a, check=True)
        subprocess.run(["git", "push", "origin", "main"], cwd=clone_a, check=True)

        with open(os.path.join(clone_b, "app.txt"), "w") as output:
            output.write("stale-b\n")
        subprocess.run(["git", "commit", "-am", "stale b"], cwd=clone_b, check=True)

        assert manager.ensure_all_pushed() is False

        accepted = os.path.join(tmpdir, "accepted")
        subprocess.run(
            ["git", "clone", manager.delivery_repo, accepted],
            capture_output=True,
            text=True,
            check=True,
        )
        with open(os.path.join(accepted, "app.txt")) as current:
            assert current.read() == "newer-a\n"
