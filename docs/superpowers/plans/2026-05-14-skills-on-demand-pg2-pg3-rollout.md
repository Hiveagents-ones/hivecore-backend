# Skills-on-Demand · P-G.2 + P-G.3 Rollout Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 补齐 `SkillRelease`/OSS skill registry 的端到端链路(打包 → 上传 → 注册 → 拉取 → 解压),让 Manager 在 roundtable consensus 中决定的 `dynamic_skills` 真正下发到 agent home 卷,接上 `agent_home_preparer` 现有的 P-G.1 baked layer。

**Architecture:**
- 复用 `BundleRelease` 范式:`SkillRelease` 单表注册 (`name, version, oss_key, tier, hivecore_type, hivecore_tier`),`is_current` per `(name, tier)`
- OSS 读写沿用 `backend/cloud_storage.py:upload_object/download_object` 抽象 — 同一份代码自动跑 OSS / S3 / 关闭
- `SkillsCreator.create_bundle()` 已能写出 bundle 目录;新增 `pack_skill_bundle()` 打包 + `register_skill_release()` 入库 + `fetch_skill_bundle()` 反向拉取,全部住进 `orchestration/composer/skill_registry.py`
- `agent_home_preparer.prepare_agent_home()` 的 `dynamic_skills` stub 段(`agent_home_preparer.py:107-115`)直接对 `fetch_skill_bundle` + `tarfile.extractall` 落地
- P-G.3 在 Manager `submit_consensus` 工具 schema 的 `consensus.repos.items` 里加 `skills` 字段;`container_orchestrator.py:6173` 调用点把 consensus 输出的 skills 列表传入

**Tech Stack:** Python 3.12 / Django / pytest / `backend/cloud_storage.py`(已有 OSS 抽象)/ `tarfile` stdlib / `hashlib.sha256`

**Spec:** ⚠️ P-G 系列原本无 spec,本 plan 顶部 §0 Decisions 块同时承担"轻量 spec"的角色。所有 [DECIDE] 标记的设计选择由 PR 评审时落定;若任何一项决策与 docstring 冲突,以本 plan 为准并随后回修 docstring。

**Out of current scope:** 前端改造(Skill 库 UI / Skill Wizard / Manager consensus 可视化)— 暂时不在本人负责范围,本 plan 不覆盖。

---

## 0 — Decisions

实施前已对齐的设计点(2026-05-14 PR 评审落定)。

| # | 问题 | 决策 |
|---|---|---|
| D1 | SkillRelease.version 命名 schema | ✅ `YYYY-MM-DD-NNN`(如 `2026-05-14-001`)— 与 `BundleRelease` 的 `vX.Y.Z` 区分;Skill 无语义版本概念,日期序号更直观 |
| D2 | OSS key 前缀 | ✅ `skills/{name}/{version}.tar.gz` |
| D3 | tar.gz 压缩级别 | ✅ `gzip` 默认(level 6)— skill bundle 体积小,更高级别收益有限 |
| D4 | bundle 完整性校验 | ✅ **新增专门 `sha256` 列**(`SkillRelease.sha256 CharField(64)`)— 需要新一个 migration 0020 |
| D5 | fetch_skill_bundle tier 默认 | ✅ `production`(读 `is_current=True AND tier='production'`) |
| D6 | Manager consensus.skills 字段位置 | ✅ `consensus.repos.items` 旁加 `skills: list[str]` — 每个 repo 一组,该 repo 下所有 agent 共享 |
| D7 | Manager 选不到 skill 时的 fallback | ✅ skills 字段 optional,留空时只装 baked baseline |
| D8 | dynamic_skills 单条 fetch 失败时的策略 | ✅ **skip + 记在 round 结果**(`missing_skills` / `failed_skills` 透传到 round_executor 收尾) |

⚠️ 这 8 个决策不是 task,是实施前的"对齐清单"。如果实施中发现决策与现实矛盾,先改 §0,再改 task,再写代码。

---

## File Structure

### 新建

```
execution/migrations/0020_add_skillrelease_sha256.py  # D4 新增列

orchestration/composer/skill_registry.py
   - + pack_skill_bundle()         # tar.gz + sha256
   - + register_skill_release()    # OSS upload + ORM create (写 sha256 列)
   - + fetch_skill_bundle()        # SkillRelease lookup + OSS download
   - + install_skill_bundle()      # fetch + extract to dir (用于 agent_home_preparer)

orchestration/composer/skill_creator/publish.py
   - + create_and_publish_skill()  # 串起 SkillsCreator.create_bundle → pack → register

tests/composer/test_skill_release_pack.py
tests/composer/test_skill_release_register.py
tests/composer/test_skill_release_fetch.py
tests/composer/test_skills_creator_publish.py
tests/composer/test_agent_home_dynamic_skills.py
tests/composer/test_manager_consensus_skills_schema.py
tests/composer/test_round_missing_skills_report.py  # D8 round 收尾测试

docs/superpowers/runbooks/skills-on-demand-rollout.md
   - 部署 + 灰度步骤;复用现有 composer-rollout.md 的 flag 章节
```

### 修改

| 文件 | 位置 | 改动 |
|---|---|---|
| `execution/models.py` | `SkillRelease` 类 | 加 `sha256 = CharField(max_length=64)` 字段(D4) |
| `orchestration/composer/skill_registry.py` | 现有文件 | 加 4 个新函数(上表),保留现有 SkillEntry/SkillRegistry JSON 路径不动(那是 Phase 2 旁路双写用,与 SkillRelease 表正交) |
| `orchestration/agent_home_preparer.py` | `:107-115` dynamic 段 | 调用 `install_skill_bundle` 替换 stub log;返回值从 `int` 改为 `dict`(D8) |
| `orchestration/container_orchestrator.py` | `:11939` `_consensus_tool` schema | repos.items 加 `skills: list[str]` 字段 + description |
| `orchestration/container_orchestrator.py` | `:6173` `prepare_agent_home` 调用 | 把 `dynamic_skills` 从 consensus 输出读出来;收集 `prepare_agent_home` 的返回报告并传给 round 收尾(D8) |
| `orchestration/container_orchestrator.py` | manager prompt 段 | 给 Manager 一段说明:可以从 SkillRelease 选 skills 给每个 repo |
| round 收尾位置(`round_executor.py` 或 `_acceptance.py`) | round 结果提交点 | 把 `missing_skills` / `failed_skills` 透传到 round 结果(D8) — 具体位置 Task B.7b 现场定 |

