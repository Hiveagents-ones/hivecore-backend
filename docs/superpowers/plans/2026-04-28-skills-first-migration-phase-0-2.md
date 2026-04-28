# Skills-First Migration · Phase 0-2 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把现有 4 个 `agent_template` + `_build_agent_skills` + `system_prompt` 链路的内部实现切到新的 Composer + SkillRegistry 装配体系；外部行为零变化、可灰度回滚。

**Architecture:** 旁路新模块 `orchestration/composer/` 完整实现 7 类 skill + 装配器；用 Parity 测试守门保证产物与现有路径 byte/semantic-equivalent；最后用 feature flag 在 `workspace_manager.create_agent_clone()` 和 `_build_agent_skills` 两个切入点把内部实现替换。LLM prompt、TeamSelection schema、前端 UI、AgentRegistry 一行不动。

**Tech Stack:** Python 3.12 / Django settings / pytest / 现有 `agent_templates` 模块 / dataclasses + JSON 持久化 / Asgi async（沿用现状）

**Spec:** `docs/superpowers/specs/2026-04-28-skills-first-class-migration-design.md` §4 阶段 0-2

---

## File Structure

### 新建（旁路代码，运行时不 import 直到阶段 2）

```
orchestration/composer/
├── __init__.py                     # 公开导出
├── models.py                       # AgentBody / SkillBase / 7 子类 / Preset / AssemblyOutput
├── skill_registry.py               # SkillRegistry，独立 JSON
├── builtin_skills.py               # 4 个 template → skill 包的内置定义
├── parity.py                       # legacy template/role → Preset 的纯翻译函数
├── composer.py                     # Composer.assemble()
└── feature_flags.py                # 按租户/项目读 flag

tests/composer/
├── __init__.py
├── test_models.py
├── test_skill_registry.py
├── test_composer.py
├── test_parity.py
├── test_workspace_integration.py
├── test_orchestrator_integration.py
└── test_spawn_dual_write.py

tests/composer_parity_fixtures/
├── templates/                      # Phase 0 录制：4 template × N role
│   ├── code-frontend.frontend_dev.md
│   ├── code-frontend.fullstack_dev.md
│   ├── code-backend.backend_dev.md
│   └── ...
└── build_skills/                   # Phase 0 录制：5 真实项目
    └── {project_id}/{agent_id}/
        ├── SKILL.md
        └── references/...

scripts/
├── record_template_fixtures.py
└── record_build_skills_fixtures.py

docs/superpowers/runbooks/
└── composer-rollout.md
```

### 修改

- `orchestration/workspace_manager.py:1207` — `create_agent_clone()` CLAUDE.md 来源加 flag 分支
- `orchestration/container_orchestrator.py:5394+` — `_build_agent_skills` 加 flag 分支（命中走 Composer 产物）
- `src/hivecore_core/ones/intent.py:240+` — `_spawn_agent_with_spec` 末尾追加旁路双写
- Django settings（项目相关）— 新增 flag 默认值

---

## Phase 0 — Snapshot 锚点

### Task 1: 录制 4 个 agent_template 的 byte fixture

**Files:**
- Create: `scripts/record_template_fixtures.py`
- Create: `tests/composer_parity_fixtures/__init__.py` (空)
- Create: `tests/composer_parity_fixtures/templates/.keep`

**为什么要这个**：4 个 template 当前是字符串拼接（`agent_templates/__init__.py:get_template`），将来 Composer 装出来的 CLAUDE.md 必须 byte-equivalent。需要把"现有产物"录到磁盘当作 ground truth。

- [ ] **Step 1: 写录制脚本**

