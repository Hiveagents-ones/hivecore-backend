# -*- coding: utf-8 -*-
"""P0 cross-round project continuation.

When a project already has a completed delivery and the user submits an
incremental request, the backend injects a ``continuation`` payload into
the new round's container config. The container then restores the
previous delivery into its fresh delivery repos and re-enters
incremental mode (``_incremental_round``) using the same recipe as
``ContainerOrchestrator._cleanup_round(preserve_code=True)``, so agents
modify existing code instead of rebuilding from scratch.

Two restore paths:

1. **Primary — bare-repo tarball**: each delivery uploads
   ``deliveries/{tenant}/{project}/{round}/continuation/repos.tar.gz``
   (built by :func:`build_repos_tarball`). Restore is a bare-to-bare
   ``git fetch`` which preserves full git history.
2. **Fallback — per-file artifacts**: legacy deliveries (shipped before
   the tarball existed) are reconstructed from ``ExecutionArtifact``
   rows into a single baseline commit.

Backend-side (Django ORM) code lives in
:func:`build_continuation_payload`; everything else is dependency-free
so it can run inside the orchestrator container and in plain pytest.
"""

from __future__ import annotations

import io
import logging
import os
import subprocess
import tarfile
import tempfile
from typing import Any, Callable

logger = logging.getLogger(__name__)

# Sanity bound for the legacy per-file fallback. Deliveries larger than
# this are truncated (logged) — the tarball path has no such limit.
MAX_FALLBACK_ARTIFACTS = 2000

_GIT_TIMEOUT = 180


# ---------------------------------------------------------------------------
# Backend side (Django ORM — only imported inside the function)
# ---------------------------------------------------------------------------


def build_continuation_payload(project_id: str) -> dict | None:
    """Build the ``continuation`` config payload for a new round.

    Args:
        project_id (`str`):
            The project whose delivery history should be continued.

    Returns:
        `dict | None`:
            Payload with keys ``source_round_id``,
            ``source_round_number``, ``repos_s3_key``,
            ``acceptance_map`` and ``artifacts``; or ``None`` when the
            project has no completed round or nothing restorable.
    """
    from execution.models import ExecutionArtifact, ExecutionRound

    # Newest restorable round wins. Completed rounds always qualify; a
    # FAILED round qualifies only when it carries a rescue-uploaded
    # continuation tarball (overdraft abort path) — that snapshot is
    # newer than the last completed round's, so preferring it preserves
    # the aborted round's in-flight work. Ordinary failed rounds (no
    # tarball) are skipped.
    candidates = (
        ExecutionRound.objects
        .filter(project_id=project_id, status__in=("completed", "failed"))
        .order_by("-round_number", "-completed_at")[:10]
    )
    prev = next(
        (
            r for r in candidates
            if r.status == "completed"
            or (r.ecs_context or {}).get("continuation_s3_key")
        ),
        None,
    )
    if prev is None:
        return None

    ecs_context = prev.ecs_context or {}
    repos_s3_key = ecs_context.get("continuation_s3_key", "") or ""

    payload: dict[str, Any] = {
        "source_round_id": str(prev.id),
        "source_round_number": prev.round_number,
        "repos_s3_key": repos_s3_key,
        "acceptance_map": prev.acceptance_map or {},
        "artifacts": [],
    }

    if repos_s3_key:
        return payload

    # Legacy fallback: reconstruct from per-file artifact records.
    rows = list(
        ExecutionArtifact.objects
        .filter(execution_round=prev)
        .values("file_path", "s3_key")[: MAX_FALLBACK_ARTIFACTS + 1]
    )
    if len(rows) > MAX_FALLBACK_ARTIFACTS:
        logger.warning(
            "[continuation] project %s round %s: %d+ artifacts, "
            "fallback truncated to %d",
            project_id, prev.id, len(rows), MAX_FALLBACK_ARTIFACTS,
        )
        rows = rows[:MAX_FALLBACK_ARTIFACTS]

    artifacts = select_fallback_artifacts(rows)

    if not artifacts:
        logger.info(
            "[continuation] project %s: prior round %s has no "
            "restorable artifacts — greenfield",
            project_id, prev.id,
        )
        return None

    payload["artifacts"] = artifacts
    return payload


