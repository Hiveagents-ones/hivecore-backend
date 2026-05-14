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
import tarfile
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable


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
