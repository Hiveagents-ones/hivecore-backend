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
import re
import subprocess

logger = logging.getLogger(__name__)

#: Cap on the rendered patch text, in UTF-8 encoded bytes.
_MAX_PATCH_BYTES = 2 * 1024 * 1024

_TRUNCATION_NOTICE = "\n\n... [patch truncated at 2MB limit] ...\n"

#: Matches numstat rename paths in brace form: "prefix{old => new}suffix".
_RENAME_BRACE_RE = re.compile(r"^(.*)\{(.*) => (.*)\}(.*)$")


def _resolve_numstat_path(path: str) -> str:
    """Resolve a git numstat path field to the file's current (new) path.

    ``git log --numstat`` reports renames either in brace form
    (``prefix{old => new}suffix``) or, when the paths share no common
    prefix/suffix, in bare form (``old => new``). Both forms must be
    resolved to the single new path so renamed files are attributed
    correctly instead of producing a garbage combined key.

    Args:
        path (`str`):
            The raw path field from a ``git log --numstat`` line.

    Returns:
        `str`:
            The resolved new path (unchanged if ``path`` is not a
            rename entry).
    """
    brace_match = _RENAME_BRACE_RE.match(path)
    if brace_match:
        prefix, _old, new, suffix = brace_match.groups()
        return f"{prefix}{new}{suffix}"
    if " => " in path:
        return path.split(" => ", 1)[1]
    return path


def _list_head_paths(workspace_dir: str) -> set[str]:
    """List all file paths present in the repository's HEAD commit.

    Used to determine actual file existence (vs. inferring it from
    numstat line deltas, which cannot distinguish "deleted" from
    "pure line removal").

    Args:
        workspace_dir (`str`):
            Absolute path to the git working tree to inspect.

    Returns:
        `set[str]`:
            Set of relative paths tracked at HEAD. Empty set if the
            directory is not a git repository, has no commits yet, or
            any error occurs.
    """
    try:
        result = subprocess.run(
            ["git", "ls-tree", "-r", "--name-only", "HEAD"],
            cwd=workspace_dir,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception as exc:
        logger.warning(
            "[git_change_collector] git ls-tree failed for %s: %s",
            workspace_dir, exc,
        )
        return set()

    if result.returncode != 0:
        return set()

    return {line for line in result.stdout.splitlines() if line}


def collect_git_changes(
    workspace_dir: str, base_ref: str = "HEAD",
) -> dict[str, dict]:
    """Summarize per-file changes across the round's git history.

    Runs ``git log --numstat --format=%H|%an -n 200`` inside
    ``workspace_dir`` and aggregates the numstat output into a
    per-file summary, cross-checked against ``git ls-tree -r
    --name-only HEAD`` to determine actual file existence.

    Semantics (deliberately simple):
      - ``"added"``: the file's first-ever record in the walked
        window was a fresh appearance (not previously seen) AND the
        file is present in HEAD.
      - ``"modified"``: the file existed before the window (or was
        already seen) and is present in HEAD.
      - ``"deleted"``: the file is absent from HEAD, regardless of
        what the numstat line deltas looked like. This is authoritative
        over the additions/deletions counts, because a commit that
        only removes *lines* (file still exists) must never be
        misclassified as a deleted file.

    Renames (``old => new`` or ``prefix{old => new}suffix`` in numstat
    output) are resolved to the new path before aggregation, so the
    entry is attributed to the file's current name rather than a raw
    combined rename string.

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

    head_paths = _list_head_paths(workspace_dir)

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
            added_raw, deleted_raw, raw_path = parts[0], parts[1], parts[2]
            # Renames appear as "old => new" or "prefix{old => new}suffix"
            # in the numstat path field; resolve to the new path so the
            # entry is attributed correctly instead of a garbage key.
            path = _resolve_numstat_path(raw_path)

            additions = 0 if added_raw == "-" else _safe_int(added_raw)
            deletions = 0 if deleted_raw == "-" else _safe_int(deleted_raw)

            if path in changes:
                changes[path]["additions"] += additions
                changes[path]["deletions"] += deletions
                changes[path]["author_agent_name"] = current_author
            else:
                change_type = "added" if path not in seen_paths else "modified"
                changes[path] = {
                    "change_type": change_type,
                    "additions": additions,
                    "deletions": deletions,
                    "author_agent_name": current_author,
                }
            seen_paths.add(path)

    # Existence in HEAD is authoritative: a path present in HEAD is
    # never "deleted" (even if its only recorded change was a pure
    # line removal); a path absent from HEAD is always "deleted".
    for path, entry in changes.items():
        if path not in head_paths:
            entry["change_type"] = "deleted"
        elif entry["change_type"] == "deleted":
            entry["change_type"] = "modified"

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


def render_round_patch(
    workspace_dir: str, max_bytes: int = _MAX_PATCH_BYTES,
) -> str:
    """Render a unified-diff patch covering the round's commit history.

    Runs ``git log -p --format=fuller -n 200`` inside
    ``workspace_dir`` and returns the combined patch text, truncated
    to a ``max_bytes`` ceiling (measured in UTF-8 encoded bytes, not
    characters, so multi-byte content such as CJK text is not
    over-included) with a trailing notice if exceeded.

    Args:
        workspace_dir (`str`):
            Absolute path to the git working tree to inspect.
        max_bytes (`int`, optional):
            Maximum size of the returned patch text, measured in
            UTF-8 encoded bytes. Defaults to 2MB.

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
    patch_bytes = patch.encode("utf-8")
    if len(patch_bytes) > max_bytes:
        notice_bytes = len(_TRUNCATION_NOTICE.encode("utf-8"))
        cutoff = max(max_bytes - notice_bytes, 0)
        truncated = patch_bytes[:cutoff].decode("utf-8", errors="ignore")
        patch = truncated + _TRUNCATION_NOTICE

    return patch