def offload_continuation_payload(
    payload: dict,
    execution_round_id: str,
) -> dict:
    """Park the full payload on OSS; return a slim config pointer.

    A continuation payload can be large (hundreds of artifact rows +
    a verbose acceptance_map). Embedding it in the container config
    blows the ECI CreateContainerGroup request past the gateway's URI
    limit (observed: 240-artifact payload → 94KB config → HTTP 414).
    The full payload is therefore always uploaded to
    ``orchestrator-configs/{round}/continuation.json`` and the config
    carries only a pointer; the container downloads it during
    :func:`ContainerOrchestrator._restore_continuation`.

    Args:
        payload (`dict`):
            Full payload from :func:`build_continuation_payload`.
        execution_round_id (`str`):
            The NEW round's id (used as the OSS key prefix).

    Returns:
        `dict`:
            Slim pointer payload on success; the original payload as
            a degraded fallback when the upload fails (small payloads
            still fit — large ones will surface loudly at launch).
    """
    import json as _json

    from backend.cloud_storage import upload_object

    key = f"orchestrator-configs/{execution_round_id}/continuation.json"
    body = _json.dumps(payload, ensure_ascii=False)
    if upload_object(key, body, "application/json"):
        return {
            "payload_s3_key": key,
            "source_round_id": payload.get("source_round_id", ""),
            "source_round_number": payload.get("source_round_number"),
        }
    logger.warning(
        "[continuation] payload offload upload failed — embedding "
        "inline (%d bytes)", len(body),
    )
    return payload


def resolve_continuation_payload(
    continuation: dict,
    download: Callable[[str], bytes | None] | None = None,
) -> dict | None:
    """Container side: inflate a slim pointer back to the full payload.

    Args:
        continuation (`dict`):
            Either the full payload or a slim pointer carrying
            ``payload_s3_key``.
        download (`Callable | None`, optional):
            Injectable downloader for tests.

    Returns:
        `dict | None`:
            The full payload, or ``None`` when the pointed object
            cannot be fetched/parsed.
    """
    import json as _json

    key = continuation.get("payload_s3_key") or ""
    if not key:
        return continuation

    dl = download or download_bytes
    data = dl(key)
    if not data:
        logger.warning(
            "[continuation] payload download failed: %s", key[:120],
        )
        return None
    try:
        full = _json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        logger.warning("[continuation] payload parse failed: %s", exc)
        return None
    return full if isinstance(full, dict) else None


# Root-level files that mark a single-repo layout. Mere root-level
# debris (screenshots, reports) must NOT trigger single-repo detection
# — round 48/323 shipped multi-repo code plus two root-level
# ``ux-verify-*.png`` and the old any-root-file heuristic wrongly
# dropped the whole ``frontend/`` repo from the baseline.
_ROOT_SOURCE_MARKERS = {
    "package.json", "package-lock.json", "index.html",
    "requirements.txt", "pyproject.toml", "tsconfig.json",
    "go.mod", "Cargo.toml",
}
_ROOT_SOURCE_PREFIXES = (
    "src/", "vite.config.", "next.config.", "nuxt.config.",
    "webpack.config.",
)


def _looks_single_repo(paths: list[str]) -> bool:
    """True when the delivery layout is a single repo rooted at ``/``."""
    for p in paths:
        if not p:
            continue
        if "/" not in p and (
            p in _ROOT_SOURCE_MARKERS
            or p.startswith(("vite.config.", "next.config.",
                             "nuxt.config.", "webpack.config."))
        ):
            return True
        if p.startswith("src/"):
            return True
    return False


def select_fallback_artifacts(rows: list[dict]) -> list[dict[str, str]]:
    """Filter artifact rows down to the restorable source baseline.

    Single-repo deliveries carry root-level source markers
    (``package.json``, ``index.html``, ``src/``...). In that layout a
    ``frontend/`` prefix can only be the built dist re-uploaded with
    ``path_prefix="frontend/"`` — excluded from the source baseline.
    Multi-repo deliveries have no root-level source (only debris like
    screenshots), so the prefix is a real repo directory and is kept.

    Args:
        rows (`list[dict]`):
            Items with ``file_path`` and ``s3_key``.

    Returns:
        `list[dict[str, str]]`:
            Items with ``path`` and ``s3_key``.
    """
    paths = [r.get("file_path") or "" for r in rows]
    has_root_files = _looks_single_repo(paths)

    artifacts: list[dict[str, str]] = []
    for row in rows:
        path = row.get("file_path") or ""
        s3_key = row.get("s3_key") or ""
        if not path or not s3_key:
            continue
        if has_root_files and path.startswith("frontend/"):
            continue
        artifacts.append({"path": path, "s3_key": s3_key})
    return artifacts


