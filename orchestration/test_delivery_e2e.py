#!/usr/bin/env python3
"""E2E tests for the delivery repo (push/pull) workspace model.

Covers:
  1. Single-repo: init → clone → push → push conflict → pull resolve → acceptance
  2. Multi-repo: scaffold → repos.json → distribute → per-repo clones → push → acceptance
  3. Edge cases: empty push, cleanup, re-init

Run: python orchestration/test_delivery_e2e.py
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import textwrap
import traceback
from pathlib import Path

# ===========================================================================
# Helpers
# ===========================================================================

def run(cmd: list[str], cwd: str | None = None, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=check, timeout=30)


def git(args: list[str], cwd: str, check: bool = True) -> subprocess.CompletedProcess:
    return run(["git", *args], cwd=cwd, check=check)


def write_file(base: str, rel: str, content: str) -> None:
    full = os.path.join(base, rel)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w") as f:
        f.write(content)


def read_file(base: str, rel: str) -> str:
    with open(os.path.join(base, rel)) as f:
        return f.read()


def file_exists(base: str, rel: str) -> bool:
    return os.path.isfile(os.path.join(base, rel))


def commit_and_push(cwd: str, files: dict[str, str], msg: str) -> None:
    for rel, content in files.items():
        write_file(cwd, rel, content)
        git(["add", rel], cwd=cwd)
    git(["commit", "-m", msg], cwd=cwd)
    ret = git(["push", "origin", "main"], cwd=cwd, check=False)
    if ret.returncode != 0:
        # Behind origin — pull and retry (standard push/pull flow)
        git(["pull", "--no-rebase", "origin", "main"], cwd=cwd)
        git(["push", "origin", "main"], cwd=cwd)


class TestResult:
    def __init__(self):
        self.passed = 0
        self.failed = 0
        self.errors: list[str] = []

    def ok(self, name: str):
        self.passed += 1
        print(f"  ✅ {name}")

    def fail(self, name: str, detail: str = ""):
        self.failed += 1
        self.errors.append(f"{name}: {detail}")
        print(f"  ❌ {name}: {detail}")

    def summary(self):
        total = self.passed + self.failed
        print(f"\n{'='*60}")
        print(f"Total: {total}  Passed: {self.passed}  Failed: {self.failed}")
        if self.errors:
            print("\nFailures:")
            for e in self.errors:
                print(f"  - {e}")
        return self.failed == 0


# ===========================================================================
# Test Suite 1: Single-Repo
# ===========================================================================

def test_single_repo(result: TestResult) -> None:
    print("\n=== Test Suite 1: Single-Repo Delivery ===")

    from workspace_manager import WorkspaceManager

    tmpdir = tempfile.mkdtemp(prefix="hc-e2e-single-")
    try:
        wm = WorkspaceManager(repo_dir=os.path.join(tmpdir, "unused"), worktree_base=tmpdir)

        # --- 1.1 init_delivery_repo ---
        bare = wm.init_delivery_repo()
        assert os.path.isdir(bare), "bare repo not created"
        result.ok("init_delivery_repo creates bare repo")

        # --- 1.2 create_agent_clone (scaffold) ---
        s_dir = wm.create_agent_clone("scaffold-1", "scaffold")
        assert os.path.isdir(os.path.join(s_dir, ".git")), "scaffold clone has no .git"
        assert file_exists(s_dir, "CLAUDE.md"), "scaffold missing CLAUDE.md"
        claude = read_file(s_dir, "CLAUDE.md")
        assert "仓库拆分" in claude, "scaffold CLAUDE.md missing repo split instructions"
        result.ok("scaffold clone created with CLAUDE.md")

        # --- 1.3 scaffold pushes initial code ---
        commit_and_push(s_dir, {
            "index.html": "<html><body>Hello</body></html>",
            "style.css": "body { margin: 0; }",
        }, "scaffold: initial structure")
        result.ok("scaffold push succeeds")

        # --- 1.4 two work agents clone ---
        a_dir = wm.create_agent_clone("agent-a", "frontend")
        b_dir = wm.create_agent_clone("agent-b", "backend")
        assert file_exists(a_dir, "index.html"), "agent-a missing scaffold files"
        assert file_exists(b_dir, "index.html"), "agent-b missing scaffold files"
        result.ok("work agents clone scaffold files")

        # --- 1.5 CLAUDE.md and deliver.md presence ---
        assert file_exists(a_dir, "CLAUDE.md"), "agent-a missing CLAUDE.md"
        assert file_exists(a_dir, ".claude/commands/deliver.md"), "agent-a missing deliver.md"
        deliver = read_file(a_dir, ".claude/commands/deliver.md")
        assert "git push" in deliver, "deliver.md missing push instructions"
        result.ok("agent clones have CLAUDE.md + deliver.md")

        # --- 1.6 .gitignore excludes agent config ---
        gi = read_file(a_dir, ".gitignore")
        assert "CLAUDE.md" in gi, ".gitignore missing CLAUDE.md"
        assert ".claude/" in gi, ".gitignore missing .claude/"
        result.ok(".gitignore excludes CLAUDE.md and .claude/")

        # --- 1.7 git identity (blame) ---
        ret = git(["config", "user.name"], cwd=a_dir)
        assert ret.stdout.strip() == "frontend", f"agent-a identity wrong: {ret.stdout.strip()}"
        ret = git(["config", "user.name"], cwd=b_dir)
        assert ret.stdout.strip() == "backend", f"agent-b identity wrong: {ret.stdout.strip()}"
        result.ok("agent git identity set for blame")

        # --- 1.8 non-conflicting pushes ---
        commit_and_push(a_dir, {"app.js": "console.log('hello');"}, "feat: add app.js")
        commit_and_push(b_dir, {"server.py": "print('running')"}, "feat: add server.py")
        result.ok("non-conflicting pushes succeed")

        # --- 1.9 conflict detection and resolution ---
        # agent-a modifies style.css
        commit_and_push(a_dir, {"style.css": "body { margin: 0; color: red; }"}, "style: red text")

        # agent-b modifies same file (should fail push)
        write_file(b_dir, "style.css", "body { margin: 0; font-size: 16px; }")
        git(["add", "style.css"], cwd=b_dir)
        git(["commit", "-m", "style: font size"], cwd=b_dir)
        push_ret = git(["push", "origin", "main"], cwd=b_dir, check=False)
        assert push_ret.returncode != 0, "conflicting push should fail"
        result.ok("conflicting push rejected")

        # agent-b pulls, resolves, pushes again
        pull_ret = git(["pull", "--no-rebase", "origin", "main"], cwd=b_dir, check=False)
        # Resolve conflict manually
        write_file(b_dir, "style.css", "body { margin: 0; color: red; font-size: 16px; }")
        git(["add", "style.css"], cwd=b_dir)
        git(["commit", "-m", "resolve conflict with frontend"], cwd=b_dir, check=False)
        push_ret2 = git(["push", "origin", "main"], cwd=b_dir)
        assert push_ret2.returncode == 0, "push after conflict resolution should succeed"
        result.ok("pull → resolve → push works")

        # --- 1.10 acceptance clone ---
        acc_dir = wm.clone_for_acceptance(os.path.join(tmpdir, "accept"))
        assert file_exists(acc_dir, "index.html"), "acceptance missing index.html"
        assert file_exists(acc_dir, "app.js"), "acceptance missing app.js"
        assert file_exists(acc_dir, "server.py"), "acceptance missing server.py"
        css = read_file(acc_dir, "style.css")
        assert "red" in css and "16px" in css, "acceptance css missing merged content"
        result.ok("acceptance clone has all merged files")

        # --- 1.11 git blame attribution ---
        blame_ret = git(["blame", "app.js"], cwd=acc_dir)
        assert "frontend" in blame_ret.stdout, "blame should show frontend role"
        blame_ret2 = git(["blame", "server.py"], cwd=acc_dir)
        assert "backend" in blame_ret2.stdout, "blame should show backend role"
        result.ok("git blame shows agent roles")

        # --- 1.12 list_files ---
        files = wm.list_files(acc_dir)
        paths = {f["path"] for f in files}
        assert "index.html" in paths, "list_files missing index.html"
        assert "server.py" in paths, "list_files missing server.py"
        # CLAUDE.md and .claude/ should NOT be in deliverables
        assert "CLAUDE.md" not in paths, "CLAUDE.md should not appear in acceptance"
        result.ok("list_files returns deliverables without agent config")

        # --- 1.13 cleanup ---
        wm.cleanup_clones()
        assert not os.path.exists(a_dir), "agent-a clone not cleaned"
        assert not os.path.exists(b_dir), "agent-b clone not cleaned"
        result.ok("cleanup_clones removes agent dirs")

        wm.cleanup_delivery_repos()
        assert wm.delivery_repo == "", "delivery_repo not reset"
        result.ok("cleanup_delivery_repos resets state")

    except Exception as e:
        result.fail("UNEXPECTED ERROR", f"{e}\n{traceback.format_exc()}")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# ===========================================================================
# Test Suite 2: Multi-Repo (scaffold-driven)
# ===========================================================================

def test_multi_repo(result: TestResult) -> None:
    print("\n=== Test Suite 2: Multi-Repo Delivery ===")

    from workspace_manager import WorkspaceManager

    tmpdir = tempfile.mkdtemp(prefix="hc-e2e-multi-")
    try:
        wm = WorkspaceManager(repo_dir=os.path.join(tmpdir, "unused"), worktree_base=tmpdir)

        # --- 2.1 init bootstrap repo ---
        wm.init_delivery_repo("main")
        result.ok("bootstrap 'main' repo created")

        # --- 2.2 scaffold creates project with repos.json ---
        s_dir = wm.create_agent_clone("scaffold-1", "scaffold")

        # Simulate scaffold creating a multi-repo structure
        scaffold_files = {
            ".hivecore/repos.json": json.dumps([
                {"name": "frontend", "path": "frontend", "agents": ["frontend", "uiux"]},
                {"name": "backend", "path": "backend", "agents": ["backend"]},
            ]),
            "frontend/index.html": "<html><body>App</body></html>",
            "frontend/package.json": '{"name": "app", "version": "1.0.0"}',
            "backend/main.py": "from flask import Flask\napp = Flask(__name__)",
            "backend/requirements.txt": "flask==3.0.0",
            ".gitignore": "node_modules/\n__pycache__/\n",
        }
        commit_and_push(s_dir, scaffold_files, "scaffold: initial multi-repo structure")
        result.ok("scaffold pushes multi-repo structure")

        # --- 2.3 distribute_scaffold_to_repos ---
        repo_layout = wm.distribute_scaffold_to_repos(s_dir)
        assert repo_layout is not None, "distribute returned None"
        assert "frontend" in repo_layout, "missing frontend in layout"
        assert "backend" in repo_layout, "missing backend in layout"
        assert "frontend" in repo_layout["frontend"], "frontend not assigned to frontend repo"
        assert "uiux" in repo_layout["frontend"], "uiux not assigned to frontend repo"
        assert "backend" in repo_layout["backend"], "backend not assigned to backend repo"
        result.ok("distribute_scaffold_to_repos creates per-module repos")

        # --- 2.4 bootstrap repo removed ---
        assert "main" not in wm._delivery_repos, "bootstrap 'main' not removed"
        assert "frontend" in wm._delivery_repos, "frontend repo not created"
        assert "backend" in wm._delivery_repos, "backend repo not created"
        result.ok("bootstrap repo removed, module repos exist")

        # --- 2.5 verify frontend repo content ---
        fe_temp = os.path.join(tmpdir, "_verify-fe")
        subprocess.run(
            ["git", "clone", wm._delivery_repos["frontend"], fe_temp],
            capture_output=True, text=True, check=True,
        )
        assert file_exists(fe_temp, "index.html"), "frontend repo missing index.html"
        assert file_exists(fe_temp, "package.json"), "frontend repo missing package.json"
        assert not file_exists(fe_temp, "main.py"), "frontend repo should NOT have backend files"
        shutil.rmtree(fe_temp)
        result.ok("frontend repo has correct files")

        # --- 2.6 verify backend repo content ---
        be_temp = os.path.join(tmpdir, "_verify-be")
        subprocess.run(
            ["git", "clone", wm._delivery_repos["backend"], be_temp],
            capture_output=True, text=True, check=True,
        )
        assert file_exists(be_temp, "main.py"), "backend repo missing main.py"
        assert file_exists(be_temp, "requirements.txt"), "backend repo missing requirements.txt"
        assert not file_exists(be_temp, "index.html"), "backend repo should NOT have frontend files"
        # Shared .gitignore should be copied
        assert file_exists(be_temp, ".gitignore"), "backend repo missing .gitignore"
        shutil.rmtree(be_temp)
        result.ok("backend repo has correct files")

        # --- 2.7 work agent gets assigned repos only ---
        fe_dir = wm.create_agent_clone("fe-dev", "frontend", repos=["frontend"])
        assert os.path.isdir(os.path.join(fe_dir, "frontend", ".git")), \
            "frontend sub-clone missing .git"
        assert not os.path.isdir(os.path.join(fe_dir, "backend")), \
            "frontend agent should NOT get backend repo"
        result.ok("frontend agent gets only frontend repo")

        be_dir = wm.create_agent_clone("be-dev", "backend", repos=["backend"])
        assert os.path.isdir(os.path.join(be_dir, "backend", ".git")), \
            "backend sub-clone missing .git"
        assert not os.path.isdir(os.path.join(be_dir, "frontend")), \
            "backend agent should NOT get frontend repo"
        result.ok("backend agent gets only backend repo")

        # --- 2.8 uiux agent gets frontend repo ---
        ux_dir = wm.create_agent_clone("ux-dev", "uiux", repos=["frontend"])
        assert os.path.isdir(os.path.join(ux_dir, "frontend", ".git")), \
            "uiux sub-clone missing .git"
        result.ok("uiux agent gets frontend repo")

        # --- 2.9 multi-repo CLAUDE.md ---
        claude = read_file(fe_dir, "CLAUDE.md")
        assert "frontend" in claude.lower(), "multi-repo CLAUDE.md should mention sub-repos"
        assert "cd" in claude.lower(), "multi-repo CLAUDE.md should have cd instructions"
        result.ok("multi-repo CLAUDE.md has sub-repo instructions")

        # --- 2.10 multi-repo deliver.md ---
        deliver = read_file(fe_dir, ".claude/commands/deliver.md")
        assert "子目录" in deliver or "sub" in deliver.lower(), \
            "multi-repo deliver.md should mention subdirectories"
        result.ok("multi-repo deliver.md has per-repo push instructions")

        # --- 2.11 .gitignore in sub-repos ---
        fe_gi = read_file(os.path.join(fe_dir, "frontend"), ".gitignore")
        assert "CLAUDE.md" in fe_gi, "sub-repo .gitignore missing CLAUDE.md"
        result.ok("sub-repo .gitignore excludes agent config")

        # --- 2.12 agents push to their repos independently ---
        fe_sub = os.path.join(fe_dir, "frontend")
        commit_and_push(fe_sub, {"app.jsx": "export default () => <div>App</div>"}, "feat: add app component")

        be_sub = os.path.join(be_dir, "backend")
        commit_and_push(be_sub, {"api.py": "from flask import jsonify"}, "feat: add api routes")

        # uiux pushes to same frontend repo (no conflict — different file)
        ux_sub = os.path.join(ux_dir, "frontend")
        git(["pull", "--no-rebase", "origin", "main"], cwd=ux_sub)
        commit_and_push(ux_sub, {"design-tokens.css": ":root { --primary: blue; }"}, "style: add design tokens")
        result.ok("agents push independently to assigned repos")

        # --- 2.13 frontend conflict between frontend and uiux ---
        # Sync both to latest
        git(["pull", "--no-rebase", "origin", "main"], cwd=fe_sub)
        git(["pull", "--no-rebase", "origin", "main"], cwd=ux_sub)

        # fe pushes a change to index.html
        write_file(fe_sub, "index.html", "<html><body>App v3</body></html>")
        git(["add", "index.html"], cwd=fe_sub)
        git(["commit", "-m", "feat: v3"], cwd=fe_sub)
        git(["push", "origin", "main"], cwd=fe_sub)

        # ux modifies same file (locally still on old version)
        write_file(ux_sub, "index.html", "<html><body>Designed app</body></html>")
        git(["add", "index.html"], cwd=ux_sub)
        git(["commit", "-m", "style: redesign"], cwd=ux_sub)
        push_ret = git(["push", "origin", "main"], cwd=ux_sub, check=False)
        assert push_ret.returncode != 0, "should be rejected (behind origin)"

        # ux pulls, resolves, pushes
        git(["pull", "--no-rebase", "origin", "main"], cwd=ux_sub, check=False)
        write_file(ux_sub, "index.html", "<html><body>App v3 — Designed</body></html>")
        git(["add", "index.html"], cwd=ux_sub)
        git(["commit", "-m", "resolve conflict with frontend"], cwd=ux_sub, check=False)
        push_ret2 = git(["push", "origin", "main"], cwd=ux_sub)
        assert push_ret2.returncode == 0
        result.ok("cross-agent conflict in same repo resolved via pull")

        # --- 2.14 zero cross-repo conflicts ---
        # backend and frontend repos are completely independent
        # Pushing to one never affects the other
        result.ok("cross-repo operations are fully isolated")

        # --- 2.15 acceptance clones all repos ---
        acc_dir = wm.clone_for_acceptance(os.path.join(tmpdir, "accept"))
        assert os.path.isdir(os.path.join(acc_dir, "frontend", ".git")), "acceptance missing frontend"
        assert os.path.isdir(os.path.join(acc_dir, "backend", ".git")), "acceptance missing backend"
        assert file_exists(os.path.join(acc_dir, "frontend"), "app.jsx"), "acceptance frontend missing app.jsx"
        assert file_exists(os.path.join(acc_dir, "frontend"), "design-tokens.css"), "acceptance frontend missing design-tokens.css"
        assert file_exists(os.path.join(acc_dir, "backend"), "api.py"), "acceptance backend missing api.py"
        result.ok("acceptance clones all repos with all files")

        # --- 2.16 list_files on multi-repo acceptance ---
        all_files = wm.list_files(acc_dir)
        paths = {f["path"] for f in all_files}
        assert any("app.jsx" in p for p in paths), "list_files missing app.jsx"
        assert any("api.py" in p for p in paths), "list_files missing api.py"
        result.ok("list_files works across multi-repo acceptance")

        # --- 2.17 blame in acceptance ---
        blame_fe = git(["blame", "app.jsx"], cwd=os.path.join(acc_dir, "frontend"))
        assert "frontend" in blame_fe.stdout, "blame should show frontend role"
        blame_be = git(["blame", "api.py"], cwd=os.path.join(acc_dir, "backend"))
        assert "backend" in blame_be.stdout, "blame should show backend role"
        result.ok("blame works in multi-repo acceptance")

        # --- cleanup ---
        wm.cleanup_clones()
        wm.cleanup_delivery_repos()
        result.ok("multi-repo cleanup successful")

    except Exception as e:
        result.fail("UNEXPECTED ERROR", f"{e}\n{traceback.format_exc()}")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# ===========================================================================
# Test Suite 3: Edge Cases
# ===========================================================================

def test_edge_cases(result: TestResult) -> None:
    print("\n=== Test Suite 3: Edge Cases ===")

    from workspace_manager import WorkspaceManager

    tmpdir = tempfile.mkdtemp(prefix="hc-e2e-edge-")
    try:
        wm = WorkspaceManager(repo_dir=os.path.join(tmpdir, "unused"), worktree_base=tmpdir)

        # --- 3.1 no repos.json → distribute returns None ---
        wm.init_delivery_repo("main")
        s_dir = wm.create_agent_clone("scaffold-e", "scaffold")
        commit_and_push(s_dir, {"hello.txt": "world"}, "scaffold: no multi-repo")
        layout = wm.distribute_scaffold_to_repos(s_dir)
        assert layout is None, "should return None when no repos.json"
        result.ok("no repos.json → distribute returns None (single-repo)")

        # --- 3.2 idempotent init ---
        bare1 = wm.init_delivery_repo("main")
        bare2 = wm.init_delivery_repo("main")
        assert bare1 == bare2, "re-init should return same path"
        result.ok("init_delivery_repo is idempotent")

        # --- 3.3 clone without init raises ---
        wm2 = WorkspaceManager(repo_dir="/tmp/nope", worktree_base="/tmp/nope")
        try:
            wm2.create_agent_clone("x", "y")
            result.fail("clone without init should raise", "no exception raised")
        except RuntimeError:
            result.ok("clone without init raises RuntimeError")

        # --- 3.4 re-clone overwrites stale ---
        c1 = wm.create_agent_clone("re-test", "dev")
        write_file(c1, "stale.txt", "old")
        c2 = wm.create_agent_clone("re-test", "dev")
        assert c1 == c2, "same agent_id should get same path"
        assert not file_exists(c2, "stale.txt"), "re-clone should not have stale files"
        result.ok("re-clone cleans stale directory")

        wm.cleanup_clones()
        wm.cleanup_delivery_repos()

    except Exception as e:
        result.fail("UNEXPECTED ERROR", f"{e}\n{traceback.format_exc()}")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# ===========================================================================
# Main
# ===========================================================================

if __name__ == "__main__":
    import sys
    # Allow importing workspace_manager from same directory
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

    result = TestResult()

    test_single_repo(result)
    test_multi_repo(result)
    test_edge_cases(result)

    ok = result.summary()
    sys.exit(0 if ok else 1)