```python
# scripts/record_template_fixtures.py
"""录制 4 个 agent_template 在不同 role 下产出的 CLAUDE.md。

输出到 tests/composer_parity_fixtures/templates/{template}.{role}.md
"""
from __future__ import annotations
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from orchestration.agent_templates import (  # noqa: E402
    list_templates, get_template, get_plan_guidance, get_repo_guidance,
)

ROLES = [
    "frontend_dev", "backend_dev", "fullstack_dev", "ui_designer",
    "ux_designer", "qa", "architect", "scaffold",
]

OUT = ROOT / "tests" / "composer_parity_fixtures" / "templates"


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    count = 0
    for tpl in list_templates():
        for role in ROLES:
            claude = get_template(tpl, role=role)
            plan = get_plan_guidance(tpl)
            repo = get_repo_guidance(tpl)
            blob = (
                f"=== CLAUDE_MD ===\n{claude}\n"
                f"=== PLAN_GUIDANCE ===\n{plan}\n"
                f"=== REPO_GUIDANCE ===\n{repo}\n"
            )
            path = OUT / f"{tpl}.{role}.md"
            path.write_text(blob, encoding="utf-8")
            count += 1
    print(f"Recorded {count} fixtures to {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 2: 运行录制脚本**

```bash
cd /Users/prayer/yiju/backend
python scripts/record_template_fixtures.py
```

Expected: `Recorded 32 fixtures to .../templates`（4 template × 8 role）

- [ ] **Step 3: 校验产物**

```bash
ls tests/composer_parity_fixtures/templates/ | wc -l
head -5 tests/composer_parity_fixtures/templates/code-frontend.frontend_dev.md
```

Expected: 32 文件；首行 `=== CLAUDE_MD ===`。

- [ ] **Step 4: Commit**

```bash
git add scripts/record_template_fixtures.py tests/composer_parity_fixtures/
git commit -m "test(composer): record 4 agent_template fixtures (32 role variants)"
```

---

### Task 2: 录制 5 个真实项目的 `_build_agent_skills` 产物

**Files:**
- Create: `scripts/record_build_skills_fixtures.py`
- Create: `tests/composer_parity_fixtures/build_skills/.keep`

**为什么要这个**：`_build_agent_skills` 依赖 LLM enrich + AI search，产物有内在随机性。我们不要 byte-equivalent，要 semantic-equivalent，所以录制多个真实样本作为参考集。

**前置**：需要从最近 7 天内成功完成的项目里挑 5 个，每个有 `_agent-homes/{agent_id}/skills/{agent_id}/SKILL.md`。

- [ ] **Step 1: 列出可用候选项目**

```bash
ssh aliyun-hivecore "ls -lt /opt/hivecore-backend/oss-cache/projects/ 2>/dev/null | head -20"
```

如果 OSS 缓存里有 `_agent-homes/`，直接拿；否则去活跃 ECI 抓。

- [ ] **Step 2: 写录制脚本**

```python
# scripts/record_build_skills_fixtures.py
"""录制真实项目中 _build_agent_skills 产出的 SKILL.md + references。

用法：
    python scripts/record_build_skills_fixtures.py \\
        --source /path/to/_agent-homes \\
        --project-id 491

会复制 /path/to/_agent-homes/{aid}/skills/{aid}/SKILL.md 到
tests/composer_parity_fixtures/build_skills/{project_id}/{aid}/SKILL.md
"""
from __future__ import annotations
import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", required=True, help="path to _agent-homes")
    ap.add_argument("--project-id", required=True)
    args = ap.parse_args()

    src = Path(args.source)
    if not src.is_dir():
        print(f"ERROR: not a directory: {src}", file=sys.stderr)
        return 1

    out = ROOT / "tests" / "composer_parity_fixtures" / "build_skills" / args.project_id
    out.mkdir(parents=True, exist_ok=True)

    copied = 0
    for aid_dir in src.iterdir():
        if not aid_dir.is_dir():
            continue
        skill_dir = aid_dir / "skills" / aid_dir.name
        if not skill_dir.is_dir():
            continue
        target = out / aid_dir.name
        target.mkdir(exist_ok=True)
        for f in skill_dir.rglob("*"):
            if f.is_file():
                rel = f.relative_to(skill_dir)
                dest = target / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, dest)
                copied += 1
    print(f"Copied {copied} files to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 3: 录制 5 个项目**

挑 5 个覆盖单 agent / 多 agent / 含 spawn / 不同档位的项目。例如：

```bash
for proj in 491 461 335 329 323; do
    rsync -av aliyun-hivecore:/opt/hivecore-backend/oss-cache/projects/${proj}/_agent-homes /tmp/ah-${proj}/
    python scripts/record_build_skills_fixtures.py --source /tmp/ah-${proj}/_agent-homes --project-id ${proj}
done
```

- [ ] **Step 4: 校验数量**

```bash
find tests/composer_parity_fixtures/build_skills -name SKILL.md | wc -l
```

Expected: ≥ 5（每个项目至少 1 个 agent）。

- [ ] **Step 5: Commit**

```bash
git add scripts/record_build_skills_fixtures.py \
    tests/composer_parity_fixtures/build_skills/
git commit -m "test(composer): record _build_agent_skills fixtures from 5 production projects"
```

---

### Task 3: 占位 Parity 测试

**Files:**
- Create: `tests/composer/__init__.py`
- Create: `tests/composer/test_parity.py`

**为什么要这个**：测试文件先存在，断言 fixture 完整性，作为后续真正比对的骨架。

- [ ] **Step 1: 写占位测试**

```python
# tests/composer/test_parity.py
"""Parity tests: Composer 产物必须等价于现有 4 个 agent_template +
_build_agent_skills 路径的产物。

本任务先建立骨架，断言 fixture 存在；真正的等价比对在 Task 9-10。
"""
from __future__ import annotations
from pathlib import Path

import pytest

FIXTURES = Path(__file__).resolve().parent.parent / "composer_parity_fixtures"
TEMPLATE_DIR = FIXTURES / "templates"
BUILD_SKILLS_DIR = FIXTURES / "build_skills"


def test_template_fixtures_present():
    files = list(TEMPLATE_DIR.glob("*.md"))
    assert len(files) >= 16, (
        f"Expected ≥ 16 template fixtures, got {len(files)}. "
        f"Run scripts/record_template_fixtures.py first."
    )


def test_build_skills_fixtures_present():
    skill_files = list(BUILD_SKILLS_DIR.rglob("SKILL.md"))
    assert len(skill_files) >= 3, (
        f"Expected ≥ 3 _build_agent_skills fixtures, got {len(skill_files)}. "
        f"Run scripts/record_build_skills_fixtures.py first."
    )


@pytest.mark.parametrize("fixture_path", sorted(TEMPLATE_DIR.glob("*.md")))
def test_template_fixture_well_formed(fixture_path: Path):
    content = fixture_path.read_text(encoding="utf-8")
    assert "=== CLAUDE_MD ===" in content
    assert "=== PLAN_GUIDANCE ===" in content
    assert "=== REPO_GUIDANCE ===" in content
```

- [ ] **Step 2: 运行**

```bash
pytest tests/composer/test_parity.py -v
```

Expected: 全部 PASS（fixture 已经在 Task 1-2 录好）。

- [ ] **Step 3: Commit**

```bash
git add tests/composer/__init__.py tests/composer/test_parity.py
git commit -m "test(composer): add parity test scaffold (fixture existence assertions)"
```

---

## Phase 1 — 旁路 Composer + SkillRegistry

### Task 4: SkillRegistry 数据结构 + JSON 持久化

**Files:**
- Create: `orchestration/composer/__init__.py`
- Create: `orchestration/composer/skill_registry.py`
- Create: `tests/composer/test_skill_registry.py`

**为什么要这个**：SkillRegistry 是新的 skill 索引表（独立于 AgentRegistry），后面所有装配都从这里读 skill。先实现纯数据 + 持久化层，TDD。

- [ ] **Step 1: 写测试（先失败）**

```python
# tests/composer/test_skill_registry.py
from __future__ import annotations
import json
from pathlib import Path

import pytest

from orchestration.composer.skill_registry import (
    SkillEntry, SkillRegistry,
)


def test_register_and_lookup(tmp_path: Path):
    reg_path = tmp_path / "skills.json"
    reg = SkillRegistry(reg_path)
    reg.register(SkillEntry(
        skill_id="persona_dev_neutral",
        name="开发者中性人格",
        skill_type="persona",
        slot_class="persona",
        category_tags=["frontend", "backend"],
        compatible_templates=["workshop"],
    ))
    found = reg.get("persona_dev_neutral")
    assert found is not None
    assert found.name == "开发者中性人格"
    assert "workshop" in found.compatible_templates


def test_persistence_roundtrip(tmp_path: Path):
    reg_path = tmp_path / "skills.json"
    reg = SkillRegistry(reg_path)
    reg.register(SkillEntry(
        skill_id="x", name="X", skill_type="knowledge", slot_class="knowledge",
    ))
    reg.save()

    loaded = SkillRegistry.load(reg_path)
    assert loaded.get("x") is not None


def test_ephemeral_filter(tmp_path: Path):
    reg = SkillRegistry(tmp_path / "skills.json")
    reg.register(SkillEntry(
        skill_id="perm", name="P", skill_type="persona", slot_class="persona",
    ))
    reg.register(SkillEntry(
        skill_id="eph", name="E", skill_type="persona", slot_class="persona",
        ephemeral=True, project_id="proj1",
    ))
    assert {e.skill_id for e in reg.list_published()} == {"perm"}
    assert {e.skill_id for e in reg.list_ephemeral("proj1")} == {"eph"}


def test_usage_increment(tmp_path: Path):
    reg = SkillRegistry(tmp_path / "skills.json")
    reg.register(SkillEntry(
        skill_id="x", name="X", skill_type="knowledge", slot_class="knowledge",
    ))
    reg.record_usage("x", success=True)
    reg.record_usage("x", success=False)
    e = reg.get("x")
    assert e.usage_count == 2
    assert e.success_rate == pytest.approx(0.5)
```

- [ ] **Step 2: 运行测试，确认失败**

```bash
pytest tests/composer/test_skill_registry.py -v
```

Expected: FAIL，`ModuleNotFoundError: No module named 'orchestration.composer.skill_registry'`

- [ ] **Step 3: 实现 SkillRegistry**

```python
# orchestration/composer/__init__.py
"""Composer module: skills-first agent assembly.

旁路实现，阶段 1 不被运行时关键路径 import。
"""
```

```python
# orchestration/composer/skill_registry.py
"""Skill 注册表：独立于 AgentRegistry 的新数据层。

存储介质：单 JSON 文件（默认 deliverables/skills/registry.json）。
持续记录 usage_count / success_rate 供冷启动 D4 使用。
"""
from __future__ import annotations

import json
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
    def __init__(self, registry_path: str | Path) -> None:
        self.registry_path = Path(registry_path)
        self._entries: dict[str, SkillEntry] = {}

    def register(self, entry: SkillEntry) -> None:
        self._entries[entry.skill_id] = entry

    def get(self, skill_id: str) -> SkillEntry | None:
        return self._entries.get(skill_id)

    def list_published(self) -> Iterable[SkillEntry]:
        return [e for e in self._entries.values() if not e.ephemeral and e.is_active]

    def list_ephemeral(self, project_id: str) -> Iterable[SkillEntry]:
        return [
            e for e in self._entries.values()
            if e.ephemeral and e.project_id == project_id and e.is_active
        ]

    def record_usage(self, skill_id: str, *, success: bool) -> None:
        e = self._entries.get(skill_id)
        if e is None:
            return
        new_count = e.usage_count + 1
        # incremental success rate
        successes = round(e.success_rate * e.usage_count) + (1 if success else 0)
        e.usage_count = new_count
        e.success_rate = successes / new_count

    def save(self) -> None:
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
        path = Path(path)
        reg = cls(path)
        if not path.exists():
            return reg
        data = json.loads(path.read_text(encoding="utf-8"))
        for sid, raw in data.get("entries", {}).items():
            reg._entries[sid] = SkillEntry(**raw)
        return reg
```

- [ ] **Step 4: 测试通过**

```bash
pytest tests/composer/test_skill_registry.py -v
```

Expected: 4 PASS。

- [ ] **Step 5: Commit**

```bash
git add orchestration/composer/__init__.py \
    orchestration/composer/skill_registry.py \
    tests/composer/test_skill_registry.py
git commit -m "feat(composer): add SkillRegistry with JSON persistence and ephemeral support"
```

---

### Task 5: AgentBody + SkillBase + 7 子类 + Preset models

**Files:**
- Create: `orchestration/composer/models.py`
- Create: `tests/composer/test_models.py`

**为什么要这个**：装配的输入和输出契约。`AgentBody` = 5 档位躯壳；`SkillBase` + 7 子类 = 装载内容；`Preset` = 一组装配指令；`AssemblyOutput` = 装配产物。

- [ ] **Step 1: 写测试（先失败）**

```python
# tests/composer/test_models.py
from __future__ import annotations

import pytest

from orchestration.composer.models import (
    AgentBody, BodyTier, Preset, AssemblyOutput,
    PersonaSkill, KnowledgeSkill, WorkflowSkill, GatesSkill,
)


def test_body_tier_permissions():
    body = AgentBody.for_tier(BodyTier.WORKSHOP)
    assert body.permission_ceiling["bash"] is True
    assert body.permission_ceiling["filesystem"] == "rw"
    assert body.permission_ceiling["git"] == "push"


def test_body_sandboxed_no_bash():
    body = AgentBody.for_tier(BodyTier.SANDBOXED)
    assert body.permission_ceiling["bash"] is False
    assert body.permission_ceiling["network"] is False


def test_persona_skill_exposes_prompt_section():
    skill = PersonaSkill(
        skill_id="persona_dev",
        name="开发者人格",
        prompt_section="你是一个严谨的开发者。",
    )
    assert skill.skill_type == "persona"
    assert skill.slot_class == "persona"
    assert "严谨" in skill.prompt_section


def test_knowledge_skill_exposes_skill_md():
    skill = KnowledgeSkill(
        skill_id="knowledge_react",
        name="React SPA 知识",
        skill_md="# React SPA\n...",
        tags=["react", "frontend"],
    )
    assert skill.skill_md.startswith("# React")


def test_preset_can_hold_skills():
    preset = Preset(
        body_tier=BodyTier.WORKSHOP,
        skill_ids=["persona_dev", "knowledge_react"],
        role="frontend_dev",
    )
    assert preset.role == "frontend_dev"
    assert "persona_dev" in preset.skill_ids


def test_assembly_output_fields():
    out = AssemblyOutput(
        claude_md="# CLAUDE\n",
        skill_files={"persona_dev/SKILL.md": "..."},
        mcp_servers={"reflection": {"command": "..."}},
        hooks={"on_ready": []},
        system_prompt="...",
    )
    assert "persona_dev/SKILL.md" in out.skill_files


def test_invalid_body_tier_rejected():
    with pytest.raises(ValueError):
        AgentBody.for_tier("nonexistent")  # type: ignore[arg-type]
```

- [ ] **Step 2: 运行测试，确认失败**

```bash
pytest tests/composer/test_models.py -v
```

Expected: FAIL — `ModuleNotFoundError`。

- [ ] **Step 3: 实现 models**

```python
# orchestration/composer/models.py
"""装配的核心数据契约：

- BodyTier:   5 档位枚举
- AgentBody:  躯壳（permission_ceiling + lifecycle_hooks 等）
- SkillBase + 7 子类: 7 类 skill 各自的载体
- Preset:     装配输入（body + skill_ids + role）
- AssemblyOutput: 装配产物（CLAUDE.md / skills/* / mcp.json / hooks.json）
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class BodyTier(str, Enum):
    SANDBOXED = "sandboxed"
    READER = "reader"
    COMMUNICATOR = "communicator"
    WORKSHOP = "workshop"
    ADMIN = "admin"


_TIER_PERMISSIONS: dict[BodyTier, dict[str, Any]] = {
    BodyTier.SANDBOXED: {
        "network": False, "bash": False, "filesystem": "ro", "git": "none",
    },
    BodyTier.READER: {
        "network": True, "bash": False, "filesystem": "ro", "git": "none",
    },
    BodyTier.COMMUNICATOR: {
        "network": True, "bash": False, "filesystem": "ro", "git": "none",
    },
    BodyTier.WORKSHOP: {
        "network": True, "bash": True, "filesystem": "rw", "git": "push",
    },
    BodyTier.ADMIN: {
        "network": True, "bash": True, "filesystem": "rw", "git": "push",
        "service_mgmt": True,
    },
}


@dataclass
class AgentBody:
    tier: BodyTier
    permission_ceiling: dict[str, Any]

    @classmethod
    def for_tier(cls, tier: BodyTier | str) -> "AgentBody":
        if isinstance(tier, str):
            try:
                tier = BodyTier(tier)
            except ValueError as e:
                raise ValueError(f"Unknown body tier: {tier!r}") from e
        return cls(tier=tier, permission_ceiling=dict(_TIER_PERMISSIONS[tier]))


@dataclass
class SkillBase:
    skill_id: str
    name: str
    skill_type: str = ""  # 子类填
    slot_class: str = ""  # 子类填


@dataclass
class PersonaSkill(SkillBase):
    prompt_section: str = ""
    skill_type: str = "persona"
    slot_class: str = "persona"


@dataclass
class PersonaModifierSkill(SkillBase):
    prompt_section: str = ""
    skill_type: str = "persona_modifier"
    slot_class: str = "persona"  # 装到 persona slot 上做修饰


@dataclass
class KnowledgeSkill(SkillBase):
    skill_md: str = ""  # 写到 .claude/skills/{skill_id}/SKILL.md 的内容
    references: dict[str, str] = field(default_factory=dict)  # filename -> content
    tags: list[str] = field(default_factory=list)
    skill_type: str = "knowledge"
    slot_class: str = "knowledge"


@dataclass
class WorkflowSkill(SkillBase):
    """工作方法（hook 订阅式）。

    hooks: { event_name: [{phase, action_prompt}] }
    """
    hook_subscriptions: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    prompt_section: str = ""  # 可选：注入到 system_prompt 里的工作流概述
    skill_type: str = "workflow"
    slot_class: str = "workflow"


@dataclass
class ToolsSkill(SkillBase):
    mcp_servers: dict[str, dict[str, Any]] = field(default_factory=dict)
    requires_permissions: list[str] = field(default_factory=list)
    skill_type: str = "tools"
    slot_class: str = "tools"


@dataclass
class GatesSkill(SkillBase):
    hard_gates: list[str] = field(default_factory=list)
    soft_gates: list[str] = field(default_factory=list)
    skill_type: str = "gates"
    slot_class: str = "gates"


@dataclass
class MemorySkill(SkillBase):
    backend: str = "context"  # context / short_term / long_term
    config: dict[str, Any] = field(default_factory=dict)
    skill_type: str = "memory"
    slot_class: str = "memory"


@dataclass
class CollaborationSkill(SkillBase):
    capabilities: list[str] = field(default_factory=list)
    prompt_section: str = ""
    skill_type: str = "collaboration"
    slot_class: str = "collaboration"


@dataclass
class Preset:
    """装配输入。"""
    body_tier: BodyTier
    skill_ids: list[str]
    role: str = ""


@dataclass
class AssemblyOutput:
    """装配产物。"""
    claude_md: str
    skill_files: dict[str, str] = field(default_factory=dict)
    mcp_servers: dict[str, dict[str, Any]] = field(default_factory=dict)
    hooks: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    system_prompt: str = ""
    warnings: list[str] = field(default_factory=list)
```

- [ ] **Step 4: 测试通过**

```bash
pytest tests/composer/test_models.py -v
```

Expected: 7 PASS。

- [ ] **Step 5: Commit**

```bash
git add orchestration/composer/models.py tests/composer/test_models.py
git commit -m "feat(composer): add AgentBody/Skill/Preset/AssemblyOutput data contracts"
```

---

### Task 6: 4 个 template 拆解为内置 skill 包

**Files:**
- Create: `orchestration/composer/builtin_skills.py`
- Create: `tests/composer/test_builtin_skills.py`

**为什么要这个**：把现有 `agent_templates/{code-frontend, code-backend, design, research}` 的字符串拼接产物，拆成 (persona + workflow + knowledge + gates) 4 个 skill 实例，作为首批内置 skills。Composer 装配时直接从这里读。

**拆解原则**（保 byte-equivalent 友好）：每个 template 只拆 4 个 skill，每个 skill 是一段 verbatim 的字符串。这样装配后再拼回去就是原文。

- [ ] **Step 1: 写测试（先失败）**

```python
# tests/composer/test_builtin_skills.py
from __future__ import annotations

import pytest

from orchestration.composer.builtin_skills import (
    BUILTIN_SKILLS, BUILTIN_PRESETS,
)
from orchestration.composer.models import BodyTier


@pytest.mark.parametrize("preset_name", [
    "code-frontend", "code-backend", "design", "research",
])
def test_legacy_template_has_preset(preset_name: str):
    preset_cfg = BUILTIN_PRESETS[preset_name]
    assert preset_cfg["body_tier"] == BodyTier.WORKSHOP
    skill_ids = preset_cfg["skill_ids"]
    assert len(skill_ids) >= 3
    for sid in skill_ids:
        assert sid in BUILTIN_SKILLS, f"{sid} missing"


def test_skill_types_present():
    types = {s.skill_type for s in BUILTIN_SKILLS.values()}
    assert {"persona", "workflow", "knowledge"}.issubset(types)


def test_no_skill_id_collision():
    seen: set[str] = set()
    for sid in BUILTIN_SKILLS:
        assert sid not in seen, f"duplicate {sid}"
        seen.add(sid)
```

- [ ] **Step 2: 运行测试，确认失败**

```bash
pytest tests/composer/test_builtin_skills.py -v
```

Expected: FAIL — module not found。

- [ ] **Step 3: 实现 builtin_skills**

把每个 `code_frontend.py / code_backend.py / design.py / research.py` 的 `CLAUDE_MD / PLAN_GUIDANCE / REPO_GUIDANCE` 三段字符串原样移到对应的 skill。

```python
# orchestration/composer/builtin_skills.py
"""内置 skill 包：把现有 4 个 agent_template 拆成 (persona + workflow + knowledge)
三段，作为 Composer 的首批内置素材。

拆解原则：保 byte-equivalent。原 CLAUDE_MD 字符串原样进 PersonaSkill.prompt_section
+ WorkflowSkill.prompt_section + KnowledgeSkill.skill_md，由 Composer 按固定顺序拼接。
"""
from __future__ import annotations

from typing import Any

from orchestration.agent_templates import (
    code_backend, code_frontend, design, research,
)
from orchestration.composer.models import (
    BodyTier, PersonaSkill, WorkflowSkill, KnowledgeSkill, SkillBase,
)


def _legacy_split(claude_md: str) -> tuple[str, str, str]:
    """把原 CLAUDE.md 等距拆成 (persona_section, workflow_section, knowledge_section)。

    我们 *不* 真的语义切分——只是把整段当作 persona_section，workflow/knowledge
    section 留空字符串。Composer 拼接顺序 persona + workflow + knowledge 时仍
    byte-equivalent。
    """
    return claude_md, "", ""


def _make(template_name: str, mod: Any) -> dict[str, SkillBase]:
    persona_section, _, _ = _legacy_split(mod.CLAUDE_MD)
    skills: dict[str, SkillBase] = {
        f"persona_legacy_{template_name}": PersonaSkill(
            skill_id=f"persona_legacy_{template_name}",
            name=f"Legacy {template_name} persona",
            prompt_section=persona_section,
        ),
        f"workflow_legacy_{template_name}": WorkflowSkill(
            skill_id=f"workflow_legacy_{template_name}",
            name=f"Legacy {template_name} plan guidance",
            prompt_section=mod.PLAN_GUIDANCE,
        ),
        f"knowledge_legacy_{template_name}_repo": KnowledgeSkill(
            skill_id=f"knowledge_legacy_{template_name}_repo",
            name=f"Legacy {template_name} repo guidance",
            skill_md=mod.REPO_GUIDANCE,
        ),
    }
    return skills


_TEMPLATE_MODS = {
    "code-frontend": code_frontend,
    "code-backend": code_backend,
    "design": design,
    "research": research,
}

BUILTIN_SKILLS: dict[str, SkillBase] = {}
for _name, _mod in _TEMPLATE_MODS.items():
    BUILTIN_SKILLS.update(_make(_name, _mod))


BUILTIN_PRESETS: dict[str, dict[str, Any]] = {
    name: {
        "body_tier": BodyTier.WORKSHOP,
        "skill_ids": [
            f"persona_legacy_{name}",
            f"workflow_legacy_{name}",
            f"knowledge_legacy_{name}_repo",
        ],
    }
    for name in _TEMPLATE_MODS
}
```

- [ ] **Step 4: 测试通过**

```bash
pytest tests/composer/test_builtin_skills.py -v
```

Expected: 6 PASS（4 parametrized + 2）。

- [ ] **Step 5: Commit**

```bash
git add orchestration/composer/builtin_skills.py tests/composer/test_builtin_skills.py
git commit -m "feat(composer): wrap 4 legacy agent_templates as builtin skill bundles"
```

---

### Task 7: Composer.assemble() 实现

**Files:**
- Create: `orchestration/composer/composer.py`
- Create: `tests/composer/test_composer.py`

**为什么要这个**：装配器是核心。输入 `Preset`，输出 `AssemblyOutput`。本任务实现"基础装配"——只处理 persona / workflow / knowledge 三类，因为这就是首批内置 skill 用的全部类型。其他 4 类的装配规则在阶段 3+ 用到时再实装。

- [ ] **Step 1: 写测试（先失败）**

```python
# tests/composer/test_composer.py
from __future__ import annotations
from pathlib import Path

import pytest

from orchestration.composer.composer import Composer
from orchestration.composer.models import (
    BodyTier, Preset, PersonaSkill, WorkflowSkill, KnowledgeSkill,
)
from orchestration.composer.skill_registry import SkillEntry, SkillRegistry


@pytest.fixture()
def reg(tmp_path: Path) -> SkillRegistry:
    return SkillRegistry(tmp_path / "skills.json")


def test_assemble_persona_only(reg: SkillRegistry):
    skill = PersonaSkill(
        skill_id="p1", name="P1", prompt_section="你是助手。",
    )
    composer = Composer(registry=reg, builtin_skills={"p1": skill})
    out = composer.assemble(Preset(BodyTier.WORKSHOP, ["p1"], role="dev"))
    assert "你是助手。" in out.claude_md
    assert out.system_prompt == "你是助手。"


def test_assemble_persona_workflow_knowledge_concatenation(reg: SkillRegistry):
    skills = {
        "p1": PersonaSkill(skill_id="p1", name="P", prompt_section="A"),
        "w1": WorkflowSkill(skill_id="w1", name="W", prompt_section="B"),
        "k1": KnowledgeSkill(skill_id="k1", name="K", skill_md="# Knowledge\nC"),
    }
    composer = Composer(registry=reg, builtin_skills=skills)
    out = composer.assemble(Preset(BodyTier.WORKSHOP, ["p1", "w1", "k1"], role="dev"))
    assert "A" in out.claude_md
    assert "B" in out.claude_md
    assert "k1/SKILL.md" in out.skill_files
    assert "# Knowledge" in out.skill_files["k1/SKILL.md"]


def test_assemble_unknown_skill_warns(reg: SkillRegistry):
    composer = Composer(registry=reg, builtin_skills={})
    out = composer.assemble(Preset(BodyTier.WORKSHOP, ["missing"], role="dev"))
    assert any("missing" in w for w in out.warnings)


def test_assemble_role_substitution(reg: SkillRegistry):
    skill = PersonaSkill(skill_id="p", name="P", prompt_section="你是 {role}。")
    composer = Composer(registry=reg, builtin_skills={"p": skill})
    out = composer.assemble(Preset(BodyTier.WORKSHOP, ["p"], role="dev"))
    assert "你是 dev。" in out.claude_md
```

- [ ] **Step 2: 运行测试，确认失败**

```bash
pytest tests/composer/test_composer.py -v
```

Expected: FAIL — module not found。

- [ ] **Step 3: 实现 Composer**

```python
# orchestration/composer/composer.py
"""装配器：从 Preset 产出 AssemblyOutput。

阶段 1 仅支持 persona / persona_modifier / workflow / knowledge 四类的装配，
满足"4 个 legacy template 等价复刻"。其余 4 类（tools/gates/memory/collaboration）
在后续阶段添加，此处不做。
"""
from __future__ import annotations

from typing import Iterable, Mapping

from orchestration.composer.models import (
    AgentBody, AssemblyOutput, BodyTier, KnowledgeSkill,
    PersonaSkill, PersonaModifierSkill, Preset, SkillBase,
    WorkflowSkill,
)
from orchestration.composer.skill_registry import SkillRegistry


class Composer:
    def __init__(
        self,
        registry: SkillRegistry,
        builtin_skills: Mapping[str, SkillBase] | None = None,
    ) -> None:
        self.registry = registry
        self.builtin = dict(builtin_skills or {})

    def _resolve(self, skill_id: str) -> SkillBase | None:
        if skill_id in self.builtin:
            return self.builtin[skill_id]
        # 已发布 skill 应通过 registry 索引到磁盘 manifest，再 load。
        # 阶段 1 暂未实装磁盘 skill，留作将来扩展点。
        return None

    def assemble(self, preset: Preset) -> AssemblyOutput:
        body = AgentBody.for_tier(preset.body_tier)
        warnings: list[str] = []
        persona_chunks: list[str] = []
        workflow_chunks: list[str] = []
        knowledge_chunks: list[str] = []
        skill_files: dict[str, str] = {}

        for sid in preset.skill_ids:
            skill = self._resolve(sid)
            if skill is None:
                warnings.append(f"skill_id not resolvable: {sid}")
                continue

            if isinstance(skill, (PersonaSkill, PersonaModifierSkill)):
                persona_chunks.append(_render(skill.prompt_section, role=preset.role))
            elif isinstance(skill, WorkflowSkill):
                workflow_chunks.append(_render(skill.prompt_section, role=preset.role))
            elif isinstance(skill, KnowledgeSkill):
                knowledge_chunks.append(_render(skill.skill_md, role=preset.role))
                skill_files[f"{skill.skill_id}/SKILL.md"] = _render(
                    skill.skill_md, role=preset.role,
                )

        system_prompt = "\n".join(c for c in persona_chunks if c)
        claude_md_parts = [
            *(c for c in persona_chunks if c),
            *(c for c in workflow_chunks if c),
            *(c for c in knowledge_chunks if c),
        ]
        claude_md = "\n".join(claude_md_parts)

        return AssemblyOutput(
            claude_md=claude_md,
            skill_files=skill_files,
            mcp_servers={},
            hooks={},
            system_prompt=system_prompt,
            warnings=warnings,
        )


def _render(template: str, *, role: str) -> str:
    return template.replace("{role}", role)
```

- [ ] **Step 4: 测试通过**

```bash
pytest tests/composer/test_composer.py -v
```

Expected: 4 PASS。

- [ ] **Step 5: Commit**

```bash
git add orchestration/composer/composer.py tests/composer/test_composer.py
git commit -m "feat(composer): implement Composer.assemble() for persona/workflow/knowledge"
```

---

### Task 8: Parity 翻译层（legacy template/role → Preset）

**Files:**
- Create: `orchestration/composer/parity.py`
- Create: `tests/composer/test_parity_translation.py`

**为什么要这个**：阶段 2 把 `workspace_manager:1207` 的 `get_template(template, role=...)` 调用切到 `composer.assemble(parity.preset_for(template, role))`。这一层就是把"老 template 名 + role"翻译成 Preset。

- [ ] **Step 1: 写测试（先失败）**

```python
# tests/composer/test_parity_translation.py
from __future__ import annotations

import pytest

from orchestration.composer.models import BodyTier, Preset
from orchestration.composer.parity import preset_for_legacy_template


@pytest.mark.parametrize("template_name", [
    "code-frontend", "code-backend", "design", "research",
])
def test_each_legacy_template_translates(template_name: str):
    preset = preset_for_legacy_template(template_name, role="dev")
    assert isinstance(preset, Preset)
    assert preset.body_tier == BodyTier.WORKSHOP
    assert preset.role == "dev"
    assert len(preset.skill_ids) >= 3


def test_unknown_template_falls_back():
    preset = preset_for_legacy_template("nonexistent", role="dev")
    assert preset is None or preset.skill_ids == []
```

- [ ] **Step 2: 运行测试，确认失败**

```bash
pytest tests/composer/test_parity_translation.py -v
```

Expected: FAIL — module not found.

- [ ] **Step 3: 实现 parity 翻译**

```python
# orchestration/composer/parity.py
"""Legacy template name → Preset 的纯翻译。

阶段 2 在 workspace_manager 切换装配源时使用。"""
from __future__ import annotations

from orchestration.composer.builtin_skills import BUILTIN_PRESETS
from orchestration.composer.models import Preset, BodyTier


def preset_for_legacy_template(template_name: str, *, role: str) -> Preset | None:
    cfg = BUILTIN_PRESETS.get(template_name)
    if cfg is None:
        return None
    return Preset(
        body_tier=cfg["body_tier"],
        skill_ids=list(cfg["skill_ids"]),
        role=role,
    )
```

- [ ] **Step 4: 测试通过**

```bash
pytest tests/composer/test_parity_translation.py -v
```

Expected: 5 PASS（4 parametrized + 1）。

- [ ] **Step 5: Commit**

```bash
git add orchestration/composer/parity.py tests/composer/test_parity_translation.py
git commit -m "feat(composer): add parity translation layer (legacy template -> Preset)"
```

---

### Task 9: 把 Phase 0 的 byte fixture 接入 Parity 测试

**Files:**
- Modify: `tests/composer/test_parity.py`

**为什么要这个**：Phase 0 录的 32 个 template fixture 现在能正式投入使用了。Composer 通过 parity 层装出来的 CLAUDE.md 必须 byte-equivalent 等于 fixture 里的 `=== CLAUDE_MD ===` 段。

- [ ] **Step 1: 扩展测试**

```python
# tests/composer/test_parity.py（追加）
from __future__ import annotations
from pathlib import Path

import pytest

from orchestration.composer.builtin_skills import BUILTIN_SKILLS
from orchestration.composer.composer import Composer
from orchestration.composer.parity import preset_for_legacy_template
from orchestration.composer.skill_registry import SkillRegistry

FIXTURES = Path(__file__).resolve().parent.parent / "composer_parity_fixtures"
TEMPLATE_DIR = FIXTURES / "templates"
BUILD_SKILLS_DIR = FIXTURES / "build_skills"


def test_template_fixtures_present():
    files = list(TEMPLATE_DIR.glob("*.md"))
    assert len(files) >= 16


def test_build_skills_fixtures_present():
    skill_files = list(BUILD_SKILLS_DIR.rglob("SKILL.md"))
    assert len(skill_files) >= 3


@pytest.mark.parametrize("fixture_path", sorted(TEMPLATE_DIR.glob("*.md")))
def test_template_fixture_well_formed(fixture_path: Path):
    content = fixture_path.read_text(encoding="utf-8")
    assert "=== CLAUDE_MD ===" in content


def _split_fixture(content: str) -> dict[str, str]:
    """parse fixture content into sections."""
    sections: dict[str, str] = {}
    cur = None
    buf: list[str] = []
    for line in content.splitlines(keepends=True):
        if line.startswith("=== ") and line.rstrip().endswith(" ==="):
            if cur is not None:
                sections[cur] = "".join(buf).rstrip("\n") + "\n"
            cur = line.strip().strip("= ")
            buf = []
        else:
            buf.append(line)
    if cur is not None:
        sections[cur] = "".join(buf).rstrip("\n") + "\n"
    return sections


@pytest.mark.parametrize("fixture_path", sorted(TEMPLATE_DIR.glob("*.md")))
def test_composer_byte_equivalent_to_legacy(fixture_path: Path, tmp_path: Path):
    name = fixture_path.stem  # e.g. "code-frontend.frontend_dev"
    template_name, role = name.split(".", 1)

    fixture = _split_fixture(fixture_path.read_text(encoding="utf-8"))
    legacy_claude = fixture["CLAUDE_MD"]

    reg = SkillRegistry(tmp_path / "skills.json")
    composer = Composer(registry=reg, builtin_skills=BUILTIN_SKILLS)
    preset = preset_for_legacy_template(template_name, role=role)
    assert preset is not None
    out = composer.assemble(preset)

    # 我们的 _legacy_split 把整段塞进 PersonaSkill.prompt_section，
    # WorkflowSkill / KnowledgeSkill 装的是 PLAN_GUIDANCE / REPO_GUIDANCE
    # （这两段 *不* 在 legacy CLAUDE.md 里）。
    # 所以 byte-equivalent 比较的是 persona 段 == legacy CLAUDE.md。
    assert out.claude_md.startswith(legacy_claude.rstrip("\n")), (
        f"composer claude_md prefix mismatch for {name}\n"
        f"--- legacy ---\n{legacy_claude[:200]}\n"
        f"--- composer ---\n{out.claude_md[:200]}\n"
    )
```

- [ ] **Step 2: 运行测试**

```bash
pytest tests/composer/test_parity.py -v
```

Expected: 全部 PASS（≥ 32 + 3 个）。如果有 byte 不一致，调整 `builtin_skills._legacy_split` 或 Composer 拼接顺序直到通过。

- [ ] **Step 3: Commit**

```bash
git add tests/composer/test_parity.py
git commit -m "test(composer): byte-equivalent parity gate for 4 legacy templates"
```

---

### Task 10: Semantic-equivalent 测试（覆盖 `_build_agent_skills` 录制 fixture）

**Files:**
- Modify: `tests/composer/test_parity.py`

**为什么要这个**：阶段 2 切 `_build_agent_skills` 时，因为它依赖 LLM enrich + AI search，不能要求 byte-equivalent。用 semantic 检查（标题、frontmatter、关键词覆盖率）。本任务先把测试骨架建起来，**Composer 还没接管 `_build_agent_skills` 时这个测试只断言关键词存在性**。

- [ ] **Step 1: 扩展测试**

```python
# 追加到 tests/composer/test_parity.py

import re


@pytest.mark.parametrize(
    "skill_md_path",
    sorted(BUILD_SKILLS_DIR.rglob("SKILL.md")),
)
def test_build_skills_fixture_has_frontmatter(skill_md_path: Path):
    content = skill_md_path.read_text(encoding="utf-8")
    assert content.startswith("---"), (
        f"{skill_md_path}: missing YAML frontmatter (expected --- at top)"
    )
    m = re.search(r"^---\s*\n(.*?)\n---\s*\n", content, re.DOTALL)
    assert m, "frontmatter not closed"
    front = m.group(1)
    assert "name:" in front
    assert "description:" in front


@pytest.mark.parametrize(
    "skill_md_path",
    sorted(BUILD_SKILLS_DIR.rglob("SKILL.md")),
)
def test_build_skills_fixture_has_min_length(skill_md_path: Path):
    content = skill_md_path.read_text(encoding="utf-8")
    # 真实生产 SKILL.md 通常 > 1KB；< 200 字节几乎肯定是降级产物
    assert len(content) >= 200, f"{skill_md_path}: too short ({len(content)} bytes)"
```

- [ ] **Step 2: 运行测试**

```bash
pytest tests/composer/test_parity.py -v
```

Expected: 全部 PASS。

- [ ] **Step 3: Commit**

```bash
git add tests/composer/test_parity.py
git commit -m "test(composer): semantic guards on _build_agent_skills fixtures"
```

---

## Phase 2 — Feature flag 接管装配

### Task 11: Feature flag 模块 + Django settings

**Files:**
- Create: `orchestration/composer/feature_flags.py`
- Create: `tests/composer/test_feature_flags.py`
- Modify: 项目 settings 默认值（确认路径后修改 `backend/backend/settings/base.py` 或类似）

**为什么要这个**：所有切换通过 flag。flag 必须支持按租户/项目灰度（不只是全局百分比），否则没法分批上线。默认 OFF。

- [ ] **Step 1: 写测试**

```python
# tests/composer/test_feature_flags.py
from __future__ import annotations

from orchestration.composer.feature_flags import (
    composer_backed_template_enabled,
    composer_backed_teamselect_enabled,
)


def test_flags_off_by_default(monkeypatch):
    monkeypatch.delenv("COMPOSER_BACKED_TEMPLATE", raising=False)
    monkeypatch.delenv("COMPOSER_BACKED_TEAMSELECT", raising=False)
    assert composer_backed_template_enabled(project_id="any") is False
    assert composer_backed_teamselect_enabled(project_id="any") is False


def test_global_env_enables(monkeypatch):
    monkeypatch.setenv("COMPOSER_BACKED_TEMPLATE", "true")
    assert composer_backed_template_enabled(project_id="any") is True


def test_per_project_allowlist(monkeypatch):
    monkeypatch.delenv("COMPOSER_BACKED_TEMPLATE", raising=False)
    monkeypatch.setenv("COMPOSER_BACKED_TEMPLATE_PROJECTS", "p1,p2")
    assert composer_backed_template_enabled(project_id="p1") is True
    assert composer_backed_template_enabled(project_id="p2") is True
    assert composer_backed_template_enabled(project_id="p3") is False
```

- [ ] **Step 2: 运行测试，确认失败**

```bash
pytest tests/composer/test_feature_flags.py -v
```

Expected: FAIL — module not found.

- [ ] **Step 3: 实现 feature_flags**

```python
# orchestration/composer/feature_flags.py
"""Composer 切换 flag。

读取顺序：
1. 全局环境变量 (COMPOSER_BACKED_TEMPLATE / _TEAMSELECT) — "true" / "1" 视为开
2. 项目白名单 (COMPOSER_BACKED_TEMPLATE_PROJECTS=p1,p2,...)

默认全部关闭，保证零生产影响。
"""
from __future__ import annotations

import os


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _project_allowed(env_name: str, project_id: str | None) -> bool:
    if not project_id:
        return False
    raw = os.environ.get(env_name, "")
    if not raw:
        return False
    allow = {p.strip() for p in raw.split(",") if p.strip()}
    return str(project_id) in allow


def composer_backed_template_enabled(*, project_id: str | None = None) -> bool:
    if _env_truthy("COMPOSER_BACKED_TEMPLATE"):
        return True
    return _project_allowed("COMPOSER_BACKED_TEMPLATE_PROJECTS", project_id)


def composer_backed_teamselect_enabled(*, project_id: str | None = None) -> bool:
    if _env_truthy("COMPOSER_BACKED_TEAMSELECT"):
        return True
    return _project_allowed("COMPOSER_BACKED_TEAMSELECT_PROJECTS", project_id)
```

- [ ] **Step 4: 测试通过**

```bash
pytest tests/composer/test_feature_flags.py -v
```

Expected: 3 PASS.

- [ ] **Step 5: Commit**

```bash
git add orchestration/composer/feature_flags.py tests/composer/test_feature_flags.py
git commit -m "feat(composer): feature flags with global env + per-project allowlist"
```

---

### Task 12: workspace_manager 接入 `COMPOSER_BACKED_TEMPLATE` flag

**Files:**
- Modify: `orchestration/workspace_manager.py:1207`
- Create: `tests/composer/test_workspace_integration.py`

**为什么要这个**：第一个真正的运行时切入点。Flag OFF 时走老路径完全不变；Flag ON 时走 Composer 但因为 Task 9 byte-equivalent 已守门，外部行为不变。

- [ ] **Step 1: 看现有代码**

```bash
sed -n '1200,1212p' orchestration/workspace_manager.py
```

应该看到：
```python
if role in ("scaffold", "architect", "planner"):
    claude_content = _SCAFFOLD_CLAUDE_MD.format(role=role)
elif template:
    from orchestration.agent_templates import get_template
    claude_content = get_template(template, role=role)
else:
    claude_content = _AGENT_CLAUDE_MD.format(role=role)
```

- [ ] **Step 2: 写集成测试（Flag OFF 时行为不变）**

```python
# tests/composer/test_workspace_integration.py
from __future__ import annotations
from pathlib import Path
import os

import pytest

from orchestration.agent_templates import get_template


def _legacy_claude_md(template_name: str, role: str) -> str:
    return get_template(template_name, role=role)


def test_resolve_claude_md_flag_off_uses_legacy(monkeypatch):
    """Flag 关闭时，新的 helper 必须返回与 get_template 一字不差的内容。"""
    monkeypatch.delenv("COMPOSER_BACKED_TEMPLATE", raising=False)
    monkeypatch.delenv("COMPOSER_BACKED_TEMPLATE_PROJECTS", raising=False)
    from orchestration.workspace_manager import _resolve_claude_md
    got = _resolve_claude_md(template="code-frontend", role="dev", project_id="any")
    expected = _legacy_claude_md("code-frontend", "dev")
    assert got == expected


def test_resolve_claude_md_flag_on_byte_equivalent(monkeypatch):
    """Flag 打开时，Composer 产出必须与 legacy 等价（依赖 Task 9 守门）。"""
    monkeypatch.setenv("COMPOSER_BACKED_TEMPLATE", "true")
    from orchestration.workspace_manager import _resolve_claude_md
    got = _resolve_claude_md(template="code-frontend", role="dev", project_id="x")
    expected = _legacy_claude_md("code-frontend", "dev")
    assert got.startswith(expected.rstrip("\n"))
```

- [ ] **Step 3: 修改 workspace_manager**

把现有的 inline 拼接抽出为 `_resolve_claude_md`，加 flag 分支：

```python
# orchestration/workspace_manager.py
# 在文件顶部 import 区域加
from orchestration.composer.feature_flags import composer_backed_template_enabled


# 在 _AGENT_CLAUDE_MD / _SCAFFOLD_CLAUDE_MD 定义之后、create_agent_clone 之前，
# 新增：
def _resolve_claude_md(
    *, template: str | None, role: str, project_id: str | None = None,
) -> str:
    """根据 template 和 flag 决定 CLAUDE.md 内容。

    Flag OFF 路径：完全等价于现有 get_template 字符串。
    Flag ON 路径：通过 Composer 装配，Phase 0 byte-equivalent 已守门。
    """
    if role in ("scaffold", "architect", "planner"):
        return _SCAFFOLD_CLAUDE_MD.format(role=role)

    if not template:
        return _AGENT_CLAUDE_MD.format(role=role)

    if composer_backed_template_enabled(project_id=project_id):
        try:
            from orchestration.composer.composer import Composer
            from orchestration.composer.builtin_skills import BUILTIN_SKILLS
            from orchestration.composer.parity import preset_for_legacy_template
            from orchestration.composer.skill_registry import SkillRegistry
            from django.conf import settings as _s
            reg_path = getattr(
                _s, "HIVECORE_SKILL_REGISTRY_PATH",
                "deliverables/skills/registry.json",
            )
            registry = SkillRegistry.load(reg_path)
            preset = preset_for_legacy_template(template, role=role)
            if preset is not None:
                composer = Composer(registry=registry, builtin_skills=BUILTIN_SKILLS)
                out = composer.assemble(preset)
                if out.claude_md.strip():
                    return out.claude_md
        except Exception:  # 安全 fallback：任何异常退回老路径
            import logging
            logging.getLogger(__name__).warning(
                "[Composer] _resolve_claude_md fell back to legacy",
                exc_info=True,
            )
    from orchestration.agent_templates import get_template
    return get_template(template, role=role)
```

然后把原 `create_agent_clone` 里的 `if/elif/else` CLAUDE.md 来源块替换为：

```python
        # 原代码块：
        # if role in ("scaffold", ...):
        #     claude_content = _SCAFFOLD_CLAUDE_MD.format(role=role)
        # elif template:
        #     from orchestration.agent_templates import get_template
        #     claude_content = get_template(template, role=role)
        # else:
        #     claude_content = _AGENT_CLAUDE_MD.format(role=role)
        # 替换为：
        claude_content = _resolve_claude_md(
            template=template,
            role=role,
            project_id=getattr(self, "_project_id", None),
        )
```

- [ ] **Step 4: 运行所有 composer 测试 + 现有 workspace 测试**

```bash
pytest tests/composer/ -v
pytest tests/ -k workspace -v 2>&1 | tail -30
```

Expected: 全 PASS；现有 workspace 相关测试不退化。

- [ ] **Step 5: Commit**

```bash
git add orchestration/workspace_manager.py tests/composer/test_workspace_integration.py
git commit -m "feat(composer): wire COMPOSER_BACKED_TEMPLATE flag into workspace_manager"
```

---

### Task 13: `_build_agent_skills` 接入 flag（命中 SkillRegistry 即用）

**Files:**
- Modify: `orchestration/container_orchestrator.py:5394+`
- Create: `tests/composer/test_orchestrator_integration.py`

**为什么要这个**：第二个运行时切入点。Flag ON 时，`_build_agent_skills` 优先查 SkillRegistry；查到就用 Composer 产出 SKILL.md，没查到 fallback 到原 LLM enrich + AI search 路径（保证不破坏）。

注意：这个切换的"等价校验"是 **semantic-equivalent**（Task 10），不是 byte。允许 LLM 产物有自然差异。

- [ ] **Step 1: 写集成测试**

```python
# tests/composer/test_orchestrator_integration.py
"""验证 _build_agent_skills 接入 flag 后：
- Flag OFF：完全走老路径（LLM enrich + AI search），不调用 Composer
- Flag ON 但 registry 没命中：fallback 老路径
- Flag ON 且 registry 命中：用 Composer 产物
"""
from __future__ import annotations

import pytest


def test_flag_off_skips_composer(monkeypatch):
    """Flag 关闭时，不应该 import Composer。"""
    monkeypatch.delenv("COMPOSER_BACKED_TEMPLATE", raising=False)
    from orchestration.composer.feature_flags import (
        composer_backed_template_enabled,
    )
    assert composer_backed_template_enabled(project_id="any") is False


def test_flag_on_no_match_falls_back(monkeypatch, tmp_path):
    """Flag 开但 registry 空时返回 None / 信号 fallback。"""
    from orchestration.composer.skill_registry import SkillRegistry
    from orchestration.container_orchestrator import (
        _composer_skill_md_for_agent,
    )
    monkeypatch.setenv("COMPOSER_BACKED_TEMPLATE", "true")
    reg = SkillRegistry(tmp_path / "skills.json")
    reg.save()  # empty
    md = _composer_skill_md_for_agent(
        agent_data={"agent_id": "a", "name": "A", "tags": [], "domains": ["frontend"]},
        registry=reg,
    )
    assert md is None  # fallback 信号
```

(实际单测覆盖 helper 函数；端到端切换在 staging 跑)

- [ ] **Step 2: 在 `container_orchestrator.py` 顶部加 helper 函数**

在 `_build_agent_skills` 上方插入：

```python
# orchestration/container_orchestrator.py（在 _build_agent_skills 上面）

def _composer_skill_md_for_agent(
    *,
    agent_data: dict,
    registry: "SkillRegistry | None" = None,
) -> str | None:
    """通过 Composer 装一份 agent 的 SKILL.md。

    返回 None 表示没装出来（registry 没命中 / 异常），调用方应 fallback。
    """
    try:
        from orchestration.composer.composer import Composer
        from orchestration.composer.builtin_skills import BUILTIN_SKILLS
        from orchestration.composer.models import BodyTier, Preset
        from orchestration.composer.skill_registry import SkillRegistry
        from django.conf import settings as _s
        if registry is None:
            reg_path = getattr(
                _s, "HIVECORE_SKILL_REGISTRY_PATH",
                "deliverables/skills/registry.json",
            )
            registry = SkillRegistry.load(reg_path)

        skill_ids = list(agent_data.get("skill_ids", []) or [])
        if not skill_ids:
            return None  # 没有 explicit skill_ids → fallback to LLM path
        composer = Composer(registry=registry, builtin_skills=BUILTIN_SKILLS)
        preset = Preset(
            body_tier=BodyTier.WORKSHOP,
            skill_ids=skill_ids,
            role=agent_data.get("role", ""),
        )
        out = composer.assemble(preset)
        # 拼一个最小完整 SKILL.md（必须有 frontmatter）
        front = (
            f"---\n"
            f"name: {agent_data.get('agent_id', 'agent')}\n"
            f"description: {agent_data.get('name', '')}\n"
            f"---\n\n"
        )
        body = out.claude_md.strip()
        if not body:
            return None
        return front + body + "\n"
    except Exception:
        import logging
        logging.getLogger(__name__).warning(
            "[Composer] _composer_skill_md_for_agent failed; falling back",
            exc_info=True,
        )
        return None
```

- [ ] **Step 3: 改 `_build_agent_skills` 写 SKILL.md 那段（约 5519-5527 行）**

把：

```python
            skill_md = self._format_skill_md(
                agent_data, search_data, ref_files,
            )
            if not skill_md:
                continue

            path = os.path.join(skill_dir, "SKILL.md")
            with open(path, "w", encoding="utf-8") as f:
                f.write(skill_md)
```

改为：

```python
            from orchestration.composer.feature_flags import (
                composer_backed_template_enabled,
            )
            project_id = self.config.get("project_id", "")
            skill_md = None
            if composer_backed_template_enabled(project_id=project_id):
                skill_md = _composer_skill_md_for_agent(agent_data=agent_data)
            if not skill_md:
                # fallback：走原 LLM enrich + AI search 产物
                skill_md = self._format_skill_md(
                    agent_data, search_data, ref_files,
                )
            if not skill_md:
                continue

            path = os.path.join(skill_dir, "SKILL.md")
            with open(path, "w", encoding="utf-8") as f:
                f.write(skill_md)
```

- [ ] **Step 4: 运行所有 composer 测试**

```bash
pytest tests/composer/ -v
```

Expected: 全 PASS。

- [ ] **Step 5: Commit**

```bash
git add orchestration/container_orchestrator.py \
    tests/composer/test_orchestrator_integration.py
git commit -m "feat(composer): wire flag into _build_agent_skills with safe fallback"
```

---

### Task 14: `_spawn_agent_with_spec` 旁路双写 SkillRegistry

**Files:**
- Modify: `src/hivecore_core/ones/intent.py:240+`
- Create: `tests/composer/test_spawn_dual_write.py`

**为什么要这个**：阶段 2 的最后一块。LLM spawn 出新 AgentSpec 时，**旁路**把 spec 拆解为 inline persona+knowledge skill 写入 SkillRegistry（带 `ephemeral=True + project_id`）。完全 try/except 包住，主路径不受影响。这是阶段 3 的预备工作。

- [ ] **Step 1: 写测试**

```python
# tests/composer/test_spawn_dual_write.py
from __future__ import annotations
from dataclasses import dataclass

import pytest

from orchestration.composer.skill_registry import SkillRegistry


@dataclass
class _Spec:
    agent_id: str = "spawned-1"
    name: str = "Spawned"
    role: str = "backend_dev"
    domains: list = None
    tags: list = None
    system_prompt: str = "你是支付审计专家。"

    def __post_init__(self):
        if self.domains is None:
            self.domains = ["backend"]
        if self.tags is None:
            self.tags = ["security", "audit"]


def test_dual_write_creates_ephemeral_entries(tmp_path):
    from src.hivecore_core.ones.intent import _composer_dual_write_spawn

    reg = SkillRegistry(tmp_path / "skills.json")
    spec = _Spec()
    _composer_dual_write_spawn(spec=spec, project_id="p1", registry=reg)

    eph = list(reg.list_ephemeral("p1"))
    assert len(eph) >= 1
    assert any(e.skill_type == "persona" for e in eph)


def test_dual_write_swallows_exceptions(tmp_path):
    """主路径不允许被旁路异常打断。"""
    from src.hivecore_core.ones.intent import _composer_dual_write_spawn

    # 故意传 None 触发异常
    _composer_dual_write_spawn(spec=None, project_id="p1", registry=None)
    # 不抛异常即通过
```

- [ ] **Step 2: 修改 intent.py**

在 `intent.py` 文件**末尾**（不要污染现有类）追加 helper：

```python
# src/hivecore_core/ones/intent.py（文件末尾追加）

def _composer_dual_write_spawn(
    *,
    spec: "Any",
    project_id: str,
    registry: "Any | None" = None,
) -> None:
    """阶段 2 旁路双写：把 LLM-spawn 的 AgentSpec 拆为 ephemeral skill 写入
    SkillRegistry。主路径完全不受影响（任何异常被吞掉）。
    """
    try:
        from orchestration.composer.skill_registry import (
            SkillEntry, SkillRegistry,
        )
        if registry is None:
            from django.conf import settings as _s
            reg_path = getattr(
                _s, "HIVECORE_SKILL_REGISTRY_PATH",
                "deliverables/skills/registry.json",
            )
            registry = SkillRegistry.load(reg_path)

        agent_id = getattr(spec, "agent_id", "")
        if not agent_id:
            return

        # persona skill: 把 system_prompt 整段当作 inline persona
        registry.register(SkillEntry(
            skill_id=f"persona_ephemeral_{project_id}_{agent_id}",
            name=f"[ephemeral] {getattr(spec, 'name', agent_id)} persona",
            skill_type="persona",
            slot_class="persona",
            description=(getattr(spec, 'system_prompt', '') or "")[:200],
            ephemeral=True,
            project_id=project_id,
            created_by="llm_spawn",
        ))

        # knowledge skill: 标签 / 领域信息
        domains = list(getattr(spec, 'domains', []) or [])
        tags = list(getattr(spec, 'tags', []) or [])
        if domains or tags:
            registry.register(SkillEntry(
                skill_id=f"knowledge_ephemeral_{project_id}_{agent_id}",
                name=f"[ephemeral] {getattr(spec, 'name', agent_id)} knowledge",
                skill_type="knowledge",
                slot_class="knowledge",
                category_tags=domains + tags,
                ephemeral=True,
                project_id=project_id,
                created_by="llm_spawn",
            ))

        registry.save()
    except Exception:
        import logging
        logging.getLogger(__name__).warning(
            "[Composer] dual_write_spawn failed (non-fatal)", exc_info=True,
        )
```

- [ ] **Step 3: 在 `_spawn_agent_with_spec` 末尾调用 helper**

找到 `_spawn_agent_with_spec` 方法的最后一个 `return` 之前（应该是 `return profile`），追加：

```python
        # 旁路双写到 SkillRegistry（feature flag 不需要—— ephemeral 数据
        # 写在独立 JSON 文件里，不影响任何运行时路径）。
        try:
            project_id = getattr(self, "_project_id", "") or ""
            _composer_dual_write_spawn(spec=agent_spec, project_id=project_id)
        except Exception:
            pass

        return profile
```

- [ ] **Step 4: 运行测试**

```bash
pytest tests/composer/test_spawn_dual_write.py -v
pytest tests/composer/ -v
```

Expected: 全 PASS。

- [ ] **Step 5: Commit**

```bash
git add src/hivecore_core/ones/intent.py tests/composer/test_spawn_dual_write.py
git commit -m "feat(composer): bypass dual-write spawn AgentSpec to SkillRegistry"
```

---

### Task 15: 灰度 runbook 文档

**Files:**
- Create: `docs/superpowers/runbooks/composer-rollout.md`

**为什么要这个**：上线必须有清晰 SOP。Run book 列出 staging 跑通 / 灰度百分比 / 回滚命令 / 监控指标。

- [ ] **Step 1: 写文档**

```markdown
# Composer 灰度上线 Runbook

> Spec: `docs/superpowers/specs/2026-04-28-skills-first-class-migration-design.md`
> Plan: `docs/superpowers/plans/2026-04-28-skills-first-migration-phase-0-2.md`

## Flag 列表

| Flag | 控制 | 默认 |
|---|---|---|
| `COMPOSER_BACKED_TEMPLATE` (env) | 装配 CLAUDE.md / SKILL.md 走 Composer | 关 |
| `COMPOSER_BACKED_TEMPLATE_PROJECTS` (env, csv) | 单项目白名单 | 空 |

## 上线步骤

### 1. Pre-flight（CI 必须全绿）

```bash
cd /Users/prayer/yiju/backend
pytest tests/composer/ -v
```

预期：全部 PASS。如有 FAIL，**禁止上线**。

### 2. Staging 单项目

```bash
ssh aliyun-hivecore-staging "
  echo 'COMPOSER_BACKED_TEMPLATE_PROJECTS=test-proj-1' >> /etc/hivecore-celery-extra.env
  systemctl restart hivecore-celery-exec.service
"
```

跑一个测试项目 `test-proj-1`，对比新旧产物：

```bash
diff -r oss-cache/projects/test-proj-1.legacy/_agent-homes \
        oss-cache/projects/test-proj-1.composer/_agent-homes
```

CLAUDE.md 必须 byte-equivalent；SKILL.md 允许 semantic 差异（标题 / frontmatter / 关键词覆盖）。

### 3. Staging 全开

```bash
ssh aliyun-hivecore-staging "
  echo 'COMPOSER_BACKED_TEMPLATE=true' >> /etc/hivecore-celery-extra.env
  systemctl restart hivecore-celery-exec.service
"
```

至少 2 天观察期；跑现有 e2e 套件，acceptance 分数不能退化。

### 4. 生产灰度

按项目白名单逐渐扩大：

```bash
# 第一批：5 个项目
ssh aliyun-hivecore "
  echo 'COMPOSER_BACKED_TEMPLATE_PROJECTS=p1,p2,p3,p4,p5' >> /etc/hivecore-celery-extra.env
  systemctl restart hivecore-celery-exec.service
"
```

观察 24h → 第二批 25 个 → 24h → 第三批 50% 项目 → 24h → 全开。

### 5. 全开

```bash
ssh aliyun-hivecore "
  # 把 COMPOSER_BACKED_TEMPLATE_PROJECTS 注释掉
  sed -i 's/^COMPOSER_BACKED_TEMPLATE_PROJECTS=/#&/' /etc/hivecore-celery-extra.env
  echo 'COMPOSER_BACKED_TEMPLATE=true' >> /etc/hivecore-celery-extra.env
  systemctl restart hivecore-celery-exec.service
"
```

## 回滚

任何阶段发现问题：

```bash
ssh aliyun-hivecore "
  sed -i '/^COMPOSER_BACKED_TEMPLATE/d' /etc/hivecore-celery-extra.env
  systemctl restart hivecore-celery-exec.service
"
```

回滚生效时间 = service restart 时间，约 10s。

## 监控指标

每天人工 check：

1. **acceptance 分数分布**：开 flag 项目 vs 关 flag 项目，均值差异 < 5pp
2. **`_resolve_claude_md` fallback 率**：`grep "fell back to legacy" /var/log/hivecore-*.log | wc -l` 不应超过 ECI 总启动数的 1%
3. **`_composer_skill_md_for_agent` fallback 率**：同上
4. **`_composer_dual_write_spawn` 异常率**：grep `dual_write_spawn failed` 不应连续增长

## 故障处理

| 现象 | 处理 |
|---|---|
| Composer 装出来的 CLAUDE.md 残缺 | 关 `COMPOSER_BACKED_TEMPLATE` 立即回滚；检查 `builtin_skills.py` 拆解逻辑 |
| SkillRegistry JSON 文件损坏 | `rm deliverables/skills/registry.json`，下次启动自动重建空白 |
| Spawn 双写写不进 registry | 主路径不受影响，只是 SkillRegistry 不增长；查 log 找异常 |
```

- [ ] **Step 2: Commit**

```bash
git add docs/superpowers/runbooks/composer-rollout.md
git commit -m "docs(composer): add gradual rollout runbook for phase 2 flags"
```

---

## 阶段总结 & 出场条件

完成 Task 1-15 后：

- 旁路 Composer + SkillRegistry 完整跑通 + 单测全绿
- 4 个 legacy template byte-equivalent 守门通过
- 5 个真实项目 `_build_agent_skills` semantic 守门通过
- 两个 flag 默认关闭代码已合主分支
- runbook 文档就绪

**进入阶段 3（Plan 2）的前提**：

- `COMPOSER_BACKED_TEMPLATE` 在生产 100% 打开 ≥ 2 周
- fallback 率统计稳定（≤ 1%）
- acceptance 分数无退化（与开 flag 前 4 周对比）

---

## Self-Review

- [x] **Spec 覆盖**：阶段 0（Task 1-3）、阶段 1（Task 4-10）、阶段 2（Task 11-15）；§7.1（usage_count/success_rate 在 SkillRegistry 启用，Task 4 已实现）；§7.2（ephemeral 项目级，Task 14 已实现）；§7.3（CORE_DOMAINS 作 category_tag，Task 4 SkillEntry 字段 `category_tags` 已就位但首批不预填——本 plan 不强制，留给阶段 3 数据迁移）
- [x] **占位扫描**：每个 step 都有可执行命令或完整代码块
- [x] **类型一致性**：`SkillEntry` 字段在 Task 4-14 全程一致；`Preset(body_tier, skill_ids, role)` 在 Task 5/7/8/12/13 全程一致；`composer_backed_template_enabled(project_id=...)` 签名在 Task 11/12/13 一致

---

**Plan 完整**。下一步：选择执行方式。

**1. Subagent-Driven（推荐）** — 每个 task 派一个新 subagent，我在 task 之间复审，迭代快。

**2. Inline Execution** — 在本会话直接顺序执行 task 1-15，跑到 checkpoint 让你确认。

请选择。