# ---------------------------------------------------------------------------
# Cloud download primitive (mirror of container _upload_bytes)
# ---------------------------------------------------------------------------


def download_bytes(key: str) -> bytes | None:
    """Download an object from S3 or OSS depending on ``CLOUD_PROVIDER``.

    Args:
        key (`str`):
            Object key inside the media bucket.

    Returns:
        `bytes | None`:
            Object content, or ``None`` on any failure (logged).
    """
    provider = os.environ.get("CLOUD_PROVIDER", "aws")
    bucket = os.environ.get("S3_BUCKET") or os.environ.get(
        "OSS_BUCKET_NAME", ""
    )

    if provider == "aliyun":
        try:
            import oss2

            ak = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_ID", "")
            sk = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_SECRET", "")
            endpoint = os.environ.get(
                "OSS_ENDPOINT", "https://oss-cn-hangzhou.aliyuncs.com"
            )
            auth = oss2.Auth(ak, sk)
            bucket_obj = oss2.Bucket(auth, endpoint, bucket)
            return bucket_obj.get_object(key).read()
        except Exception as exc:
            logger.warning("OSS download failed for %s: %s", key[:80], exc)
            return None
    else:
        try:
            import boto3

            s3 = boto3.client("s3")
            return s3.get_object(Bucket=bucket, Key=key)["Body"].read()
        except Exception as exc:
            logger.warning("S3 download failed for %s: %s", key[:80], exc)
            return None


# ---------------------------------------------------------------------------
# Delivery side: tarball builder
# ---------------------------------------------------------------------------


def build_repos_tarball(delivery_repos: dict[str, str]) -> bytes:
    """Tar all bare delivery repos into a single gzipped archive.

    Args:
        delivery_repos (`dict[str, str]`):
            Mapping of repo name to bare repo path
            (``WorkspaceManager._delivery_repos``).

    Returns:
        `bytes`:
            The ``.tar.gz`` archive; each repo stored as
            ``{name}.git/``.
    """
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, bare_path in delivery_repos.items():
            tar.add(bare_path, arcname=f"{name}.git")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Container side: restore paths
# ---------------------------------------------------------------------------


def _safe_extract(tar: "tarfile.TarFile", target_dir: str) -> None:
    """Extract *tar* into *target_dir*, skipping unsafe member paths."""
    for member in tar.getmembers():
        name = member.name
        if name.startswith(("/", "\\")) or ".." in name.split("/"):
            logger.warning(
                "[continuation] skipping unsafe tar member: %s", name
            )
            continue
        try:
            tar.extract(member, target_dir, filter="data")
        except TypeError:  # Python < 3.12 lacks the filter kwarg
            tar.extract(member, target_dir)