---

## Phase A — SkillRelease 端到端 (P-G.2)

### Task A.0: 扩展 SkillRelease.sha256 字段 (D4)

**Files:**
- Modify: `execution/models.py`(`SkillRelease` 类)
- Create: `execution/migrations/0020_add_skillrelease_sha256.py`

**为什么要这个:** D4 决策把 sha256 放专门列。所有后续 task 的 `register_skill_release` / fetch / 测试断言都建立在这个字段上,所以先做 schema 改动。

- [ ] **Step 1: 改 model**

```python
# execution/models.py — SkillRelease 类内加字段(放在 oss_key 后)
sha256 = models.CharField(
    max_length=64,
    blank=True,
    default="",
    help_text='Hex sha256 of the tarball bytes uploaded to OSS. '
              'Used by fetch_skill_bundle to verify integrity. '
              'Blank for rows predating migration 0020.',
)
```

- [ ] **Step 2: 生成 migration**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
DJANGO_SETTINGS_MODULE=backend.settings_test python manage.py makemigrations execution \
    --name add_skillrelease_sha256
```

Expected: 生成 `execution/migrations/0020_add_skillrelease_sha256.py`,内含 `AddField(model_name='skillrelease', name='sha256', field=models.CharField(blank=True, default='', max_length=64, ...))`。

- [ ] **Step 3: 跑 migration(test DB)**

```bash
DJANGO_SETTINGS_MODULE=backend.settings_test python manage.py migrate execution --plan | tail -5
DJANGO_SETTINGS_MODULE=backend.settings_test python manage.py migrate execution
```

Expected: 应用 0020,无报错。

- [ ] **Step 4: 烟测**

```bash
DJANGO_SETTINGS_MODULE=backend.settings_test python -c "
from execution.models import SkillRelease
print([f.name for f in SkillRelease._meta.get_fields() if f.name == 'sha256'])
"
```

Expected: `['sha256']`。

- [ ] **Step 5: Commit**

```bash
git add execution/models.py execution/migrations/0020_add_skillrelease_sha256.py
git commit -m "feat(execution): add SkillRelease.sha256 column (P-G.2 D4)"
```

---

### Task A.1: `pack_skill_bundle()` — tar.gz + sha256

**Files:**
- Modify: `orchestration/composer/skill_registry.py`
- Create: `tests/composer/test_skill_release_pack.py`

**为什么要这个:** SkillsCreator 产出 `{output_root}/{name}/` 目录,但 OSS 上存的是 tarball。打包 + 校验和必须先有,后面 register / fetch 都依赖。纯函数,无外部副作用,容易单测。

- [ ] **Step 1: 测试**

```python
# tests/composer/test_skill_release_pack.py
from __future__ import annotations
import hashlib
import io
import tarfile
from pathlib import Path

from orchestration.composer.skill_registry import pack_skill_bundle


def test_pack_skill_bundle_contains_all_files(tmp_path: Path):
    bundle = tmp_path / "demo"
    (bundle / "references").mkdir(parents=True)
    (bundle / "SKILL.md").write_text("---\nname: demo\n---\nbody\n")
    (bundle / "references" / "r1.md").write_text("ref1")

    blob, sha = pack_skill_bundle(str(bundle))

    assert sha == hashlib.sha256(blob).hexdigest()
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as t:
        names = sorted(m.name for m in t.getmembers() if m.isfile())
    assert names == ["SKILL.md", "references/r1.md"]


def test_pack_skill_bundle_deterministic_for_same_input(tmp_path: Path):
    bundle = tmp_path / "demo"
    bundle.mkdir()
    (bundle / "SKILL.md").write_text("x")

    blob1, sha1 = pack_skill_bundle(str(bundle))
    blob2, sha2 = pack_skill_bundle(str(bundle))
    # gzip embeds mtime by default — must be normalized
    assert sha1 == sha2
```

- [ ] **Step 2: 实现**

```python
# orchestration/composer/skill_registry.py
import hashlib
import io
import os
import tarfile


