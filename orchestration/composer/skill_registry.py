"""Skill 注册表：独立于 AgentRegistry 的新数据层。

存储介质：单 JSON 文件（默认 deliverables/skills/registry.json）。
持续记录 usage_count / success_rate 供冷启动 D4 使用。
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import shutil
import tarfile
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
import logging
from typing import Iterable

# Django / backend imports are intentionally deferred to function bodies
# below. ``orchestration.composer.skill_registry`` is imported from the
# ECI orchestrator container (which has no Django app and no
# ``backend.*`` package), and module-level imports of either would
# break that import chain. The Django-only functions
# (``register_skill_release``, ``fetch_skill_bundle``) still raise on
# ECI when invoked — the design contract is that ECI calls only the
# pure-helper subset (``pack_skill_bundle`` etc.) and goes through the
# backend HTTP API for ORM-touching operations.

logger = logging.getLogger(__name__)


SKILL_TYPES = (
    "persona", "persona_modifier", "knowledge",
    "workflow", "tools", "gates", "memory", "collaboration",
)


@dataclass
class SkillEntry:
    """Skill 注册表条目（轻量索引；详细内容存 manifest 文件或内置 dataclass）。"""

    skill_id: str
    name: str
    skill_type: str  # 7 类之一（persona / knowledge / ...）
    slot_class: str  # 通常等于 skill_type；persona_modifier 也归到 persona slot
    description: str = ""
    category_tags: list[str] = field(default_factory=list)
    compatible_templates: list[str] = field(default_factory=list)
    requires_skills: list[str] = field(default_factory=list)
    requires_permissions: list[str] = field(default_factory=list)
    manifest_path: str = ""  # 指向 SKILL.md 等磁盘资源；内置 skill 留空
    is_active: bool = True
    ephemeral: bool = False  # True 时项目级临时
    project_id: str = ""  # ephemeral 时填
    usage_count: int = 0
    success_rate: float = 0.0
    created_by: str = "system"
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def __post_init__(self) -> None:
        if self.skill_type not in SKILL_TYPES:
            raise ValueError(
                f"skill_type must be one of {SKILL_TYPES}, got {self.skill_type!r}"
            )


class SkillRegistry:
    """Skill 索引表，支持内存操作和 JSON 持久化。"""

    def __init__(self, registry_path: str | Path) -> None:
        self.registry_path = Path(registry_path)
        self._entries: dict[str, SkillEntry] = {}

    def register(self, entry: SkillEntry) -> None:
        """注册或覆盖一条 Skill 条目。

        Args:
            entry (`SkillEntry`):
                要注册的 Skill 条目
        """
        self._entries[entry.skill_id] = entry

    def get(self, skill_id: str) -> SkillEntry | None:
        """按 skill_id 查询。

        Args:
            skill_id (`str`):
                Skill 的唯一标识符

        Returns:
            `SkillEntry | None`:
                找到则返回条目，否则 None
        """
        return self._entries.get(skill_id)

    def list_published(self) -> Iterable[SkillEntry]:
        """返回所有非临时、激活的 Skill。

        Returns:
            `Iterable[SkillEntry]`:
                符合条件的条目列表
        """
        return [e for e in self._entries.values() if not e.ephemeral and e.is_active]

    def list_ephemeral(self, project_id: str) -> Iterable[SkillEntry]:
        """返回指定项目的临时 Skill。

        Args:
            project_id (`str`):
                项目 ID

        Returns:
            `Iterable[SkillEntry]`:
                属于该项目的临时 Skill 列表
        """
        return [
            e for e in self._entries.values()
            if e.ephemeral and e.project_id == project_id and e.is_active
        ]

    def record_usage(self, skill_id: str, *, success: bool) -> None:
        """记录一次使用，并增量更新成功率。

        Args:
            skill_id (`str`):
                Skill 的唯一标识符
            success (`bool`):
                本次调用是否成功
        """
        e = self._entries.get(skill_id)
        if e is None:
            return
        new_count = e.usage_count + 1
        # 增量计算成功率
        successes = round(e.success_rate * e.usage_count) + (1 if success else 0)
        e.usage_count = new_count
        e.success_rate = successes / new_count

    def save(self) -> None:
        """将当前注册表序列化为 JSON 文件。"""
        self.registry_path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "version": "1.0.0",
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "entries": {sid: asdict(e) for sid, e in self._entries.items()},
        }
        self.registry_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8",
        )

    @classmethod
    def load(cls, path: str | Path) -> "SkillRegistry":
        """从 JSON 文件加载注册表。

        Args:
            path (`str | Path`):
                JSON 文件路径；文件不存在时返回空注册表

        Returns:
            `SkillRegistry`:
                加载后的注册表实例
        """
        path = Path(path)
        reg = cls(path)
        if not path.exists():
            return reg
        data = json.loads(path.read_text(encoding="utf-8"))
        for sid, raw in data.get("entries", {}).items():
            reg._entries[sid] = SkillEntry(**raw)
        return reg


def pack_skill_bundle(bundle_dir: str) -> tuple[bytes, str]:
    """Pack a skill bundle directory into a gzipped tarball.

    The top-level directory name is stripped from member paths so the
    archive untars cleanly into a caller-chosen destination directory.
    Both the gzip header and every tar-member's mtime/uid/gid/uname/gname
    are normalized so the same input directory yields the same bytes
    (and therefore the same sha256) regardless of when or where the
    function runs.

    Symlinks present in ``bundle_dir`` are preserved as tar symlink
    members; the caller (e.g. ``install_skill_bundle``) is responsible
    for safe extraction (use ``tarfile`` ``filter="data"`` in Python
    3.12+).

    Args:
        bundle_dir (`str`):
            Absolute path to a directory laid out as SkillsCreator
            produces (``SKILL.md`` plus optional ``references/`` /
            ``scripts/`` / ``templates/`` subdirs).

    Returns:
        `tuple[bytes, str]`:
            The tar.gz bytes and the sha256 hex digest of those bytes.
    """
    buf = io.BytesIO()
    # Pin gzip header mtime to 0 (gzip.GzipFile defaults to time.time())
    # and use Plan D3's level 6 explicitly. tarfile.open(mode="w:gz")
    # would hardcode compresslevel=9 and leave header mtime as wallclock.
    with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=6, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w|") as tar:
            for root, _dirs, files in sorted(os.walk(bundle_dir)):
                for fname in sorted(files):
                    full = os.path.join(root, fname)
                    arcname = os.path.relpath(full, bundle_dir)
                    info = tar.gettarinfo(full, arcname=arcname)
                    info.mtime = 0
                    info.uid = info.gid = 0
                    info.uname = info.gname = ""
                    with open(full, "rb") as fh:
                        tar.addfile(info, fh)
    blob = buf.getvalue()
    return blob, hashlib.sha256(blob).hexdigest()


# ---------------------------------------------------------------------------
# OSS registration — Task A.2
# ---------------------------------------------------------------------------

def _skill_oss_key(name: str, version: str) -> str:
    """Return the canonical OSS object key for a skill release.

    Args:
        name (`str`):
            Skill name (kebab-case).
        version (`str`):
            Version string (e.g. ``2026-05-14-001``).

    Returns:
        `str`:
            Object key of the form ``skills/{name}/{version}.tar.gz``.
    """
    return f"skills/{name}/{version}.tar.gz"


def upload_skill_bundle(*, blob: bytes, oss_key: str) -> bool:
    """Upload a packed skill bundle to OSS.

    Pure OSS write — no Django ORM touch, so this is safe to call from
    ECI orchestrator containers (where Django isn't set up) via the
    P-G.5 skill_creator_trigger pipeline.

    Args:
        blob (`bytes`):
            The packed tarball bytes (from
            :func:`pack_skill_bundle`).
        oss_key (`str`):
            The destination key, typically formatted by
            :func:`_skill_oss_key` upstream.

    Returns:
        `bool`:
            True on successful upload. The ``upload_object`` helper
            returns True/False per its own contract.
    """
    from backend.cloud_storage import upload_object  # lazy: backend-only
    return upload_object(oss_key, blob)


def register_skill_release(
    *,
    name: str,
    version: str,
    tarball: bytes,
    sha256_hex: str,
    hivecore_type: str,
    hivecore_tier: str,
    for_templates: list[str] | None = None,
    description: str = "",
    tier: str | None = None,
    created_by_tenant=None,
) -> "SkillRelease":
    """Upload a packed skill bundle to OSS and register it.

    Order is strict: OSS upload first, then DB row.  Failure on
    upload raises RuntimeError without leaving a dangling row.

    Failure on DB insert leaves the OSS object orphaned.  The OSS
    overwrite is idempotent (same key on retry), but the DB insert is
    NOT — ``unique_together = [('name', 'version')]`` will raise
    ``IntegrityError`` on a retry with the same identifiers.  Callers
    that need retry semantics must either catch ``IntegrityError`` and
    treat it as "already registered", or bump the version.

    Concurrent calls with the same ``(name, version)`` race the same
    way: the second call sees ``IntegrityError`` after a successful
    redundant OSS upload.  Serialize at the caller if that matters.

    Args:
        name (`str`):
            Skill name (kebab-case).
        version (`str`):
            Version string per D1 (default ``YYYY-MM-DD-NNN``).
        tarball (`bytes`):
            tar.gz blob from :func:`pack_skill_bundle`.
        sha256_hex (`str`):
            Hex sha256 of ``tarball``; must be exactly 64 lowercase hex
            characters.  Persisted to ``SkillRelease.sha256`` (D4).
        hivecore_type (`str`):
            One of ``SkillRelease.HivecoreType`` values.
        hivecore_tier (`str`):
            One of ``SkillRelease.HivecoreTier`` values.
        for_templates (`list[str] | None`, optional):
            Shell template ids; empty list = universal.
        description (`str`, optional):
            Free-form description.
        tier (`str | None`, optional):
            Release tier; defaults to ``SkillRelease.Tier.BETA``.
        created_by_tenant:
            Authoring tenant (None for platform skills).

    Returns:
        `SkillRelease`:
            The persisted ORM instance, ``is_current=False`` until
            ``promote()`` is called.

    Raises:
        ValueError: ``sha256_hex`` is not a valid 64-character hex string.
        RuntimeError: OSS upload returned False.
    """
    # Lazy backend imports: this function is Django-only — calling it
    # from ECI raises here, which is the intended contract (use the
    # HTTP API instead).
    from django.db import transaction
    from backend.cloud_storage import upload_object
    from execution.models import SkillRelease

    if len(sha256_hex) != 64 or not all(c in "0123456789abcdefABCDEF" for c in sha256_hex):
        raise ValueError(
            f"sha256_hex must be a 64-character hex string, got {sha256_hex!r}"
        )

    key = _skill_oss_key(name, version)
    if not upload_object(key, tarball):
        raise RuntimeError(f"OSS upload failed for {key}")

    with transaction.atomic():
        rel = SkillRelease.objects.create(
            name=name,
            version=version,
            oss_key=key,
            sha256=sha256_hex,  # D4 — 专门列
            tier=tier or SkillRelease.Tier.BETA,
            hivecore_type=hivecore_type,
            hivecore_tier=hivecore_tier,
            for_templates=for_templates or [],
            description=description,
            created_by_tenant=created_by_tenant,
        )
    logger.info(
        "[skill-registry] registered %s@%s tier=%s key=%s sha=%s",
        name, version, rel.tier, key, sha256_hex[:8],
    )
    return rel


# ---------------------------------------------------------------------------
# OSS fetch / install — Task A.3
# ---------------------------------------------------------------------------

def fetch_skill_bundle(
    name: str, *, tier: str = "production",
) -> bytes | None:
    """Look up the current SkillRelease for ``(name, tier)`` and pull
    the tarball from OSS.

    Args:
        name (`str`):
            Skill name (matches ``SkillRelease.name``).
        tier (`str`, optional):
            One of ``production`` / ``beta`` / ``experimental``.
            Defaults to ``production`` (D5).

    Returns:
        `bytes | None`:
            tar.gz bytes, or None if no current row exists for
            ``(name, tier)``, OSS download failed, or the sha256
            of the downloaded blob fails to match
            ``SkillRelease.sha256`` (corruption / mis-upload).
            Verification is skipped when ``rel.sha256`` is empty
            (pre-migration rows).
    """
    from execution.models import SkillRelease

    rel = (
        SkillRelease.objects
        .filter(name=name, tier=tier, is_current=True)
        .first()
    )
    if rel is None:
        logger.warning(
            "[skill-registry] fetch_skill_bundle: no current release for %s (tier=%s)",
            name, tier,
        )
        return None

    from backend.cloud_storage import download_object  # lazy: backend-only
    blob = download_object(rel.oss_key)
    if blob is None:
        logger.warning(
            "[skill-registry] fetch_skill_bundle: OSS download failed for %s key=%s",
            name, rel.oss_key,
        )
        return None

    if rel.sha256:
        actual = hashlib.sha256(blob).hexdigest()
        if actual != rel.sha256:
            logger.error(
                "[skill-registry] sha256 mismatch for %s key=%s "
                "expected=%s actual=%s — discarding",
                name, rel.oss_key, rel.sha256[:8], actual[:8],
            )
            return None
    else:
        logger.debug(
            "[skill-registry] fetch_skill_bundle: sha256 not set for %s, skipping verification",
            name,
        )

    logger.info(
        "[skill-registry] fetched %s (tier=%s, %d bytes)", name, tier, len(blob),
    )
    return blob


def _fetch_skill_bundle_via_http(*, name: str) -> bytes | None:
    """HTTP fallback for fetching a skill bundle from inside the ECI
    orchestrator container (which has no Django ORM).

    Calls ``GET {BACKEND_API_URL}/skills/by-name/{name}/bundle/`` using
    the ``BACKEND_AUTH_TOKEN`` env var. The backend resolves the
    current SkillRelease and streams the tar.gz body. Returns the raw
    bytes on success, ``None`` on any failure (no token, network error,
    404, etc.).
    """
    import os

    base = os.environ.get("BACKEND_API_URL", "")
    token = os.environ.get("BACKEND_AUTH_TOKEN", "")
    if not base or not token:
        logger.warning(
            "[skill-registry] HTTP fetch fallback: missing "
            "BACKEND_API_URL or BACKEND_AUTH_TOKEN",
        )
        return None
    # base may or may not already include /api/v1. Normalize: strip
    # trailing slash, ensure /api/v1 prefix on the bundle path.
    base = base.rstrip("/")
    if base.endswith("/api/v1"):
        url = f"{base}/skills/by-name/{name}/bundle/"
    else:
        url = f"{base}/api/v1/skills/by-name/{name}/bundle/"
    try:
        import httpx
        resp = httpx.get(
            url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "[skill-registry] HTTP fetch %s failed: %s", name, exc,
        )
        return None
    if resp.status_code != 200:
        logger.warning(
            "[skill-registry] HTTP fetch %s: status=%s",
            name, resp.status_code,
        )
        return None
    return resp.content


def install_skill_bundle(
    *, name: str, dest_dir: str, tier: str = "production",
) -> bool:
    """Fetch a skill bundle and extract it to ``dest_dir/{name}/``.

    Args:
        name (`str`):
            Skill name to install.
        dest_dir (`str`):
            Parent directory; ``{name}/`` will be created beneath it
            from the tarball.
        tier (`str`, optional):
            Release tier, default ``production``.

    Returns:
        `bool`:
            True if a skill was extracted, False if no such skill is
            registered, download failed, sha256 verification failed,
            or tarball extraction raised (corrupt archive, disk full,
            etc.).
    """
    # Dual-mode resolution: in a Django context (backend Celery worker)
    # we use ORM + OSS direct; in an ECI orchestrator container (no
    # Django, no backend module) we fall back to the backend HTTP API
    # via the env-provided BACKEND_API_URL + BACKEND_AUTH_TOKEN.
    try:
        from execution.models import SkillRelease  # noqa: F401 (probe only)
        blob = fetch_skill_bundle(name, tier=tier)
    except ModuleNotFoundError:
        blob = _fetch_skill_bundle_via_http(name=name)
    if blob is None:
        return False

    target = os.path.join(dest_dir, name)
    # I-3: install is authoritative — clear any stale install first.
    shutil.rmtree(target, ignore_errors=True)
    os.makedirs(target, exist_ok=True)

    try:
        buf = io.BytesIO(blob)
        with tarfile.open(fileobj=buf, mode="r:gz") as tar:
            # Guard against path traversal: reject absolute paths and any
            # member whose path component is "..".
            # Also scrub ``_meta/`` — that subtree holds audit / preview /
            # test-report files for catalog UI; agents must NOT see it
            # at runtime or it pollutes Claude's context window with
            # provenance metadata.
            safe = []
            for m in tar.getmembers():
                if m.name.startswith("/") or ".." in m.name.split("/"):
                    continue
                # Strip top-level "_meta/" subtree (pack_skill_bundle
                # writes paths relative to the bundle root, so "_meta"
                # is always the first segment).
                parts = m.name.replace("\\", "/").split("/")
                if "_meta" in parts:
                    continue
                safe.append(m)
            # filter="data" is the strictest built-in filter — Python
            # 3.12+ only. The ECI orchestrator image ships Python 3.11,
            # so we fall back to extractall without filter (the manual
            # ``safe`` pre-filter above already rejects path traversal
            # and absolute paths). On 3.12+ we use filter="data" for
            # belt-and-suspenders sanitization.
            import sys as _sys
            if _sys.version_info >= (3, 12):
                tar.extractall(path=target, members=safe, filter="data")
            else:
                tar.extractall(path=target, members=safe)
    except Exception as exc:
        logger.error(
            "[skill-registry] install_skill_bundle: extract failed for %s: %s",
            name, exc,
        )
        return False

    logger.info(
        "[skill-registry] installed %s (tier=%s) -> %s", name, tier, target,
    )
    return True