def restore_repos_tarball(
    workspace: Any,
    s3_key: str,
    download: Callable[[str], bytes | None] | None = None,
) -> bool:
    """Restore previous bare repos into the current delivery repos.

    Downloads the ``repos.tar.gz`` bundle and fast-forwards every
    branch of each bundled repo into the matching freshly-created bare
    repo (``git --git-dir NEW fetch OLD '+refs/heads/*:refs/heads/*'``),
    preserving full git history.

    Args:
        workspace (`Any`):
            ``WorkspaceManager`` instance (uses ``_delivery_repos``).
        s3_key (`str`):
            OSS/S3 key of the continuation tarball.
        download (`Callable | None`, optional):
            Injectable downloader for tests; defaults to
            :func:`download_bytes`.

    Returns:
        `bool`:
            True when at least one repo was restored.
    """
    dl = download or download_bytes
    data = dl(s3_key)
    if not data:
        logger.warning(
            "[continuation] tarball download failed: %s", s3_key[:120]
        )
        return False

    tmp = tempfile.mkdtemp(prefix="hc_continuation_")
    tar_path = os.path.join(tmp, "repos.tar.gz")
    with open(tar_path, "wb") as f:
        f.write(data)
    try:
        with tarfile.open(tar_path, "r:gz") as tar:
            _safe_extract(tar, tmp)
    except (tarfile.TarError, OSError) as exc:
        logger.warning("[continuation] tarball extract failed: %s", exc)
        return False

    repos: dict[str, str] = getattr(workspace, "_delivery_repos", {}) or {}
    restored_any = False
    for name, new_bare in repos.items():
        old_bare = os.path.join(tmp, f"{name}.git")
        if not os.path.isdir(old_bare):
            logger.warning(
                "[continuation] repo '%s' not in bundle — starts empty",
                name,
            )
            continue
        result = subprocess.run(
            [
                "git", "--git-dir", new_bare, "fetch", old_bare,
                "+refs/heads/*:refs/heads/*",
            ],
            capture_output=True, text=True, timeout=_GIT_TIMEOUT,
        )
        if result.returncode == 0:
            restored_any = True
            logger.info("[continuation] repo '%s' restored", name)
        else:
            logger.warning(
                "[continuation] repo '%s' restore failed: %s",
                name, result.stderr.strip()[:300],
            )

    bundle_names = {
        d[: -len(".git")]
        for d in os.listdir(tmp)
        if d.endswith(".git") and os.path.isdir(os.path.join(tmp, d))
    }
    orphans = bundle_names - set(repos)
    if orphans:
        logger.warning(
            "[continuation] bundle repos not in current topology "
            "(dropped): %s", sorted(orphans),
        )
    return restored_any


def _run_git(args: list[str], cwd: str) -> "subprocess.CompletedProcess":
    return subprocess.run(
        ["git", *args],
        cwd=cwd, capture_output=True, text=True, timeout=_GIT_TIMEOUT,
    )


def migrate_locked_legacy_manifests(workspace: Any) -> int:
    """Remove inherited pre-runner manifests from restored bare repos.

    Locked service topology gives startup authority exclusively to the
    current round's ``/workspace/shared/startup_<runner>.json`` fragments.
    Older deliveries may still track a repository-root
    ``startup_manifest.json``.  Commit its removal in
    the freshly restored bare repos before agent clones are created, so the
    obsolete command source cannot reappear in agent or acceptance clones.

    Args:
        workspace (`Any`):
            ``WorkspaceManager`` instance (uses ``_delivery_repos``).

    Returns:
        `int`:
            Number of legacy manifest files removed across all repositories.

    Raises:
        RuntimeError:
            When a repository containing legacy manifests cannot be migrated.
    """
    repos: dict[str, str] = getattr(workspace, "_delivery_repos", {}) or {}
    removed_total = 0

    with tempfile.TemporaryDirectory(prefix="hc_locked_manifest_") as tmp:
        for name, bare_path in repos.items():
            clone_dir = os.path.join(tmp, f"clone_{name}")
            clone = _run_git(["clone", bare_path, clone_dir], cwd=tmp)
            if clone.returncode != 0:
                raise RuntimeError(
                    "Locked continuation manifest migration could not clone "
                    f"repo {name}: {clone.stderr.strip()[:300]}"
                )

            removed_here = 0
            for filename in ("startup_manifest.json",):
                path = os.path.join(clone_dir, filename)
                if not os.path.lexists(path):
                    continue
                if os.path.isdir(path) and not os.path.islink(path):
                    raise RuntimeError(
                        "Locked continuation legacy manifest path is a "
                        f"directory: {name}/{filename}"
                    )
                os.remove(path)
                removed_here += 1

            if not removed_here:
                continue

            add = _run_git(["add", "-A"], cwd=clone_dir)
            if add.returncode != 0:
                raise RuntimeError(
                    "Locked continuation manifest migration could not stage "
                    f"repo {name}: {add.stderr.strip()[:300]}"
                )
            commit = _run_git(
                [
                    "-c", "user.email=agent@hivecore.local",
                    "-c", "user.name=HiveCore Agent",
                    "commit", "-m",
                    "chore(runtime): migrate legacy startup manifest",
                ],
                cwd=clone_dir,
            )
            if commit.returncode != 0:
                raise RuntimeError(
                    "Locked continuation manifest migration could not commit "
                    f"repo {name}: {commit.stderr.strip()[:300]}"
                )
            push = _run_git(["push", "origin", "HEAD:main"], cwd=clone_dir)
            if push.returncode != 0:
                raise RuntimeError(
                    "Locked continuation manifest migration could not push "
                    f"repo {name}: {push.stderr.strip()[:300]}"
                )
            removed_total += removed_here
            logger.info(
                "[continuation] repo '%s' migrated %d legacy startup "
                "manifest(s)",
                name,
                removed_here,
            )

    return removed_total


