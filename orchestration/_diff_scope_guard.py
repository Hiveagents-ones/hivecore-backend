"""Mechanical out-of-scope diff revert for fix rounds (layer ③).

After a fix round delivers code but before acceptance re-scores, the
orchestrator diffs each delivery repo against its pre-fix snapshot and
mechanically reverts "while I was in here" edits that regress healthy
code.

Design — **repo-strict, file-lenient** (2026-07 production hardening):

* **Repo level, strict.**  A repo whose owner has *no* defect this round
  should not have changed at all (its agent got a keep-alive task).  Any
  change there is reverted wholesale — this is the smoke-#3 defence.

* **File level, fail-open.**  In a repo that *does* own a defect, the
  defect's declared files are resolved against the repo's real git tree
  (``git ls-files``) with three increasingly fuzzy tiers: exact
  repo-relative path → path-suffix match → extension-agnostic basename
  stem (so a diagnosis that says ``server.js`` still matches the real
  ``src/server.ts``).  If *any* declared defect file fails to resolve,
  the whole repo is left untouched.

  Rationale: the diagnosis LLM mis-states paths and even extensions, so
  precise matching is brittle.  Wrongly reverting a real fix wastes the
  entire round (the production regression that motivated this rewrite:
  R2=0.44 < R1=0.60 after a correct backend fix was reverted); wrongly
  *keeping* an out-of-scope edit is cheap — the API-replay guard and the
  full acceptance re-score still catch real regressions.

Build/lock artifacts (``package.json``, ``.gitignore``, lockfiles,
``dist/``, ``*.min.js``, ``*.map``) are treated as in-scope inside a
repo that owns a defect — fixes routinely touch dependencies.
"""

from __future__ import annotations

import fnmatch
import logging
import os
import subprocess

logger = logging.getLogger(__name__)

# Build/lock/generated artifacts that are in-scope inside a repo that
# owns a defect — reverting a lockfile while keeping package.json would
# corrupt the repo, and fixes commonly touch dependencies/config.
BENIGN_PATTERNS = [
    "*package.json",
    "*package-lock.json",
    "*pnpm-lock.yaml",
    "*yarn.lock",
    "*poetry.lock",
    "*Cargo.lock",
    "*go.sum",
    "*go.mod",
    "*requirements.txt",
    "*.gitignore",
    "*tsconfig.json",
    "*.min.js",
    "*.min.css",
    "dist/*",
    "*/dist/*",
    "build/*",
    "*/build/*",
    "*.map",
]


def _norm(path: str) -> str:
    """Strip a leading ``./`` and any ``:line`` suffix from a path token.

    Args:
        path (`str`):
            Raw path token, possibly ``file.ts:42`` or ``./a/b.ts``.

    Returns:
        `str`:
            Normalised repo-relative-ish path.
    """
    p = path.split(":", 1)[0]
    while p.startswith("./"):
        p = p[2:]
    return p


def _stem(path: str) -> str:
    """Return a file's basename with its extension removed.

    Args:
        path (`str`):
            Any path.

    Returns:
        `str`:
            Extension-less basename (e.g. ``src/server.ts`` -> ``server``).
    """
    base = os.path.basename(path)
    return base.rsplit(".", 1)[0] if "." in base else base