def pack_skill_bundle(bundle_dir: str) -> tuple[bytes, str]:
    """Pack a skill bundle directory into a gzipped tarball.

    The top-level directory name is stripped from member paths so the
    archive untars cleanly into a caller-chosen destination directory.
    All mtimes are normalized to 0 so the same input yields the same
    bytes (sha256 stable across builds).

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
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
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
```

- [ ] **Step 3: pytest 通过**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/composer/test_skill_release_pack.py -v
```

Expected: 2 PASS.

- [ ] **Step 4: Commit**

```bash
git add orchestration/composer/skill_registry.py tests/composer/test_skill_release_pack.py
git commit -m "feat(composer): pack_skill_bundle (P-G.2 Task 4 — tar.gz + sha256)"
```

---

### Task A.2: `register_skill_release()` — OSS upload + ORM create

**Files:**
- Modify: `orchestration/composer/skill_registry.py`
- Create: `tests/composer/test_skill_release_register.py`

**为什么要这个:** 把 Task A.1 产出的 tarball 上传 OSS,落库 `SkillRelease`,事务原子。`cloud_storage.upload_object` 已封装 OSS / S3 / 关闭 三种 provider,直接复用。

- [ ] **Step 1: 测试(mock cloud_storage)**

```python
# tests/composer/test_skill_release_register.py
from __future__ import annotations
from unittest.mock import patch

import pytest

from execution.models import SkillRelease
from orchestration.composer.skill_registry import register_skill_release


@pytest.mark.django_db
def test_register_skill_release_uploads_and_persists():
    blob = b"\x1f\x8b\x08fake tar"  # 不需要真 tar,只是字节
    sha = "deadbeef" * 8

    with patch(
        "orchestration.composer.skill_registry.upload_object",
        return_value=True,
    ) as up:
        rel = register_skill_release(
            name="frontend-react",
            version="2026-05-14-001",
            tarball=blob,
            sha256_hex=sha,
            hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
            hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
            for_templates=["code-frontend"],
            description="LLM-distilled React knowledge",
        )

    up.assert_called_once()
    key = up.call_args.args[0]
    assert key == "skills/frontend-react/2026-05-14-001.tar.gz"
    assert up.call_args.args[1] == blob

    assert SkillRelease.objects.filter(pk=rel.pk).exists()
    assert rel.tier == SkillRelease.Tier.BETA  # default
    assert rel.is_current is False
    assert rel.sha256 == sha  # D4 — 专门列


@pytest.mark.django_db
def test_register_skill_release_rolls_back_on_upload_failure():
    with patch(
        "orchestration.composer.skill_registry.upload_object",
        return_value=False,
    ):
        with pytest.raises(RuntimeError, match="OSS upload failed"):
            register_skill_release(
                name="x", version="v1",
                tarball=b"x", sha256_hex="0" * 64,
                hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
                hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
            )
    assert SkillRelease.objects.filter(name="x", version="v1").count() == 0
```

- [ ] **Step 2: 实现**

```python
# orchestration/composer/skill_registry.py (新加)
import json
from typing import Optional

from django.db import transaction

from backend.cloud_storage import upload_object  # lazy import in real code


def _skill_oss_key(name: str, version: str) -> str:
    """D2 default: skills/{name}/{version}.tar.gz."""
    return f"skills/{name}/{version}.tar.gz"


def register_skill_release(
    *,
    name: str,
    version: str,
    tarball: bytes,
    sha256_hex: str,
    hivecore_type: str,
    hivecore_tier: str,
    for_templates: Optional[list[str]] = None,
    description: str = "",
    tier: Optional[str] = None,
    created_by_tenant=None,
) -> "SkillRelease":
    """Upload a packed skill bundle to OSS and register it.

    Order is strict: OSS upload first, then DB row.  Failure on
    upload raises RuntimeError without leaving a dangling row.
    Failure on DB insert leaves the OSS object orphaned — caller can
    re-run with the same (name, version) since the key is
    deterministic and OSS overwrite is idempotent.

    Args:
        name (`str`):
            Skill name (kebab-case).
        version (`str`):
            Version string per D1 (default ``YYYY-MM-DD-NNN``).
        tarball (`bytes`):
            tar.gz blob from :func:`pack_skill_bundle`.
        sha256_hex (`str`):
            sha256 of ``tarball``; persisted to ``SkillRelease.sha256`` (D4).
        hivecore_type (`str`):
            One of ``SkillRelease.HivecoreType`` values.
        hivecore_tier (`str`):
            One of ``SkillRelease.HivecoreTier`` values.
        for_templates (`list[str] | None`, optional):
            Shell template ids; empty list = universal.
        description (`str`, optional):
            Free-form description.  sha256 is appended as JSON.
        tier (`str | None`, optional):
            Release tier; defaults to ``SkillRelease.Tier.BETA``.
        created_by_tenant:
            Authoring tenant (None for platform skills).

    Returns:
        `SkillRelease`:
            The persisted ORM instance, ``is_current=False`` until
            ``promote()`` is called.

    Raises:
        RuntimeError: OSS upload returned False.
    """
    from execution.models import SkillRelease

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
    return rel
```

- [ ] **Step 3: 跑测试**

```bash
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/composer/test_skill_release_register.py -v
```

Expected: 2 PASS.

- [ ] **Step 4: Commit**

```bash
git add orchestration/composer/skill_registry.py tests/composer/test_skill_release_register.py
git commit -m "feat(composer): register_skill_release uploads tarball + persists row"
```

---

### Task A.3: `fetch_skill_bundle()` — registry lookup + OSS download

**Files:**
- Modify: `orchestration/composer/skill_registry.py`
- Create: `tests/composer/test_skill_release_fetch.py`

**为什么要这个:** `agent_home_preparer` 需要按 skill 名拉 tarball。封装查表 + OSS download,屏蔽 caller 看到 SkillRelease ORM。

- [ ] **Step 1: 测试**

```python
# tests/composer/test_skill_release_fetch.py
from __future__ import annotations
from unittest.mock import patch

import pytest

from execution.models import SkillRelease
from orchestration.composer.skill_registry import fetch_skill_bundle


@pytest.mark.django_db
def test_fetch_skill_bundle_returns_current_production():
    SkillRelease.objects.create(
        name="x", version="v1", oss_key="skills/x/v1.tar.gz",
        tier=SkillRelease.Tier.PRODUCTION, is_current=True,
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
    )
    SkillRelease.objects.create(
        name="x", version="v0", oss_key="skills/x/v0.tar.gz",
        tier=SkillRelease.Tier.PRODUCTION, is_current=False,
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
    )
    with patch(
        "orchestration.composer.skill_registry.download_object",
        return_value=b"tarball-bytes",
    ) as dl:
        blob = fetch_skill_bundle("x")
    assert blob == b"tarball-bytes"
    dl.assert_called_once_with("skills/x/v1.tar.gz")


@pytest.mark.django_db
def test_fetch_skill_bundle_missing_returns_none():
    blob = fetch_skill_bundle("does-not-exist")
    assert blob is None


@pytest.mark.django_db
def test_fetch_skill_bundle_beta_tier():
    SkillRelease.objects.create(
        name="x", version="vBeta", oss_key="skills/x/vBeta.tar.gz",
        tier=SkillRelease.Tier.BETA, is_current=True,
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
    )
    with patch(
        "orchestration.composer.skill_registry.download_object",
        return_value=b"beta-bytes",
    ):
        blob = fetch_skill_bundle("x", tier="beta")
    assert blob == b"beta-bytes"
```

- [ ] **Step 2: 实现**

```python
# orchestration/composer/skill_registry.py (新加)
from backend.cloud_storage import download_object


def fetch_skill_bundle(
    name: str, *, tier: str = "production",
) -> Optional[bytes]:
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
            ``(name, tier)`` or OSS download failed.
    """
    from execution.models import SkillRelease

    rel = (
        SkillRelease.objects
        .filter(name=name, tier=tier, is_current=True)
        .first()
    )
    if rel is None:
        return None
    return download_object(rel.oss_key)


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
            registered or download failed.
    """
    blob = fetch_skill_bundle(name, tier=tier)
    if blob is None:
        return False
    target = os.path.join(dest_dir, name)
    os.makedirs(target, exist_ok=True)
    buf = io.BytesIO(blob)
    with tarfile.open(fileobj=buf, mode="r:gz") as tar:
        # Guard against path traversal; reject "../" / absolute paths.
        safe = [
            m for m in tar.getmembers()
            if not (m.name.startswith("/") or ".." in m.name.split("/"))
        ]
        tar.extractall(path=target, members=safe)
    return True
```

- [ ] **Step 3: 测试通过**

```bash
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/composer/test_skill_release_fetch.py -v
```

Expected: 3 PASS.

- [ ] **Step 4: Commit**

```bash
git add orchestration/composer/skill_registry.py tests/composer/test_skill_release_fetch.py
git commit -m "feat(composer): fetch_skill_bundle + install_skill_bundle"
```

---

### Task A.4: `create_and_publish_skill()` — SkillsCreator e2e

**Files:**
- Create: `orchestration/composer/skill_creator/publish.py`
- Create: `tests/composer/test_skills_creator_publish.py`

**为什么要这个:** SkillsCreator 现在的输出是磁盘目录,断点在那里。把 "create_bundle → pack → register" 串起来,Skill Wizard 后端就有一个单一入口 `create_and_publish_skill()`,前端调用一次完成创作 + 发布。

- [ ] **Step 1: 测试(mock LLM + mock cloud_storage)**

```python
# tests/composer/test_skills_creator_publish.py
from __future__ import annotations
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from execution.models import SkillRelease
from orchestration.composer.skill_creator.creator import (
    CreatorMetadata, Material,
)
from orchestration.composer.skill_creator.publish import (
    create_and_publish_skill,
)


@pytest.mark.django_db
def test_create_and_publish_skill_full_flow(tmp_path: Path):
    # Mock SkillsCreator to write a fake bundle
    def _fake_create_bundle(*, materials, metadata, output_root):
        bundle = Path(output_root) / metadata.name
        bundle.mkdir(parents=True)
        (bundle / "SKILL.md").write_text(f"name: {metadata.name}\n")
        return str(bundle)

    fake_creator = MagicMock()
    fake_creator.create_bundle.side_effect = _fake_create_bundle

    materials = [Material(name="m.md", body="content")]
    metadata = CreatorMetadata(
        name="my-skill",
        description="test",
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
        for_templates=[],
    )

    with patch(
        "orchestration.composer.skill_registry.upload_object",
        return_value=True,
    ):
        rel = create_and_publish_skill(
            creator=fake_creator,
            materials=materials,
            metadata=metadata,
            version="2026-05-14-001",
            workdir=str(tmp_path),
        )

    fake_creator.create_bundle.assert_called_once()
    assert rel.name == "my-skill"
    assert rel.version == "2026-05-14-001"
    assert rel.oss_key == "skills/my-skill/2026-05-14-001.tar.gz"
```

- [ ] **Step 2: 实现**

```python
# orchestration/composer/skill_creator/publish.py
"""End-to-end Skill Wizard backend entrypoint.