def restore_artifact_files(
    workspace: Any,
    artifacts: list[dict],
    download: Callable[[str], bytes | None] | None = None,
) -> bool:
    """Legacy fallback: rebuild a baseline commit from per-file artifacts.

    Used for deliveries shipped before the repos tarball existed.
    Files are cloned-in, committed as a single ``continuation
    baseline`` commit and pushed to ``main``. Multi-repo layouts route
    each file by its first path segment; unmapped segments are skipped.

    Args:
        workspace (`Any`):
            ``WorkspaceManager`` instance (uses ``_delivery_repos``).
        artifacts (`list[dict]`):
            Items with ``path`` and ``s3_key``.
        download (`Callable | None`, optional):
            Injectable downloader for tests.

    Returns:
        `bool`:
            True when at least one repo received the baseline commit.
    """
    dl = download or download_bytes
    repos: dict[str, str] = getattr(workspace, "_delivery_repos", {}) or {}
    if not repos:
        logger.warning("[continuation] no delivery repos to restore into")
        return False

    multi = len(repos) > 1
    default_name = next(iter(repos))
    tmp = tempfile.mkdtemp(prefix="hc_cont_files_")
    clones: dict[str, str] = {}

    def _clone(name: str) -> str | None:
        clone_dir = os.path.join(tmp, f"clone_{name}")
        result = _run_git(["clone", repos[name], clone_dir], cwd=tmp)
        if result.returncode != 0:
            logger.warning(
                "[continuation] clone of '%s' failed: %s",
                name, result.stderr.strip()[:300],
            )
            return None
        _run_git(
            ["config", "user.email", "agent@hivecore.local"], cwd=clone_dir
        )
        _run_git(["config", "user.name", "HiveCore Agent"], cwd=clone_dir)
        return clone_dir

    written = 0
    for art in artifacts:
        path = (art.get("path") or "").strip()
        s3_key = art.get("s3_key") or ""
        if not path or not s3_key:
            continue
        if path.startswith(("/", "\\")) or ".." in path.split("/"):
            continue
        if multi:
            seg, _, rel = path.partition("/")
            if seg in repos and rel:
                name, rel_path = seg, rel
            else:
                logger.debug(
                    "[continuation] unmapped multi-repo path skipped: %s",
                    path,
                )
                continue
        else:
            name, rel_path = default_name, path

        if name not in clones:
            clone_dir = _clone(name)
            if clone_dir is None:
                continue
            clones[name] = clone_dir
        data = dl(s3_key)
        if data is None:
            continue
        file_path = os.path.join(clones[name], rel_path)
        os.makedirs(os.path.dirname(file_path) or clones[name], exist_ok=True)
        with open(file_path, "wb") as f:
            f.write(data)
        written += 1

    if not written:
        logger.warning("[continuation] fallback restored 0 files")
        return False

    restored_any = False
    for name, clone_dir in clones.items():
        # Force-add: the baseline must reproduce the delivery exactly,
        # even for files the delivered .gitignore would exclude (e.g.
        # .hivecore/contracts/api_spec.json).
        _run_git(["add", "-A", "-f"], cwd=clone_dir)
        commit = _run_git(
            ["commit", "-m", "continuation baseline (previous delivery)"],
            cwd=clone_dir,
        )
        if commit.returncode != 0:
            logger.warning(
                "[continuation] baseline commit for '%s' failed: %s",
                name, commit.stderr.strip()[:300],
            )
            continue
        push = _run_git(["push", "origin", "HEAD:main"], cwd=clone_dir)
        if push.returncode == 0:
            restored_any = True
            logger.info(
                "[continuation] repo '%s' baseline pushed (%d files total)",
                name, written,
            )
        else:
            logger.warning(
                "[continuation] baseline push for '%s' failed: %s",
                name, push.stderr.strip()[:300],
            )
    return restored_any