def list_git_files(repo_dir: str) -> list[str]:
    """Return the repo's tracked files via ``git ls-files``.

    Args:
        repo_dir (`str`):
            Path to the git repo.

    Returns:
        `list[str]`:
            Repo-relative tracked paths (empty on git error).
    """
    try:
        proc = subprocess.run(
            ["git", "ls-files"],
            cwd=repo_dir, capture_output=True, text=True, timeout=30,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        logger.warning("[diff-guard] git ls-files failed in %s: %s",
                       repo_dir, exc)
        return []
    if proc.returncode != 0:
        return []
    return [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]


def resolve_defect_file(token: str, git_files: list[str]) -> list[str]:
    """Fuzzily resolve a declared defect file to real repo files.

    Three tiers, first non-empty wins:

    1. **exact** — the normalised token is a tracked path.
    2. **suffix** — a tracked path ends with ``/<token>`` (or the token
       ends with ``/<tracked>``), i.e. a repo-prefix mismatch only.
    3. **stem** — a tracked file shares the token's extension-agnostic
       basename stem (``server.js`` ↔ ``src/server.ts``).

    Args:
        token (`str`):
            Declared defect file (may carry a repo prefix / ``:line``).
        git_files (`list[str]`):
            Tracked files from :func:`list_git_files`.

    Returns:
        `list[str]`:
            Matching tracked paths (empty when unresolved).
    """
    norm = _norm(token)
    if not norm or not git_files:
        return []
    # Tier 1: exact.
    if norm in git_files:
        return [norm]
    # Tier 2: suffix (prefix-mismatch only).
    suffix = [
        g for g in git_files
        if g.endswith("/" + norm) or norm.endswith("/" + g)
    ]
    if suffix:
        return suffix
    # Tier 3: extension-agnostic basename stem.
    stem = _stem(norm)
    if stem:
        stem_hits = [g for g in git_files if _stem(g) == stem]
        if stem_hits:
            return stem_hits
    return []


def _is_benign(path: str) -> bool:
    """Return whether a path matches a build/lock whitelist pattern.

    Args:
        path (`str`):
            Repo-relative changed path.

    Returns:
        `bool`:
            ``True`` when the path is a benign build/config artifact.
    """
    norm = _norm(path)
    return any(fnmatch.fnmatch(norm, pat) for pat in BENIGN_PATTERNS)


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
            cwd=repo_dir, capture_output=True, text=True, timeout=30,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        logger.warning("[diff-guard] git diff failed in %s: %s",
                       repo_dir, exc)
        return []
    if proc.returncode != 0:
        logger.warning(
            "[diff-guard] git diff rc=%d in %s: %s",
            proc.returncode, repo_dir, proc.stderr.strip()[:200],
        )
        return []
    return [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]


def _existed_at(repo_dir: str, snapshot_ref: str, path: str) -> bool:
    """Return whether ``path`` existed in the snapshot commit.

    Args:
        repo_dir (`str`):
            Path to the git repo.
        snapshot_ref (`str`):
            Snapshot ref.
        path (`str`):
            Repo-relative path.

    Returns:
        `bool`:
            ``True`` when the blob exists at ``snapshot_ref:path``.
    """
    try:
        proc = subprocess.run(
            ["git", "cat-file", "-e", f"{snapshot_ref}:{path}"],
            cwd=repo_dir, capture_output=True, text=True, timeout=15,
        )
    except (subprocess.SubprocessError, OSError):
        return False
    return proc.returncode == 0


def revert_files(
    repo_dir: str,
    snapshot_ref: str,
    files: list[str],
) -> list[str]:
    """Restore the given files to their snapshot state.

    A file that was *added* since the snapshot has no snapshot blob to
    check out; such files are deleted from the working tree instead.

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
        if _existed_at(repo_dir, snapshot_ref, f):
            try:
                proc = subprocess.run(
                    ["git", "checkout", snapshot_ref, "--", f],
                    cwd=repo_dir, capture_output=True, text=True, timeout=30,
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
        else:
            # Added-since-snapshot → revert means remove it.
            full = os.path.join(repo_dir, f)
            try:
                if os.path.isfile(full):
                    os.remove(full)
                    reverted.append(f)
            except OSError as exc:
                logger.warning("[diff-guard] remove %s failed: %s", f, exc)
    if reverted:
        logger.warning(
            "[diff-guard] reverted %d out-of-scope file(s): %s",
            len(reverted), ", ".join(reverted),
        )
    return reverted


def guard_repo(
    repo_dir: str,
    snapshot_ref: str,
    repo_defect_files: list[str],
    repo_owns_defect: bool,
) -> list[str]:
    """Apply repo-strict / file-lenient scope guarding to one repo.

    Args:
        repo_dir (`str`):
            Path to the delivery repo (already re-cloned).
        snapshot_ref (`str`):
            Pre-fix snapshot ref for this repo.
        repo_defect_files (`list[str]`):
            Declared defect file tokens that target this repo (repo
            prefix may or may not be stripped — resolution is fuzzy).
        repo_owns_defect (`bool`):
            Whether any defect is owned by / targets this repo.

    Returns:
        `list[str]`:
            Files reverted (empty when nothing to do or fail-open).
    """
    changed = _changed_files(repo_dir, snapshot_ref)
    if not changed:
        return []

    # ── Repo level, strict ───────────────────────────────────────────
    if not repo_owns_defect:
        logger.warning(
            "[diff-guard] %s owns no defect this round; reverting all "
            "%d change(s)", repo_dir, len(changed),
        )
        return revert_files(repo_dir, snapshot_ref, changed)

    # ── File level, fail-open ────────────────────────────────────────
    git_files = list_git_files(repo_dir)
    in_scope_dirs: set[str] = set()
    in_scope_files: set[str] = set()
    for token in repo_defect_files or []:
        matches = resolve_defect_file(token, git_files)
        if not matches:
            logger.warning(
                "[diff-guard] %s: defect file %r did not resolve to any "
                "tracked file — fail-open, reverting nothing",
                repo_dir, token,
            )
            return []
        for m in matches:
            in_scope_files.add(m)
            parent = os.path.dirname(m)
            if parent:
                in_scope_dirs.add(parent + "/")

    def _allowed(path: str) -> bool:
        norm = _norm(path)
        if _is_benign(norm):
            return True
        if norm in in_scope_files:
            return True
        return any(norm.startswith(d) for d in in_scope_dirs)

    out_of_scope = [c for c in changed if not _allowed(c)]
    if not out_of_scope:
        return []
    return revert_files(repo_dir, snapshot_ref, out_of_scope)
