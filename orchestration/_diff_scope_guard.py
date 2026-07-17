"""Mechanical out-of-scope diff revert for fix rounds (layer ③).

After a fix round delivers code but before acceptance re-scores, the
orchestrator diffs the delivery repo against the pre-fix snapshot.  A
changed file that falls outside *any* defect's expected scope (the
root-cause file and its sibling directory) is a "while I was in here"
edit — exactly the pattern that regresses healthy code.  Such files are
mechanically reverted with ``git checkout <snapshot> -- <file>`` and the
revert list is fed back into the next round's feedback.

Common build/lock artifacts are whitelisted so we never fight the
package manager.
"""

from __future__ import annotations

import fnmatch
import logging
import os
import subprocess

logger = logging.getLogger(__name__)

# Benign co-changed files that must never be reverted — reverting a lock
# file while leaving package.json changed would corrupt the repo.
BENIGN_PATTERNS = [
    "*package-lock.json",
    "*pnpm-lock.yaml",
    "*yarn.lock",
    "*poetry.lock",
    "*Cargo.lock",
    "*.min.js",
    "*.min.css",
    "dist/*",
    "*/dist/*",
    "build/*",
    "*/build/*",
    "*.map",
]


def compute_allowed_paths(defects) -> set[str]:
    """Derive the set of file/dir prefixes a fix round may touch.

    For every defect file we allow the file itself *and* its containing
    directory (siblings are usually part of the same fix — e.g. a
    component and its stylesheet).

    Args:
        defects (`list`):
            Objects exposing ``file_paths() -> list[str]`` (see
            :class:`orchestration._defect_triage.Defect`).

    Returns:
        `set[str]`:
            Normalised path prefixes (files and directories, no leading
            ``./``).
    """
    allowed: set[str] = set()
    for defect in defects or []:
        for path in defect.file_paths():
            norm = path.lstrip("./")
            if not norm:
                continue
            allowed.add(norm)
            parent = os.path.dirname(norm)
            if parent:
                allowed.add(parent + "/")
    return allowed


def _is_allowed(path: str, allowed: set[str]) -> bool:
    """Return whether a changed path is within scope or benign.

    Args:
        path (`str`):
            Repo-relative changed path.
        allowed (`set[str]`):
            Output of :func:`compute_allowed_paths`.

    Returns:
        `bool`:
            ``True`` when the path is in scope or matches a benign
            whitelist pattern.
    """
    norm = path.lstrip("./")
    for pat in BENIGN_PATTERNS:
        if fnmatch.fnmatch(norm, pat):
            return True
    for prefix in allowed:
        if prefix.endswith("/"):
            if norm == prefix.rstrip("/") or norm.startswith(prefix):
                return True
        elif norm == prefix:
            return True
    return False


def _changed_files(repo_dir: str, snapshot_ref: str) -> list[str]:
    """List files changed between a snapshot and the working tree.

    Args:
        repo_dir (`str`):
            Path to the git repo.
        snapshot_ref (`str`):
            Git ref/commit/tag of the pre-fix snapshot.

    Returns:
        `list[str]`:
            Repo-relative changed paths (empty on git error).
    """
    try:
        proc = subprocess.run(
            ["git", "diff", "--name-only", snapshot_ref],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        logger.warning("[diff-guard] git diff failed in %s: %s", repo_dir, exc)
        return []
    if proc.returncode != 0:
        logger.warning(
            "[diff-guard] git diff rc=%d in %s: %s",
            proc.returncode, repo_dir, proc.stderr.strip()[:200],
        )
        return []
    return [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]


def find_out_of_scope(
    repo_dir: str,
    snapshot_ref: str,
    defects,
) -> list[str]:
    """Return changed files outside every defect's expected scope.

    Args:
        repo_dir (`str`):
            Path to the delivery git repo.
        snapshot_ref (`str`):
            Pre-fix snapshot ref.
        defects (`list`):
            Defects whose scope bounds the allowed change set.

    Returns:
        `list[str]`:
            Out-of-scope repo-relative paths (empty when in scope or on
            git error).
    """
    allowed = compute_allowed_paths(defects)
    changed = _changed_files(repo_dir, snapshot_ref)
    return [f for f in changed if not _is_allowed(f, allowed)]


def revert_files(
    repo_dir: str,
    snapshot_ref: str,
    files: list[str],
) -> list[str]:
    """Restore the given files to their snapshot state.

    Args:
        repo_dir (`str`):
            Path to the git repo.
        snapshot_ref (`str`):
            Snapshot ref to restore from.
        files (`list[str]`):
            Repo-relative paths to revert.

    Returns:
        `list[str]`:
            Paths that were successfully reverted.
    """
    reverted: list[str] = []
    for f in files:
        try:
            proc = subprocess.run(
                ["git", "checkout", snapshot_ref, "--", f],
                cwd=repo_dir,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            logger.warning("[diff-guard] revert %s failed: %s", f, exc)
            continue
        if proc.returncode == 0:
            reverted.append(f)
        else:
            logger.warning(
                "[diff-guard] revert %s rc=%d: %s",
                f, proc.returncode, proc.stderr.strip()[:200],
            )
    if reverted:
        logger.warning(
            "[diff-guard] reverted %d out-of-scope file(s): %s",
            len(reverted), ", ".join(reverted),
        )
    return reverted


def guard_scope(
    repo_dir: str,
    snapshot_ref: str,
    defects,
) -> list[str]:
    """Find and revert out-of-scope changes in one call.

    Args:
        repo_dir (`str`):
            Path to the delivery git repo.
        snapshot_ref (`str`):
            Pre-fix snapshot ref.
        defects (`list`):
            Defects that define the allowed change scope.

    Returns:
        `list[str]`:
            Files that were reverted (empty when nothing out of scope).
    """
    out_of_scope = find_out_of_scope(repo_dir, snapshot_ref, defects)
    if not out_of_scope:
        return []
    return revert_files(repo_dir, snapshot_ref, out_of_scope)
