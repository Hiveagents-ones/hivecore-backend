"""In-container git change collector.

Pure functions that shell out to ``git`` inside a task workspace to
summarize what an execution round actually changed: per-file
add/modify/delete status, line counts, and the authoring agent name,
plus a full unified-diff patch for the round. These are used to
enrich ``file_details`` and to persist a round-level patch alongside
the delivered artifacts.

Both functions are defensive: any failure (missing ``git`` binary,
non-git directory, subprocess error, etc.) is caught and a safe empty
result is returned instead of raising.
"""
from __future__ import annotations

import logging
import subprocess

logger = logging.getLogger(__name__)

#: Cap on the rendered patch text, in bytes/characters.
_MAX_PATCH_CHARS = 2 * 1024 * 1024

_TRUNCATION_NOTICE = "\n\n... [patch truncated at 2MB limit] ...\n"


def collect_git_changes(
    workspace_dir: str, base_ref: str = "HEAD",
) -> dict[str, dict]:
    """Summarize per-file changes across the round's git history.

    Runs ``git log --numstat --format=%H|%an -n 200`` inside
    ``workspace_dir`` and aggregates the numstat output into a
    per-file summary. A file is considered ``"added"`` if the commit
    that first introduces it has no earlier appearance in the log
    window, ``"modified"`` if it already existed, and ``"deleted"``
    if git numstat reports a removal (0 additions, non-zero deletions
    with the file absent from a later state is approximated by git's
    own numstat semantics per commit).

    Args:
        workspace_dir (`str`):
            Absolute path to the git working tree to inspect.
        base_ref (`str`, optional):
            Reserved for future range-limiting (e.g. diffing against
            a specific ref). Currently unused because the round's
            entire commit window is summarized via ``-n 200``.

    Returns:
        `dict[str, dict]`:
            Mapping of ``rel_path`` to
            ``{"change_type": "added|modified|deleted",
            "additions": int, "deletions": int,
            "author_agent_name": str}``. Returns ``{}`` when
            ``workspace_dir`` is not a git repository or any error
            occurs.
    """
    del base_ref  # reserved for future use; full round window is used

    try:
        result = subprocess.run(
            [
                "git", "log", "--numstat", "--format=%H|%an",
                "-n", "200",
            ],
            cwd=workspace_dir,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception as exc:
        logger.warning(
            "[git_change_collector] git log failed for %s: %s",
            workspace_dir, exc,
        )
        return {}

    if result.returncode != 0:
        return {}

    changes: dict[str, dict] = {}
    seen_paths: set[str] = set()
    current_author = ""

    # git log output is newest-first; walk oldest-first so "added" is
    # correctly attributed to the file's first appearance.
    lines = result.stdout.splitlines()
    commit_blocks: list[tuple[str, list[str]]] = []
    author = ""
    numstat_lines: list[str] = []
    for line in lines:
        if "|" in line and not line[:1].isspace() and "\t" not in line:
            # Heuristic: a commit header line is "<hash>|<author>" and
            # never contains a tab (numstat lines do).
            if commit_blocks or numstat_lines or author:
                commit_blocks.append((author, numstat_lines))
            author = line.split("|", 1)[1] if "|" in line else ""
            numstat_lines = []
        elif line.strip():
            numstat_lines.append(line)
    if author or numstat_lines:
        commit_blocks.append((author, numstat_lines))

    # Process oldest -> newest.
    for current_author, numstat_lines in reversed(commit_blocks):
        for nline in numstat_lines:
            parts = nline.split("\t")
            if len(parts) < 3:
                continue
            added_raw, deleted_raw, path = parts[0], parts[1], parts[2]
            # Renames appear as "old\tnew" separated by tab in some
            # git versions; keep it simple and take the last field.
            path = parts[-1]

            additions = 0 if added_raw == "-" else _safe_int(added_raw)
            deletions = 0 if deleted_raw == "-" else _safe_int(deleted_raw)

            if path in changes:
                change_type = changes[path]["change_type"]
                changes[path]["additions"] += additions
                changes[path]["deletions"] += deletions
                changes[path]["author_agent_name"] = current_author
                if additions == 0 and deletions > 0:
                    change_type = "deleted"
                changes[path]["change_type"] = change_type
            else:
                change_type = "added" if path not in seen_paths else "modified"
                if additions == 0 and deletions > 0 and path not in seen_paths:
                    # First time we see it and it's a pure removal -
                    # unlikely, but treat as deleted rather than added.
                    change_type = "deleted"
                changes[path] = {
                    "change_type": change_type,
                    "additions": additions,
                    "deletions": deletions,
                    "author_agent_name": current_author,
                }
            seen_paths.add(path)

    return changes


def _safe_int(value: str) -> int:
    """Best-effort int parse, defaulting to 0 on failure.

    Args:
        value (`str`):
            The raw numeric string from git numstat output.

    Returns:
        `int`:
            The parsed integer, or ``0`` if parsing fails.
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def render_round_patch(workspace_dir: str) -> str:
    """Render a unified-diff patch covering the round's commit history.

    Runs ``git log -p --format=fuller -n 200`` inside
    ``workspace_dir`` and returns the combined patch text, truncated
    to a 2MB ceiling with a trailing notice if exceeded.

    Args:
        workspace_dir (`str`):
            Absolute path to the git working tree to inspect.

    Returns:
        `str`:
            The patch text, or ``""`` if ``workspace_dir`` is not a
            git repository or any error occurs.
    """
    try:
        result = subprocess.run(
            ["git", "log", "-p", "--format=fuller", "-n", "200"],
            cwd=workspace_dir,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except Exception as exc:
        logger.warning(
            "[git_change_collector] git log -p failed for %s: %s",
            workspace_dir, exc,
        )
        return ""

    if result.returncode != 0:
        return ""

    patch = result.stdout
    if len(patch) > _MAX_PATCH_CHARS:
        cutoff = _MAX_PATCH_CHARS - len(_TRUNCATION_NOTICE)
        patch = patch[:cutoff] + _TRUNCATION_NOTICE

    return patch