# ---------------------------------------------------------------------------
# Continuation notes memo (cross-round hand-off for the agents)
# ---------------------------------------------------------------------------

_NOTES_FILENAME = "CONTINUATION_NOTES.md"
_REASON_MAX = 120


def _format_req_line(req_id: str, rdata: dict) -> str:
    """Render one requirement as a markdown bullet.

    Args:
        req_id (`str`):
            The requirement identifier.
        rdata (`dict`):
            The per-requirement acceptance row (``reason``, ``file``,
            ``endpoint`` are read; all optional).

    Returns:
        `str`:
            A single ``- **req_id**：reason（hints）`` bullet line. The
            reason is truncated to ``_REASON_MAX`` characters.
    """
    parts = [f"- **{req_id}**"]
    reason = str(rdata.get("reason", "") or "").strip()
    if len(reason) > _REASON_MAX:
        reason = reason[:_REASON_MAX] + "…"
    if reason:
        parts.append(f"：{reason}")
    hints: list[str] = []
    file_hint = rdata.get("file")
    if file_hint:
        hints.append(f"文件 `{file_hint}`")
    endpoint_hint = rdata.get("endpoint")
    if endpoint_hint:
        hints.append(f"接口 `{endpoint_hint}`")
    if hints:
        parts.append(f"（{'，'.join(hints)}）")
    return "".join(parts)


def build_continuation_notes(continuation: dict) -> str:
    """Render the cross-round continuation memo (``CONTINUATION_NOTES.md``).

    The memo tells the agents that the workspace was restored from the
    previous delivery and must be *modified*, not rebuilt: it lists the
    requirements that already passed acceptance (regression-protected)
    and the ones that failed (legacy backlog). Written to the root of
    every restored delivery repo by :func:`write_notes_to_repos`.

    Args:
        continuation (`dict`):
            The continuation payload; reads ``source_round_number`` and
            ``acceptance_map`` (its ``score`` and ``per_requirement`` map
            of ``req_id -> {passed, score, reason, file, endpoint}``).

    Returns:
        `str`:
            A Chinese markdown document. Always non-empty, even when the
            payload carries no per-requirement detail.
    """
    am = continuation.get("acceptance_map") or {}
    per_req = am.get("per_requirement") or {}
    if not isinstance(per_req, dict):
        per_req = {}

    src_round = continuation.get("source_round_number")
    round_hint = f"第 {src_round} 轮" if src_round is not None else "上一轮"

    lines: list[str] = [
        "# 项目续接备忘 (CONTINUATION_NOTES)",
        "",
        f"> 本项目为**增量续作**，当前工作区已还原自{round_hint}的交付成果。",
        "> **禁止从零重写**：请在现有代码基础上修改，复用既有目录结构、"
        "文件与实现。从头重建会破坏已验收通过的功能并浪费预算。",
        "",
    ]

    passed = [
        (rid, r) for rid, r in per_req.items()
        if isinstance(r, dict) and r.get("passed")
    ]
    failed = [
        (rid, r) for rid, r in per_req.items()
        if isinstance(r, dict) and not r.get("passed")
    ]
    total = len(passed) + len(failed)

    lines.append("## 上一轮验收概况")
    lines.append("")
    score = am.get("score")
    if score is not None:
        lines.append(f"- 综合得分：{score}")
    lines.append(f"- 通过需求：{len(passed)} / {total}")
    lines.append("")

    if not per_req:
        lines.append(
            "_上一轮未留下逐需求验收明细；仅需在现有工作区上继续增量开发。_"
        )
        lines.append("")
        return "\n".join(lines)

    lines.append("## 已通过需求（回归保护）")
    lines.append("")
    lines.append(
        "以下功能**已验收通过，修改时不得破坏（回归保护）**。"
        "若改动触及相关文件，须保证这些功能仍然可用："
    )
    lines.append("")
    if passed:
        lines.extend(_format_req_line(rid, r) for rid, r in passed)
    else:
        lines.append("- （无）")
    lines.append("")

    lines.append("## 未通过需求（历史遗留）")
    lines.append("")
    lines.append(
        "以下为上一轮**未通过**的需求，属历史遗留问题，"
        "仅在与本轮需求相关时处理："
    )
    lines.append("")
    if failed:
        lines.extend(_format_req_line(rid, r) for rid, r in failed)
    else:
        lines.append("- （无）")
    lines.append("")

    return "\n".join(lines)


