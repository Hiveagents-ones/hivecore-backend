# -*- coding: utf-8 -*-
"""Workspace Manager — git repo + worktree lifecycle for multi-agent execution.

Manages a shared git repository where each agent works on its own branch
via ``git worktree``. After all agents finish, branches are merged into
main using octopus merge.

Typical lifecycle::

    wm = WorkspaceManager("/workspace/repo")
    wm.init_repo()

    # Scaffold works directly on main
    scaffold_dir = wm.repo_dir  # /workspace/repo

    # After scaffold commits, create worktrees for parallel agents
    wm.create_worktree("backend")   # /workspace/wt-backend
    wm.create_worktree("frontend")  # /workspace/wt-frontend

    # After agents commit on their branches
    result = wm.merge_all()  # octopus merge into main

    files = wm.list_merged_files()
    wm.cleanup()
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass
class MergeResult:
    """Result of merging agent branches into main.

    Attributes:
        success: Whether the merge completed without fatal errors.
        merged_branches: Branches that were successfully merged.
        conflict_branches: Branches that had merge conflicts.
        conflict_files: Files with conflicts (across all branches).
        merge_log: Raw git merge output for debugging.
    """

    success: bool = False
    merged_branches: list[str] = field(default_factory=list)
    conflict_branches: list[str] = field(default_factory=list)
    conflict_files: list[str] = field(default_factory=list)
    merge_log: str = ""


@dataclass
class ConflictInfo:
    """Detailed information about a merge conflict.

    Attributes:
        branch: The branch being merged that caused the conflict.
        agent_id: The agent that owns the conflicting branch.
        files: List of conflicting file paths.
        file_contents: Dict mapping file path -> content with conflict markers.
    """

    branch: str = ""
    agent_id: str = ""
    files: list[str] = field(default_factory=list)
    file_contents: dict[str, str] = field(default_factory=dict)


class WorkspaceManager:
    """Manage a git repository with worktrees for parallel agent execution.

    Each agent gets its own worktree (branch) so they can write files
    concurrently without locks or conflicts during execution. After all
    agents complete, their branches are merged back into main.

    Args:
        repo_dir: Path to the main git repository.
        worktree_base: Parent directory for worktree checkouts.
            Defaults to sibling of repo_dir (e.g. /workspace/wt-*).
    """

    def __init__(
        self,
        repo_dir: str = "/workspace/repo",
        worktree_base: str | None = None,
    ) -> None:
        self.repo_dir = repo_dir
        self.worktree_base = worktree_base or str(
            Path(repo_dir).parent
        )
        self._worktrees: dict[str, str] = {}  # agent_id -> worktree path
        self._branches: dict[str, str] = {}   # agent_id -> branch name

    # ------------------------------------------------------------------
    # Repository initialisation
    # ------------------------------------------------------------------

    def init_repo(self) -> None:
        """Initialise a fresh git repository with an empty initial commit.

        Safe to call multiple times — skips if .git already exists.
        """
        os.makedirs(self.repo_dir, exist_ok=True)

        if os.path.isdir(os.path.join(self.repo_dir, ".git")):
            logger.info("Git repo already exists at %s", self.repo_dir)
            return

        self._run_git("init")
        self._run_git("config", "user.email", "agent@hivecore.local")
        self._run_git("config", "user.name", "HiveCore Agent")

        # Create initial empty commit so branches can diverge
        self._run_git("commit", "--allow-empty", "-m", "initial commit")

        logger.info("Initialised git repo at %s", self.repo_dir)

    # ------------------------------------------------------------------
    # Worktree management
    # ------------------------------------------------------------------

    def create_worktree(self, agent_id: str) -> str:
        """Create a git worktree for an agent on a new branch.

        The branch is created from the current HEAD of main, so it
        includes any files committed by the scaffold agent.

        Args:
            agent_id: Unique identifier for the agent (e.g. "backend").

        Returns:
            Absolute path to the worktree directory.

        Raises:
            RuntimeError: If worktree creation fails.
        """
        branch = f"agent/{agent_id}"
        wt_path = os.path.join(self.worktree_base, f"wt-{agent_id}")

        # Clean up stale worktree if it exists
        if os.path.exists(wt_path):
            self._remove_worktree(wt_path)

        # Remove stale branch if it exists
        self._run_git("branch", "-D", branch, check=False)

        # Create worktree with new branch from HEAD
        self._run_git("worktree", "add", "-b", branch, wt_path)

        self._worktrees[agent_id] = wt_path
        self._branches[agent_id] = branch

        logger.info(
            "Created worktree for %s: %s (branch: %s)",
            agent_id, wt_path, branch,
        )
        return wt_path

    def get_worktree_path(self, agent_id: str) -> str | None:
        """Get the worktree path for an agent.

        Args:
            agent_id: Agent identifier.

        Returns:
            Worktree path, or None if not created.
        """
        return self._worktrees.get(agent_id)

    # ------------------------------------------------------------------
    # Merging
    # ------------------------------------------------------------------

    def get_branches(self) -> list[str]:
        """Return all agent branch names."""
        return list(self._branches.values())

    def get_agent_for_branch(self, branch: str) -> str:
        """Find the agent_id that owns a branch."""
        for aid, b in self._branches.items():
            if b == branch:
                return aid
        return branch.replace("agent/", "")

    def checkout_main(self) -> None:
        """Ensure HEAD is on the main branch."""
        self._run_git("checkout", "main")

    def merge_all(self) -> MergeResult:
        """Merge all agent branches into main.

        Attempts octopus merge first (all branches at once). If that
        fails, falls back to sequential merges. Conflicts are NOT
        auto-resolved here — the caller (ContainerOrchestrator) handles
        conflict resolution via the Merge Agent.

        Returns:
            MergeResult with details of the merge outcome.
        """
        result = MergeResult()
        branches = list(self._branches.values())

        if not branches:
            logger.warning("No agent branches to merge")
            result.success = True
            return result

        self.checkout_main()

        # Try octopus merge (all at once)
        if len(branches) == 1:
            ret = self._run_git(
                "merge", branches[0],
                "-m", "Merge agent branch",
                check=False,
            )
        else:
            ret = self._run_git(
                "merge", *branches,
                "-m", "Octopus merge: all agent branches",
                check=False,
            )

        if ret.returncode == 0:
            result.success = True
            result.merged_branches = branches
            result.merge_log = ret.stdout
            logger.info(
                "Octopus merge succeeded: %d branches", len(branches)
            )
            return result

        # Octopus failed — abort (caller will handle sequential)
        logger.warning(
            "Octopus merge failed, falling back to sequential merge"
        )
        self.abort_merge()
        return result

    def merge_branch(self, branch: str) -> tuple[bool, list[str]]:
        """Merge a single branch into the current HEAD (main).

        Does NOT auto-resolve conflicts. If conflicts occur, the
        working tree is left in "merging" state for the caller to
        resolve (via Merge Agent or agent fix).

        Args:
            branch: Branch name to merge.

        Returns:
            Tuple of (success, conflict_files).
        """
        ret = self._run_git(
            "merge", branch,
            "-m", f"Merge {branch}",
            check=False,
        )
        if ret.returncode == 0:
            return True, []

        conflicts = self._get_conflict_files()
        logger.info(
            "Merge conflict: %s → %d files", branch, len(conflicts)
        )
        return False, conflicts

    def get_conflict_details(self, branch: str) -> ConflictInfo:
        """Get detailed conflict information including file contents.

        Must be called while the repo is in a merge-conflict state
        (after a failed ``merge_branch`` call, before ``abort_merge``).

        Args:
            branch: The branch being merged.

        Returns:
            ConflictInfo with file paths and contents with markers.
        """
        files = self._get_conflict_files()
        file_contents: dict[str, str] = {}
        for fpath in files:
            full = os.path.join(self.repo_dir, fpath)
            try:
                with open(full, encoding="utf-8", errors="replace") as f:
                    file_contents[fpath] = f.read()
            except OSError:
                pass

        return ConflictInfo(
            branch=branch,
            agent_id=self.get_agent_for_branch(branch),
            files=files,
            file_contents=file_contents,
        )

    def has_unresolved_conflicts(self) -> bool:
        """Check if any files still have unresolved conflict markers."""
        conflicts = self._get_conflict_files()
        return len(conflicts) > 0

    def stage_and_commit_merge(self, message: str = "") -> bool:
        """Stage all files and commit the current merge resolution.

        Call after the Merge Agent has resolved conflicts.

        Returns:
            True if commit succeeded.
        """
        self._run_git("add", "-A")
        msg = message or "Merge conflict resolved by Merge Agent"
        ret = self._run_git(
            "commit", "--no-edit", "--allow-empty",
            "-m", msg,
            check=False,
        )
        return ret.returncode == 0

    def abort_merge(self) -> None:
        """Abort the current in-progress merge."""
        self._run_git("merge", "--abort", check=False)

    def _get_conflict_files(self) -> list[str]:
        """List files with merge conflicts in the working tree."""
        ret = self._run_git(
            "diff", "--name-only", "--diff-filter=U", check=False
        )
        if ret.returncode != 0:
            return []
        return [f for f in ret.stdout.strip().split("\n") if f]

    # ------------------------------------------------------------------
    # File listing
    # ------------------------------------------------------------------

    def list_merged_files(self) -> list[dict[str, str | int]]:
        """List all files in the merged main branch.

        Returns:
            List of dicts with 'path' and 'size' keys.
        """
        files: list[dict[str, str | int]] = []
        for root, dirs, filenames in os.walk(self.repo_dir):
            # Skip .git directory
            dirs[:] = [d for d in dirs if d != ".git"]
            for fname in filenames:
                full = os.path.join(root, fname)
                rel = os.path.relpath(full, self.repo_dir)
                try:
                    size = os.path.getsize(full)
                except OSError:
                    size = 0
                files.append({"path": rel, "size": size})
        return files

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    def cleanup(self) -> None:
        """Remove all worktrees and their branches."""
        for agent_id, wt_path in list(self._worktrees.items()):
            self._remove_worktree(wt_path)

        # Prune stale worktree metadata
        self._run_git("worktree", "prune", check=False)

        # Remove agent branches
        for branch in self._branches.values():
            self._run_git("branch", "-D", branch, check=False)

        self._worktrees.clear()
        self._branches.clear()
        logger.info("Workspace cleanup complete")

    def _remove_worktree(self, wt_path: str) -> None:
        """Remove a single worktree directory."""
        self._run_git("worktree", "remove", "--force", wt_path, check=False)
        # Force-remove if git worktree remove didn't clean up
        if os.path.exists(wt_path):
            shutil.rmtree(wt_path, ignore_errors=True)

    # ------------------------------------------------------------------
    # Git helpers
    # ------------------------------------------------------------------

    def _run_git(
        self, *args: str, check: bool = True, cwd: str | None = None,
    ) -> subprocess.CompletedProcess:
        """Run a git command in the repo directory.

        Args:
            *args: Git subcommand and arguments.
            check: If True, raise on non-zero exit.
            cwd: Working directory override (defaults to repo_dir).

        Returns:
            CompletedProcess with stdout/stderr.
        """
        cmd = ["git", *args]
        try:
            return subprocess.run(
                cmd,
                cwd=cwd or self.repo_dir,
                capture_output=True,
                text=True,
                check=check,
                timeout=60,
            )
        except subprocess.CalledProcessError as exc:
            logger.debug(
                "git %s failed (rc=%d): %s",
                args[0], exc.returncode, exc.stderr.strip(),
            )
            raise
        except subprocess.TimeoutExpired:
            logger.error("git %s timed out", args[0])
            raise RuntimeError(f"git {args[0]} timed out after 60s")