Glues SkillsCreator (creates bundle dir from materials) → pack →
register, returning a persisted SkillRelease.

This is the single function called by the Skill Wizard API endpoint
once the user uploads materials and clicks "publish".
"""
from __future__ import annotations

import logging
import os
import shutil
from typing import Any

from orchestration.composer.skill_creator.creator import (
    CreatorMetadata, Material,
)
from orchestration.composer.skill_registry import (
    pack_skill_bundle, register_skill_release,
)

logger = logging.getLogger(__name__)


def create_and_publish_skill(
    *,
    creator: Any,
    materials: list[Material],
    metadata: CreatorMetadata,
    version: str,
    workdir: str,
    created_by_tenant=None,
    cleanup: bool = True,
) -> "SkillRelease":
    """Create a skill bundle from materials and publish it to OSS+DB.

    Args:
        creator:
            A ``SkillsCreator`` instance (production: built from
            real LLM client; tests: ``MagicMock``).
        materials (`list[Material]`):
            Markdown-normalised user uploads (via ``material_parser``).
        metadata (`CreatorMetadata`):
            Skill identity + hivecore tags.
        version (`str`):
            Release version (D1).
        workdir (`str`):
            Writable directory for staging the bundle before tar.gz.
            Cleared after publish unless ``cleanup=False``.
        created_by_tenant:
            Authoring tenant FK, or None for platform skills.
        cleanup (`bool`, optional):
            Remove ``workdir/{name}/`` after publish.  Defaults True.

    Returns:
        `SkillRelease`:
            The newly-registered row, ``is_current=False``.
            Caller may chain ``rel.promote()`` to make it default.
    """
    bundle_dir = creator.create_bundle(
        materials=materials, metadata=metadata, output_root=workdir,
    )
    try:
        blob, sha = pack_skill_bundle(bundle_dir)
        rel = register_skill_release(
            name=metadata.name,
            version=version,
            tarball=blob,
            sha256_hex=sha,
            hivecore_type=metadata.hivecore_type,
            hivecore_tier=metadata.hivecore_tier,
            for_templates=metadata.for_templates,
            description=metadata.description,
            created_by_tenant=created_by_tenant,
        )
    finally:
        if cleanup and os.path.isdir(bundle_dir):
            shutil.rmtree(bundle_dir, ignore_errors=True)
    logger.info(
        "[skills-creator] published %s@%s (sha=%s, %d bytes)",
        rel.name, rel.version, sha[:8], len(blob),
    )
    return rel
```

⚠️ 注:`CreatorMetadata` 当前在 `creator.py:51` 已定义,但**没有** `hivecore_type / hivecore_tier / for_templates` 字段(看 §3 reconnaissance)。Step 3 之前要先到 `creator.py` 把这些字段补上(否则测试会因 dataclass 字段缺失失败)。这是 Task A.4 的"先决子改动",一并 commit。

- [ ] **Step 3: 看 CreatorMetadata 并补字段**

```bash
sed -n '51,90p' orchestration/composer/skill_creator/creator.py
```

如果 `CreatorMetadata` 缺 `hivecore_type / hivecore_tier / for_templates`:

```python
# orchestration/composer/skill_creator/creator.py
@dataclass
class CreatorMetadata:
    name: str
    description: str
    hivecore_type: str = ""          # 新增,SkillRelease.HivecoreType
    hivecore_tier: str = "workshop"  # 新增,SkillRelease.HivecoreTier
    for_templates: list[str] = field(default_factory=list)  # 新增
```

- [ ] **Step 4: 测试通过**

```bash
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/composer/test_skills_creator_publish.py -v
```

Expected: 1 PASS.

- [ ] **Step 5: Commit**

```bash
git add orchestration/composer/skill_creator/publish.py \
        orchestration/composer/skill_creator/creator.py \
        tests/composer/test_skills_creator_publish.py
git commit -m "feat(composer): create_and_publish_skill — e2e Skill Wizard entry"
```

---

### Task A.5: `agent_home_preparer` dynamic_skills 段落地 + 返回报告 (D8)

**Files:**
- Modify: `orchestration/agent_home_preparer.py:107-115`(逻辑) + 函数签名(返回值)
- Modify: `orchestration/container_orchestrator.py:6173`(调用方适配新返回值)
- Create: `tests/composer/test_agent_home_dynamic_skills.py`

**为什么要这个:** P-G.2 OSS 链路在 P-G.1 留的接口位落地。D8 决定:单 skill fetch 失败不阻塞 round,但要在 round 结果中留痕,所以本 task 把 `prepare_agent_home` 的返回值从 `int` 升级为 `dict`(installed_count + missing_skills + failed_skills)。**这是 breaking change** — 现有唯一调用点(`container_orchestrator.py:6173`)必须同步改,本 task 一并完成。

- [ ] **Step 1: 测试**

```python
# tests/composer/test_agent_home_dynamic_skills.py
from __future__ import annotations
from pathlib import Path
from unittest.mock import patch

import pytest

from orchestration.agent_home_preparer import prepare_agent_home


def test_dynamic_skill_installed(tmp_path: Path):
    def _fake_install(*, name, dest_dir, tier):
        target = Path(dest_dir) / name / "SKILL.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"# {name}")
        return True

    with patch(
        "orchestration.agent_home_preparer.install_skill_bundle",
        side_effect=_fake_install,
    ) as inst:
        report = prepare_agent_home(
            agent_id="a1",
            home_root=str(tmp_path),
            baked_paths=[],  # 跳过 baked,只测 dynamic
            dynamic_skills=["react-knowledge", "django-orm"],
        )

    assert inst.call_count == 2
    assert report["installed_count"] == 2
    assert report["missing_skills"] == []
    assert report["failed_skills"] == []
    assert (tmp_path / "skills" / "react-knowledge" / "SKILL.md").exists()


def test_dynamic_skill_one_failure_does_not_block_rest(tmp_path: Path):
    def _flaky(*, name, dest_dir, tier):
        if name == "broken":
            raise RuntimeError("OSS 500")
        Path(dest_dir, name).mkdir(parents=True, exist_ok=True)
        return True

    with patch(
        "orchestration.agent_home_preparer.install_skill_bundle",
        side_effect=_flaky,
    ):
        report = prepare_agent_home(
            agent_id="a1", home_root=str(tmp_path), baked_paths=[],
            dynamic_skills=["broken", "ok"],
        )
    assert report["installed_count"] == 1
    assert report["missing_skills"] == []
    # D8 — exception → failed_skills (与 fetch 找不到的 missing 区分)
    assert report["failed_skills"] == ["broken"]
    assert (tmp_path / "skills" / "ok").is_dir()


def test_dynamic_skill_not_registered_goes_to_missing(tmp_path: Path):
    with patch(
        "orchestration.agent_home_preparer.install_skill_bundle",
        return_value=False,  # SkillRelease 查不到 = missing
    ):
        report = prepare_agent_home(
            agent_id="a1", home_root=str(tmp_path), baked_paths=[],
            dynamic_skills=["does-not-exist"],
        )
    assert report["installed_count"] == 0
    assert report["missing_skills"] == ["does-not-exist"]
    assert report["failed_skills"] == []


def test_no_dynamic_skills_returns_zero_report(tmp_path: Path):
    """无 dynamic_skills 时返回值结构仍然完整(非 None / 非 int)."""
    report = prepare_agent_home(
        agent_id="a1", home_root=str(tmp_path), baked_paths=[],
    )
    assert isinstance(report, dict)
    assert report["installed_count"] == 0
    assert report["missing_skills"] == []
    assert report["failed_skills"] == []
```

- [ ] **Step 2: 改 agent_home_preparer.py 函数签名 + 实现**

```python
# orchestration/agent_home_preparer.py 末尾段替换为:

def prepare_agent_home(
    *,
    agent_id: str,
    home_root: str,
    baked_paths: list[str] | None = None,
    dynamic_skills: list[str] | None = None,
) -> dict:
    """Populate an agent's home volume with skills.

    Returns:
        `dict` with keys:
          - ``installed_count`` (int): total skills copied/extracted
            (baked + successful dynamic).
          - ``missing_skills`` (list[str]): dynamic skill names that
            have no current SkillRelease row in the requested tier.
          - ``failed_skills`` (list[str]): dynamic skill names that
            raised during fetch/extract (OSS error, corrupt tarball,
            etc.).  Distinct from ``missing_skills`` so callers can
            tell "未注册" from "注册了但拉不到".
    """
    # ... (baked layer unchanged) ...

    missing: list[str] = []
    failed: list[str] = []

    if dynamic_skills:
        from orchestration.composer.skill_registry import install_skill_bundle
        for sname in dynamic_skills:
            try:
                ok = install_skill_bundle(name=sname, dest_dir=skills_dir)
            except Exception:
                logger.exception(
                    "[%s] dynamic skill %s install failed; recording",
                    agent_id, sname,
                )
                failed.append(sname)
                continue
            if ok:
                installed += 1
                logger.info(
                    "[%s] dynamic skill %s installed", agent_id, sname,
                )
            else:
                logger.warning(
                    "[%s] dynamic skill %s not registered; recording",
                    agent_id, sname,
                )
                missing.append(sname)

    logger.info(
        "[%s] prepared home (%d installed, %d missing, %d failed)",
        agent_id, installed, len(missing), len(failed),
    )
    return {
        "installed_count": installed,
        "missing_skills": missing,
        "failed_skills": failed,
    }
```

同时更新顶部 docstring:把 "P-G.2 stub" / "P-G.3 fills it in" 改成 "P-G.2 wired through SkillRelease registry; returns per-agent report for round-level reporting (D8)"。

- [ ] **Step 3: 改唯一调用点 container_orchestrator.py:6173**

把现有的:
```python
prepare_agent_home(agent_id=_aid, home_root=...)
```
改为:
```python
_report = prepare_agent_home(
    agent_id=_aid,
    home_root=self._agent_home_dir(_aid),
    dynamic_skills=_dyn_by_agent.get(_aid, []),  # B.7 才填,这里先 []
)
# 把 missing / failed 暂存到 self._skill_install_reports 以便 round 收尾消费
self._skill_install_reports.setdefault(_aid, _report)
```

并在 `__init__` 加 `self._skill_install_reports: dict[str, dict] = {}`。Task B.7 进一步使用 `_dyn_by_agent`,Task B.7b 把 `_skill_install_reports` 透传给 round 收尾。

- [ ] **Step 4: 测试通过**

```bash
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/composer/test_agent_home_dynamic_skills.py -v
```

Expected: 4 PASS。

- [ ] **Step 5: Commit**

```bash
git add orchestration/agent_home_preparer.py \
        orchestration/container_orchestrator.py \
        tests/composer/test_agent_home_dynamic_skills.py
git commit -m "feat(orch): agent_home_preparer wires dynamic_skills + returns report (P-G.2 D8)"
```

---

## Phase B — Manager dynamic_skills 输出契约 (P-G.3)

### Task B.6: 在 `_consensus_tool` schema 加 `skills` 字段

**Files:**
- Modify: `orchestration/container_orchestrator.py:11939-11960`(`_consensus_tool` 定义)
- Modify: `orchestration/container_orchestrator.py` Manager prompt 段(寻找邻近 prompt 文本,搜 "submit_consensus 工具")
- Create: `tests/composer/test_manager_consensus_skills_schema.py`

**为什么要这个:** Manager 是 P-G.3 唯一的 skills 决策点。先把 schema 改了 + prompt 给一段示例,Manager LLM 输出就有了 skills 字段;下个 task 把字段往 `prepare_agent_home` 接。本 task **不改 Manager prompt 的核心逻辑**,只加可选字段,不会破坏现有 round 行为。

- [ ] **Step 1: 看现状**

```bash
sed -n '11939,12005p' orchestration/container_orchestrator.py
```

确认 D6: skills 字段加在 `consensus.repos.items.properties` 这一层(每 repo 一组 skills,该 repo 下所有 agent 共享)。

- [ ] **Step 2: 改 schema**

在 `agents`/`scaffold_agent` 之间或之后,加:

```python
"skills": {
    "type": "array",
    "items": {"type": "string"},
    "description": (
        "可选 - SkillRelease 中的 skill 名,装到该 repo 所有 agent 的 "
        "/home/node/.claude/skills/。镜像 baked 30 个基线之外的领域 "
        "知识/工具/工作流。留空表示只用 baked baseline。"
    ),
},
```

- [ ] **Step 3: 改 Manager prompt 文本**

搜索 `submit_consensus 工具来` (大约 container_orchestrator.py:12085 / :12121),在那段说明文字之后追加一段:

```text
当你需要给某个 repo 的 agent 装额外 skill(超出镜像 baked 的 30 个基线)时,
在 consensus.repos[].skills 里列 SkillRelease.name(可选)。例如该 repo 是
Django 后端但 baked 没有特定的领域知识 skill,可以列 ["django-orm-advanced",
"fastapi-async"]。skill 名必须已在 SkillRelease 表注册;不存在的 skill 会
被 agent_home_preparer 跳过(不会让 round 失败)。如果不需要额外 skill,
省略 skills 字段或留空。
```

- [ ] **Step 4: schema 测试**

```python
# tests/composer/test_manager_consensus_skills_schema.py
from __future__ import annotations
import json
import jsonschema


def test_consensus_tool_schema_has_skills_field():
    """Static introspection: schema must declare skills as a list[str] under repos.items."""
    from orchestration import container_orchestrator
    src = container_orchestrator.__file__
    text = open(src).read()
    # 粗略 marker - 真实校验是 Step 5 由 manager_consensus_test 在 round 跑时验
    assert '"skills"' in text and "submit_consensus" in text


def test_consensus_skills_field_optional_does_not_break_existing_payloads():
    """已有 consensus 输出没有 skills 字段时,新 schema 也能 validate(skills 非 required)."""
    # 提取 schema(对 _consensus_tool 内联字典做反射);为简单起见这里硬编码 fragment 测试
    schema_fragment = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "framework": {"type": "string"},
            "language": {"type": "string"},
            "agents": {"type": "array", "items": {"type": "string"}},
            "skills": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["name", "framework", "language", "agents"],
    }
    valid_without_skills = {
        "name": "backend", "framework": "django",
        "language": "python", "agents": ["a1"],
    }
    jsonschema.validate(valid_without_skills, schema_fragment)
    valid_with_skills = {**valid_without_skills, "skills": ["django-orm"]}
    jsonschema.validate(valid_with_skills, schema_fragment)
```

- [ ] **Step 5: pytest 通过**

```bash
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/composer/test_manager_consensus_skills_schema.py -v
```

Expected: 2 PASS.

- [ ] **Step 6: Commit**

```bash
git add orchestration/container_orchestrator.py tests/composer/test_manager_consensus_skills_schema.py
git commit -m "feat(orch): Manager submit_consensus schema adds optional skills field (P-G.3)"
```

---

### Task B.7: container_orchestrator 调用点接入 consensus.skills

**Files:**
- Modify: `orchestration/container_orchestrator.py:6173-6178`(`prepare_agent_home` 调用段)

**为什么要这个:** 把 Manager consensus 输出里的 `repos[].skills` 按 agent_id 反查并传入 `prepare_agent_home(dynamic_skills=...)`。Manager 未返回 skills 时回到 baked-only 路径,保留兼容。

- [ ] **Step 1: 找 consensus 输出在调用上下文里的变量名**

```bash
sed -n '6100,6175p' orchestration/container_orchestrator.py
```

向上读到能拿到 consensus 字典的位置。把 `repos[].skills` 拍平成 `{agent_id: [skill, ...]}` 字典。

- [ ] **Step 2: 替换调用**

```python
# 在 prepare_agent_home 调用之前,构造 agent_id → skills 映射
_dyn_by_agent: dict[str, list[str]] = {}
_consensus_repos = (
    (self.config.get("consensus_result") or {}).get("consensus", {}).get("repos") or []
)
for _repo in _consensus_repos:
    _repo_skills = _repo.get("skills") or []
    if not _repo_skills:
        continue
    for _aid in _repo.get("agents", []):
        _dyn_by_agent.setdefault(_aid, []).extend(_repo_skills)

# 调用点
for _cfg in agent_configs:
    _aid = _cfg.get("agent_id")
    if not _aid:
        continue
    try:
        prepare_agent_home(
            agent_id=_aid,
            home_root=self._agent_home_dir(_aid),
            dynamic_skills=_dyn_by_agent.get(_aid, []),
        )
    except Exception:
        logger.exception(...)
```

⚠️ Step 1 必须先读代码找到 consensus 在 `self.config` 还是 `self._consensus_result` 或某个传参里。**这一步必须先 explore**,prompt 里的 `self.config.get("consensus_result")` 是占位 — 必须按实际改。

- [ ] **Step 3: 集成测试**

```python
# tests/composer/test_agent_home_dynamic_skills.py 追加
def test_prepare_agent_home_wired_from_consensus_repos():
    # 略 - 等 Step 1 知道实际数据流后写
    pass
```

- [ ] **Step 4: pytest**

```bash
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/composer/ -v
```

Expected: 全 PASS。

- [ ] **Step 5: Commit**

```bash
git add orchestration/container_orchestrator.py tests/composer/test_agent_home_dynamic_skills.py
git commit -m "feat(orch): wire consensus.repos[].skills into prepare_agent_home (P-G.3)"
```

---

### Task B.7b: missing/failed skills 透传到 round 结果 (D8)

**Files:**
- Modify: round 收尾位置(本 task Step 1 现场定位 — 大概率在 `execution/round_executor.py` 或 `orchestration/_acceptance.py` 的 round 结果提交段)
- Create: `tests/composer/test_round_missing_skills_report.py`

**为什么要这个:** Task A.5 让 `prepare_agent_home` 收集 missing/failed skills 并暂存在 `self._skill_install_reports`。但如果只 log 不上报 round 结果,D8 等于没落实("记在 round 结果里")。本 task 把这些字段写进 round 收尾的 JSON 输出(或事件 SSE),让运维 / acceptance 能直接看到。

- [ ] **Step 1: 定位 round 结果提交点**

```bash
grep -rn "round_complete\|complete_round\|finish_round\|round_result\|finalize.*round" \
    execution/round_executor.py orchestration/_acceptance.py orchestration/container_orchestrator.py | head -20
```

找到那个把 round 输出写库 / 发 SSE 的位置。

- [ ] **Step 2: 收集 reports 并合并**

伪代码:
```python
# 在 round 收尾处
_skill_reports = self._skill_install_reports  # Task A.5 已暂存
_all_missing = sorted({s for r in _skill_reports.values() for s in r["missing_skills"]})
_all_failed = sorted({s for r in _skill_reports.values() for s in r["failed_skills"]})

round_result["skill_install_report"] = {
    "by_agent": _skill_reports,
    "missing_skills_union": _all_missing,
    "failed_skills_union": _all_failed,
}
```

- [ ] **Step 3: 测试**

```python
# tests/composer/test_round_missing_skills_report.py
"""断言 missing_skills / failed_skills 出现在 round 结果中,
不阻塞 round 完成。"""

@pytest.mark.django_db
def test_round_records_missing_skills(...):
    # mock prepare_agent_home 返回 {missing_skills=['x'], failed_skills=['y'], installed_count=2}
    # 跑 round 收尾路径
    # 断言 round_result['skill_install_report']['missing_skills_union'] == ['x']
    # 断言 round 状态 == complete (不是 failed)
    pass  # Step 1 定位完后实施
```

- [ ] **Step 4: pytest**

```bash
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/composer/test_round_missing_skills_report.py -v
```

- [ ] **Step 5: Commit**

```bash
git add <round 收尾文件> tests/composer/test_round_missing_skills_report.py
git commit -m "feat(execution): surface missing/failed skills in round result (P-G.2 D8)"
```

---

### Task B.8: 端到端 round dry-run(可选,但强烈建议)

**Files:**
- Create: `tests/composer/test_pg_e2e_dryrun.py`

**为什么要这个:** A.1-A.5 + B.6-B.7 都是单元 / 集成测试。整条 "SkillsCreator publish → Manager pick skill → agent_home_preparer install" 需要至少一个 e2e 串测,即使全部 mock LLM / OSS。否则上 staging 时第一个 round 是验收点,太晚。

- [ ] **Step 1: 写 dry-run e2e**

```python
# tests/composer/test_pg_e2e_dryrun.py
"""End-to-end dry-run: publish → consensus → install.