def write_notes_to_repos(workspace: Any, notes: str) -> bool:
    """Commit ``CONTINUATION_NOTES.md`` into every restored delivery repo.

    For each bare delivery repo the notes file is cloned-in, written to
    the repo root, committed and pushed to ``main`` (same clone/commit/
    push recipe as :func:`restore_artifact_files`). This is a
    best-effort convenience layer: any per-repo failure is logged and
    skipped, never raised, so a broken note never aborts the
    continuation restore.

    Args:
        workspace (`Any`):
            ``WorkspaceManager`` instance (uses ``_delivery_repos``).
        notes (`str`):
            Markdown body produced by :func:`build_continuation_notes`.

    Returns:
        `bool`:
            True when the notes were committed into at least one repo.
    """
    repos: dict[str, str] = getattr(workspace, "_delivery_repos", {}) or {}
    if not repos:
        return False

    tmp = tempfile.mkdtemp(prefix="hc_cont_notes_")
    wrote_any = False
    for name, bare_path in repos.items():
        try:
            clone_dir = os.path.join(tmp, f"clone_{name}")
            clone = _run_git(["clone", bare_path, clone_dir], cwd=tmp)
            if clone.returncode != 0:
                logger.warning(
                    "[continuation] notes clone of '%s' failed: %s",
                    name, clone.stderr.strip()[:300],
                )
                continue
            with open(
                os.path.join(clone_dir, _NOTES_FILENAME),
                "w", encoding="utf-8",
            ) as f:
                f.write(notes)
            _run_git(["add", _NOTES_FILENAME], cwd=clone_dir)
            commit = _run_git(
                [
                    "-c", "user.email=agent@hivecore.local",
                    "-c", "user.name=HiveCore Agent",
                    "commit", "-m", "docs: continuation notes",
                ],
                cwd=clone_dir,
            )
            if commit.returncode != 0:
                logger.warning(
                    "[continuation] notes commit for '%s' failed: %s",
                    name, commit.stderr.strip()[:300],
                )
                continue
            push = _run_git(["push", "origin", "HEAD:main"], cwd=clone_dir)
            if push.returncode == 0:
                wrote_any = True
                logger.info(
                    "[continuation] notes written to repo '%s'", name
                )
            else:
                logger.warning(
                    "[continuation] notes push for '%s' failed: %s",
                    name, push.stderr.strip()[:300],
                )
        except Exception:
            logger.warning(
                "[continuation] notes write for '%s' crashed — skipped",
                name, exc_info=True,
            )
    return wrote_any


# ---------------------------------------------------------------------------
# Incremental-mode flags (same recipe as _cleanup_round preserve_code=True)
# ---------------------------------------------------------------------------


def apply_incremental_flags(config: dict, continuation: dict) -> None:
    """Re-enter incremental mode after a successful restore.

    Mirrors ``ContainerOrchestrator._cleanup_round(preserve_code=True)``:
    sets ``_incremental_round``, ``_prev_acceptance_map``,
    ``_prev_acceptance_per_req``, ``_passed_reqs_snapshot`` and loads
    the regression playbook.

    Args:
        config (`dict`):
            The orchestrator's mutable config dict.
        continuation (`dict`):
            The continuation payload (uses ``acceptance_map``).
    """
    prev_am = continuation.get("acceptance_map") or {}
    config["_incremental_round"] = True
    config["_prev_acceptance_map"] = dict(prev_am)
    config["_prev_acceptance_per_req"] = (
        prev_am.get("per_requirement", {}) or {}
    )

    from orchestration._passed_reqs_snapshot import build_passed_reqs_snapshot

    config["_passed_reqs_snapshot"] = build_passed_reqs_snapshot(prev_am)

    try:
        from orchestration._regression_playbook import load_playbook

        config["_regression_playbook"] = load_playbook(
            config.get("regression_playbook_path")
        )
    except Exception:
        logger.warning(
            "[continuation] regression playbook load failed — continuing",
            exc_info=True,
        )