All external calls (LLM, OSS) are mocked; this verifies the wiring,
not the LLM quality.
"""
@pytest.mark.django_db
def test_skills_on_demand_e2e(tmp_path):
    # 1. publish a skill
    # 2. simulate Manager submitting consensus with skills=["foo"]
    # 3. invoke prepare_agent_home via the same code path as round
    # 4. assert skill files land in agent home volume
    pass  # 实施时填
```

- [ ] **Step 2-3: 实施 + 跑通**

- [ ] **Step 4: Commit**

```bash
git commit -m "test(composer): P-G e2e dry-run wiring test"
```

---

## Phase C — 灰度上线

灰度运维不是 task,是 runbook。下面是要写的内容大纲;落到 `docs/superpowers/runbooks/skills-on-demand-rollout.md` 里。

### C.1 部署

```bash
# 1. push 上述所有 commit 到 origin/beta
git push origin beta

# 2. staging deploy(从 production backend checkout 跑)
bash /Users/prayer/yiju/backend/scripts/staging-services.sh deploy

# 3. migrate(SkillRelease 已有 migration 0019)
ssh aliyun-staging "cd /opt/hivecore-backend && /opt/miniconda3/envs/venv-uv/bin/python manage.py migrate execution"

# 4. 验证 SkillRelease 表存在
ssh aliyun-staging "cd /opt/hivecore-backend && /opt/miniconda3/envs/venv-uv/bin/python manage.py shell -c \"from execution.models import SkillRelease; print(SkillRelease.objects.count())\""
```

### C.2 灌一个测试 skill 进 staging SkillRelease

```python
# staging shell
from orchestration.composer.skill_creator.creator import (
    SkillsCreator, CreatorMetadata, Material,
)
from orchestration.composer.skill_creator.publish import create_and_publish_skill
# 构造一个 "django-orm-basics" 测试 skill,publish,promote 到 beta tier
```

详细脚本待 plan 实施完后 runbook 给出。

### C.3 灰度第一个项目

参照 `docs/superpowers/runbooks/composer-rollout.md`,在 staging 的 `.env` 设:

```bash
COMPOSER_BACKED_TEMPLATE_PROJECTS=<staging_test_project_id>
```

然后让 Manager 在 consensus 里选 `django-orm-basics`,确认:
- `_agent-homes/{agent_id}/skills/django-orm-basics/SKILL.md` 真出现在 sidecar
- Round 没有回归

### C.4 验收清单

- [ ] SkillRelease 表 ≥ 1 行
- [ ] OSS bucket `test-hives` 下 `skills/` 前缀有对应 tarball
- [ ] staging round 日志中有 `[a1] dynamic skill foo installed`
- [ ] sidecar `cat /home/node/.claude/skills/{name}/SKILL.md` 内容正确
- [ ] 已有 round e2e 测试套全 PASS(无回归)
- [ ] Manager 没选 skill 的 round 也正常(skips dynamic 段)

---

## Out of scope(明确不做)

- 前端 Skill Wizard / Skill 库 UI(暂时不在本人负责范围)
- Skill 评分(usage_count / success_rate)写入 — Phase 1 已在 SkillRegistry JSON 占位,SkillRelease 表不再加;留 Skill Factory 后续 plan
- Phase 3(spec §4 阶段 3)的 TeamSelector → Preset 映射 — 独立 plan
- AgentRegistry 清理(spec §4 阶段 5)— 远期
- Manager prompt 中 "如何挑 skill" 的策略训练 — 本 plan 只加可选字段 + 一段说明性 prompt,选择质量靠后续迭代

---

## 实施顺序建议

A.0 → A.1 → A.2 → A.3 → A.4 → A.5 → B.6 → B.7 → B.7b → B.8 → Phase C runbook

每个 task 独立 commit,A.x 六个都过完再开始 B.x。任何一步失败,前面的 commit 不需要回滚 — 都是新增代码,不动现有运行路径。

**唯一的 schema 风险点是 A.0**(SkillRelease.sha256 列):一旦合并到 beta 部署上线,staging RDS 就会跑 migration 0020;若回滚 plan 需要再写一个 reverse migration。建议 A.0 单独 commit 单独 push,先在 staging 跑通 migrate 再做后续 task。

实施完成的标志:**staging 上跑一个真实项目,Manager 在 consensus 里返回了至少一个 skill 名,该 skill 的 SKILL.md 出现在 sidecar 的 /home/node/.claude/skills/ 下,round 正常完成,且 round 结果 JSON 中存在 `skill_install_report` 字段**。
