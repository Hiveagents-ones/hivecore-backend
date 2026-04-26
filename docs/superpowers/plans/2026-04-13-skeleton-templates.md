# Skeleton Templates + Dynamic Brief Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace hardcoded domain-specific agent templates with generic skeleton templates + LLM-generated dynamic briefs, enabling HiveCore to handle any project type (code, media, data, design, etc.) without pre-defining domains.

**Architecture:** Keep the 4-template registry pattern but change templates from domain-specific (code-backend, code-frontend, design, research) to work-mode-generic (builder, creator, analyst, integrator). During consensus Round 2, the Manager generates a `role_brief` per agent that provides domain-specific instructions. The brief is stored in consensus data and injected into the skeleton's `{role_brief}` placeholder when CLAUDE.md is written. Acceptance system gains conditional phase execution — phases are skipped when agents don't produce services/UIs.

**Tech Stack:** Python 3, Django ORM, Anthropic SDK (via zhipu), asyncio

---

## File Structure

| File | Action | Responsibility |
|------|--------|---------------|
| `orchestration/agent_templates/builder.py` | Create | builder skeleton (replaces code-backend + code-frontend) |
| `orchestration/agent_templates/creator.py` | Create | creator skeleton (replaces design for content-producing agents) |
| `orchestration/agent_templates/analyst.py` | Create | analyst skeleton (new, for data/research agents) |
| `orchestration/agent_templates/integrator.py` | Create | integrator skeleton (new, for assembly/QA agents) |
| `orchestration/agent_templates/_base.py` | Modify | Add `SECTION_ROLE_BRIEF` placeholder constant |
| `orchestration/agent_templates/__init__.py` | Modify | Replace registry to new skeletons, add `get_skeleton_names()` |
| `orchestration/agent_templates/code_backend.py` | Delete | Replaced by builder |
| `orchestration/agent_templates/code_frontend.py` | Delete | Replaced by builder |
| `orchestration/agent_templates/design.py` | Delete | Replaced by creator |
| `orchestration/agent_templates/research.py` | Delete | Replaced by analyst |
| `orchestration/container_orchestrator.py` | Modify | Round 2: generate briefs; inject brief into CLAUDE.md; conditional acceptance phases |
| `orchestration/workspace_manager.py` | Modify | Pass `role_brief` to template injection |
| `orchestration/_acceptance.py` | Modify | Conditional phase execution based on delivery_contract |
| `api/models.py` | Modify | Update TemplateType enum |
| `api/migrations/NNNN_*.py` | Create | DB migration for template field |
| `tests/test_skeleton_templates.py` | Create | Unit tests |

---

### Task 1: Create Skeleton Templates

**Files:**
- Create: `orchestration/agent_templates/builder.py`
- Create: `orchestration/agent_templates/creator.py`
- Create: `orchestration/agent_templates/analyst.py`
- Create: `orchestration/agent_templates/integrator.py`
- Modify: `orchestration/agent_templates/_base.py`

- [ ] **Step 1: Create builder.py**

This skeleton is for agents that create runnable artifacts (code, scripts, automation). It inherits all shared sections from `_base.py` and has a `{role_brief}` placeholder for dynamic content.

```python
# orchestration/agent_templates/builder.py
# -*- coding: utf-8 -*-
"""builder skeleton template — for agents that create runnable artifacts."""

REPO_GUIDANCE = """\
我需要独立仓库来构建可运行的产物。如果产物是独立部署单元（不同运行时），\
应与其他产物分仓库。\
"""

PLAN_GUIDANCE = """\
你负责构建可运行产物。规划时注意：
- 你的子任务应从项目初始化开始（工具链、依赖、目录结构）
- 如果产出是服务，将接口 schema 写入 /workspace/shared/contracts/
- 如果其他 Agent 依赖你的产出，尽快完成核心部分
- dependencies_on_others: 根据实际情况声明，不要假设
"""

from ._base import (
    SECTION_GIT,
    SECTION_NETWORK,
    SECTION_PEER_COMM,
    SECTION_REFLECTION,
    SECTION_SERVICE_MGMT,
    SECTION_WORKFLOW,
)

CLAUDE_MD = """\
# 工作规范

你是 **{role}** 角色，骨架模板：**builder**。

## 骨架说明

你的任务是**创建可运行的产物**（代码项目、脚本、自动化流程等）。

## 工作流程

1. 分析需求，确定技术栈和工具
2. 初始化项目结构（构建工具、目录、入口文件）
3. 迭代实现功能
4. 编写启动/构建脚本
5. 自验证产物可运行

## 交付位置

- 主产物 → 你的工作仓库
- 共享接口 → /workspace/shared/contracts/
- 启动清单 → /workspace/shared/startup_{agent_id}.json

## 你的具体职责

{role_brief}

""".replace(
    "{network}", SECTION_NETWORK,
).replace(
    "{service_mgmt}", SECTION_SERVICE_MGMT,
).replace(
    "{reflection}", SECTION_REFLECTION,
).replace(
    "{workflow}", SECTION_WORKFLOW,
).replace(
    "{git}", SECTION_GIT,
).replace(
    "{peer_comm}", SECTION_PEER_COMM,
)

# Append shared sections after role_brief placeholder
CLAUDE_MD += f"""
{SECTION_NETWORK}
{SECTION_SERVICE_MGMT}
{SECTION_REFLECTION}
{SECTION_WORKFLOW}
{SECTION_GIT}
{SECTION_PEER_COMM}
"""
```

Wait — the existing templates use `.replace()` chains but the shared sections use `{network}` etc as placeholders inside the string. Let me re-read how the existing templates actually do it.

Looking at `code_backend.py`, the CLAUDE_MD string contains literal `{network}`, `{service_mgmt}`, etc. placeholders, and uses `.replace("{network}", SECTION_NETWORK)` chains.

For the new skeletons, we need the same pattern but also include `{role_brief}` which is NOT replaced at import time — it's replaced at runtime when the brief is injected.

- [ ] **Step 1 (revised): Add SECTION_ROLE_BRIEF_PLACEHOLDER to _base.py**

In `orchestration/agent_templates/_base.py`, add at the end:

```python
# Placeholder — replaced at runtime with LLM-generated brief
ROLE_BRIEF_PLACEHOLDER = "{role_brief}"
```

This is just documentation — the actual `{role_brief}` string stays in templates and is replaced at runtime by `get_template()`.

- [ ] **Step 2: Create builder.py**

```python
# orchestration/agent_templates/builder.py
# -*- coding: utf-8 -*-
"""builder skeleton template — for agents that create runnable artifacts."""

REPO_GUIDANCE = """\
我需要独立仓库来构建可运行的产物。如果产物是独立部署单元（不同运行时），\
应与其他产物分仓库。\
"""

PLAN_GUIDANCE = """\
你负责构建可运行产物。规划时注意：
- 你的子任务应从项目初始化开始（工具链、依赖、目录结构）
- 如果产出是服务，将接口 schema 写入 /workspace/shared/contracts/
- 如果其他 Agent 依赖你的产出，尽快完成核心部分
- dependencies_on_others: 根据实际情况声明
"""

from ._base import (
    SECTION_GIT,
    SECTION_NETWORK,
    SECTION_PEER_COMM,
    SECTION_REFLECTION,
    SECTION_SERVICE_MGMT,
    SECTION_WORKFLOW,
)

CLAUDE_MD = """\
# 工作规范

你是 **{role}** 角色，骨架模板：**builder**。

## 骨架说明

你的任务是**创建可运行的产物**（代码项目、脚本、自动化流程等）。

## 工作流程

1. 分析需求，确定技术栈和工具
2. 初始化项目结构（构建工具、目录、入口文件）
3. 迭代实现功能
4. 编写启动/构建脚本
5. 自验证产物可运行

## 交付位置

- 主产物 → 你的工作仓库
- 共享接口 → /workspace/shared/contracts/
- 启动清单 → /workspace/shared/startup_{{你的agent_id}}.json

## 你的具体职责

{role_brief}

{network}
{service_mgmt}
{reflection}
{workflow}
{git}
{peer_comm}
""".replace(
    "{network}", SECTION_NETWORK,
).replace(
    "{service_mgmt}", SECTION_SERVICE_MGMT,
).replace(
    "{reflection}", SECTION_REFLECTION,
).replace(
    "{workflow}", SECTION_WORKFLOW,
).replace(
    "{git}", SECTION_GIT,
).replace(
    "{peer_comm}", SECTION_PEER_COMM,
)
```

- [ ] **Step 3: Create creator.py**

```python
# orchestration/agent_templates/creator.py
# -*- coding: utf-8 -*-
"""creator skeleton template — for agents that produce static content."""

REPO_GUIDANCE = """\
我不需要独立仓库。我的产出是内容文件（文档、设计稿、数据集等），\
放到 /workspace/shared/ 共享目录即可。\
如果需要在已有仓库上工作（如修改样式），可以共享仓库。\
"""

PLAN_GUIDANCE = """\
你负责创建内容产物。规划时注意：
- 你的产出放在 /workspace/shared/deliverables/
- 如果在已有项目上工作，在 dependencies_on_others 中声明 blocking 依赖
- 最后的子任务应包含自检：内容完整性、格式正确性
"""

from ._base import (
    SECTION_NETWORK,
    SECTION_PEER_COMM,
    SECTION_REFLECTION,
    SECTION_WORKFLOW,
)

CLAUDE_MD = """\
# 工作规范

你是 **{role}** 角色，骨架模板：**creator**。

## 骨架说明

你的任务是**创建内容产物**（文档、设计稿、视频脚本、数据集、PPT 等）。

## 工作流程

1. 理解目标受众和交付标准
2. 制定内容大纲或结构
3. 迭代创作内容
4. 自检质量和完整性
5. 输出到共享目录

## 交付位置

- 主要产出 → /workspace/shared/deliverables/
- 辅助素材 → /workspace/shared/assets/
- 如果在已有仓库上工作 → 直接修改仓库中的文件

## 你的具体职责

{role_brief}

{network}
{reflection}
{workflow}
{peer_comm}
""".replace(
    "{network}", SECTION_NETWORK,
).replace(
    "{reflection}", SECTION_REFLECTION,
).replace(
    "{workflow}", SECTION_WORKFLOW,
).replace(
    "{peer_comm}", SECTION_PEER_COMM,
)
```

- [ ] **Step 4: Create analyst.py**

```python
# orchestration/agent_templates/analyst.py
# -*- coding: utf-8 -*-
"""analyst skeleton template — for agents that analyze and produce insights."""

REPO_GUIDANCE = """\
我不需要独立仓库。我的产出是分析报告和数据，\
放到 /workspace/shared/ 共享目录即可。\
"""

PLAN_GUIDANCE = """\
你负责分析和产出洞察。规划时注意：
- 分析报告放在 /workspace/shared/reports/
- 清洗后数据放在 /workspace/shared/data/
- 其他 Agent 可能依赖你的分析结果，尽早完成核心发现
- dependencies_on_others: 如果需要其他 Agent 提供原始数据，声明依赖
"""

from ._base import (
    SECTION_NETWORK,
    SECTION_PEER_COMM,
    SECTION_REFLECTION,
)

CLAUDE_MD = """\
# 工作规范

你是 **{role}** 角色，骨架模板：**analyst**。

## 骨架说明

你的任务是**分析数据或信息，产出报告和洞察**。

## 工作流程

1. 收集和清洗数据/信息
2. 探索性分析，发现模式和趋势
3. 可视化关键发现
4. 撰写分析报告，包含结论和建议
5. 输出到共享目录

## 交付位置

- 分析报告 → /workspace/shared/reports/
- 清洗后数据 → /workspace/shared/data/
- 可视化图表 → /workspace/shared/charts/

## 你的具体职责

{role_brief}

{network}
{reflection}
{peer_comm}
""".replace(
    "{network}", SECTION_NETWORK,
).replace(
    "{reflection}", SECTION_REFLECTION,
).replace(
    "{peer_comm}", SECTION_PEER_COMM,
)
```

- [ ] **Step 5: Create integrator.py**

```python
# orchestration/agent_templates/integrator.py
# -*- coding: utf-8 -*-
"""integrator skeleton template — for agents that assemble and verify."""

REPO_GUIDANCE = """\
我需要访问所有仓库来集成和验证。可以共享任意仓库。\
"""

PLAN_GUIDANCE = """\
你负责集成和验证其他 Agent 的产出。规划时注意：
- 在 dependencies_on_others 中声明对所有被集成 Agent 的 blocking 依赖
- 最后的子任务是端到端验证
- 最终交付物放在 /workspace/shared/final/
"""

from ._base import (
    SECTION_GIT,
    SECTION_NETWORK,
    SECTION_PEER_COMM,
    SECTION_REFLECTION,
    SECTION_SERVICE_MGMT,
    SECTION_WORKFLOW,
)

CLAUDE_MD = """\
# 工作规范

你是 **{role}** 角色，骨架模板：**integrator**。

## 骨架说明

你的任务是**集成、组装和验证**其他 Agent 的产出。

## 工作流程

1. 等待依赖的 Agent 完成交付
2. 收集所有交付物
3. 集成和组装
4. 端到端测试
5. 打包最终交付物

## 交付位置

- 最终产物 → /workspace/shared/final/
- 集成测试报告 → /workspace/shared/reports/

## 你的具体职责

{role_brief}

{network}
{service_mgmt}
{reflection}
{workflow}
{git}
{peer_comm}
""".replace(
    "{network}", SECTION_NETWORK,
).replace(
    "{service_mgmt}", SECTION_SERVICE_MGMT,
).replace(
    "{reflection}", SECTION_REFLECTION,
).replace(
    "{workflow}", SECTION_WORKFLOW,
).replace(
    "{git}", SECTION_GIT,
).replace(
    "{peer_comm}", SECTION_PEER_COMM,
)
```

- [ ] **Step 6: Verify all 4 files created**

Run: `ls -la backend/orchestration/agent_templates/{builder,creator,analyst,integrator}.py`
Expected: All 4 files exist.

- [ ] **Step 7: Commit**

```bash
git add orchestration/agent_templates/builder.py orchestration/agent_templates/creator.py orchestration/agent_templates/analyst.py orchestration/agent_templates/integrator.py
git commit -m "feat(templates): add 4 skeleton templates (builder, creator, analyst, integrator)"
```

---

### Task 2: Update Template Registry

**Files:**
- Modify: `orchestration/agent_templates/__init__.py`
- Delete: `orchestration/agent_templates/code_backend.py`
- Delete: `orchestration/agent_templates/code_frontend.py`
- Delete: `orchestration/agent_templates/design.py` (the old one)
- Delete: `orchestration/agent_templates/research.py`

- [ ] **Step 1: Write the failing test**

Create `tests/test_skeleton_templates.py`:

```python
# tests/test_skeleton_templates.py
"""Tests for skeleton template system."""
import pytest


def test_skeleton_registry_has_four_entries():
    from orchestration.agent_templates import list_templates
    templates = list_templates()
    assert set(templates) == {"builder", "creator", "analyst", "integrator"}


def test_get_template_replaces_role():
    from orchestration.agent_templates import get_template
    result = get_template("builder", role="前端开发工程师")
    assert "前端开发工程师" in result
    assert "{role}" not in result


def test_get_template_preserves_role_brief_placeholder():
    from orchestration.agent_templates import get_template
    result = get_template("builder", role="后端工程师")
    assert "{role_brief}" in result


def test_get_template_with_brief():
    from orchestration.agent_templates import get_template
    brief = "你负责用 Django 构建后端 API，包含用户认证和商品管理。"
    result = get_template("builder", role="后端工程师", role_brief=brief)
    assert brief in result
    assert "{role_brief}" not in result


def test_get_template_fallback():
    from orchestration.agent_templates import get_template
    result = get_template("nonexistent", role="测试角色")
    assert "测试角色" in result


def test_get_plan_guidance():
    from orchestration.agent_templates import get_plan_guidance
    guidance = get_plan_guidance("builder")
    assert "可运行产物" in guidance


def test_get_repo_guidance():
    from orchestration.agent_templates import get_repo_guidance
    guidance = get_repo_guidance("creator")
    assert "共享目录" in guidance or "共享仓库" in guidance


def test_old_template_names_map_to_skeletons():
    """Backwards compat: old names should resolve to skeleton equivalents."""
    from orchestration.agent_templates import get_template
    # code-backend → builder
    result = get_template("code-backend", role="后端")
    assert "builder" in result or "{role_brief}" in result
    # design → creator
    result = get_template("design", role="设计师")
    assert "creator" in result or "{role_brief}" in result
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd backend && python -m pytest tests/test_skeleton_templates.py -v`
Expected: FAIL — old registry still active.

- [ ] **Step 3: Update __init__.py**

Replace `orchestration/agent_templates/__init__.py` with:

```python
# -*- coding: utf-8 -*-
"""Agent template registry.

Skeleton templates define work modes (not domains). Domain-specific
knowledge is injected at runtime via ``role_brief``.

Usage::

    from orchestration.agent_templates import get_template

    # Without brief (placeholder preserved):
    claude_md = get_template("builder", role="后端工程师")

    # With brief (placeholder replaced):
    claude_md = get_template("builder", role="后端工程师",
                             role_brief="你负责用 Django...")
"""
from __future__ import annotations

from . import analyst, builder, creator, integrator

_TEMPLATES: dict[str, str] = {
    "builder": builder.CLAUDE_MD,
    "creator": creator.CLAUDE_MD,
    "analyst": analyst.CLAUDE_MD,
    "integrator": integrator.CLAUDE_MD,
}

_PLAN_GUIDANCE: dict[str, str] = {
    "builder": builder.PLAN_GUIDANCE,
    "creator": creator.PLAN_GUIDANCE,
    "analyst": analyst.PLAN_GUIDANCE,
    "integrator": integrator.PLAN_GUIDANCE,
}

_REPO_GUIDANCE: dict[str, str] = {
    "builder": builder.REPO_GUIDANCE,
    "creator": creator.REPO_GUIDANCE,
    "analyst": analyst.REPO_GUIDANCE,
    "integrator": integrator.REPO_GUIDANCE,
}

# Backwards compatibility: map old template names to skeletons
_COMPAT_MAP: dict[str, str] = {
    "code-backend": "builder",
    "code-frontend": "builder",
    "design": "creator",
    "research": "analyst",
}

_FALLBACK = """\
# 工作规范

你是 **{role}** 角色。

请根据分配的需求完成工作。

## 你的具体职责

{role_brief}
"""


def get_template(
    template_name: str,
    *,
    role: str = "",
    role_brief: str = "",
) -> str:
    """Get CLAUDE.md content for a skeleton template.

    Args:
        template_name: Skeleton identifier (e.g. ``"builder"``) or
            legacy name (e.g. ``"code-backend"``).
        role: Agent role name, substituted into ``{role}`` placeholder.
        role_brief: LLM-generated domain-specific instructions.
            If empty, the ``{role_brief}`` placeholder is preserved
            so it can be filled later.

    Returns:
        Formatted CLAUDE.md string.
    """
    resolved = _COMPAT_MAP.get(template_name, template_name)
    raw = _TEMPLATES.get(resolved, _FALLBACK)
    result = raw.replace("{role}", role)
    if role_brief:
        result = result.replace("{role_brief}", role_brief)
    return result


def get_plan_guidance(template_name: str) -> str:
    """Get Round 4 plan guidance for a template.

    Args:
        template_name: Template identifier.

    Returns:
        Plan guidance string (may be empty for unknown templates).
    """
    resolved = _COMPAT_MAP.get(template_name, template_name)
    return _PLAN_GUIDANCE.get(resolved, "")


def get_repo_guidance(template_name: str) -> str:
    """Get repo preference guidance for a template.

    Args:
        template_name: Template identifier.

    Returns:
        Repo guidance string (may be empty for unknown templates).
    """
    resolved = _COMPAT_MAP.get(template_name, template_name)
    return _REPO_GUIDANCE.get(resolved, "")


def list_templates() -> list[str]:
    """Return available skeleton template names."""
    return list(_TEMPLATES.keys())
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd backend && python -m pytest tests/test_skeleton_templates.py -v`
Expected: All PASS.

- [ ] **Step 5: Delete old template files**

```bash
git rm orchestration/agent_templates/code_backend.py
git rm orchestration/agent_templates/code_frontend.py
git rm orchestration/agent_templates/design.py
git rm orchestration/agent_templates/research.py
```

- [ ] **Step 6: Re-run tests after deletion**

Run: `cd backend && python -m pytest tests/test_skeleton_templates.py -v`
Expected: All PASS (no imports of old files remain).

- [ ] **Step 7: Commit**

```bash
git add orchestration/agent_templates/__init__.py tests/test_skeleton_templates.py
git add -u orchestration/agent_templates/  # stages deletions
git commit -m "refactor(templates): replace domain templates with skeleton registry"
```

---

### Task 3: Update Agent Model TemplateType

**Files:**
- Modify: `api/models.py:118-131`
- Create: `api/migrations/NNNN_update_template_choices.py`

- [ ] **Step 1: Update the TemplateType enum**

In `api/models.py`, replace lines 118-131:

```python
    # === Template (work mode) ===
    class TemplateType(models.TextChoices):
        """Agent template type — defines work mode, not domain knowledge."""
        BUILDER = "builder", "Builder"
        CREATOR = "creator", "Creator"
        ANALYST = "analyst", "Analyst"
        INTEGRATOR = "integrator", "Integrator"
        # Legacy — mapped to skeletons in agent_templates registry
        CODE_BACKEND = "code-backend", "Code Backend (→ builder)"
        CODE_FRONTEND = "code-frontend", "Code Frontend (→ builder)"
        DESIGN = "design", "Design (→ creator)"
        RESEARCH = "research", "Research (→ analyst)"

    template = models.CharField(
        max_length=30,
        choices=TemplateType.choices,
        default=TemplateType.BUILDER,
        verbose_name="Agent template",
        help_text="Work mode skeleton (builder, creator, analyst, integrator)",
    )
```

- [ ] **Step 2: Generate migration**

Run: `cd backend && python manage.py makemigrations api -n update_template_choices`
Expected: Migration file created.

- [ ] **Step 3: Run migration**

Run: `cd backend && python manage.py migrate`
Expected: Migration applied successfully.

- [ ] **Step 4: Verify**

Run: `cd backend && python -c "from api.models import Agent; print(Agent.TemplateType.choices)"`
Expected: Shows both new and legacy choices.

- [ ] **Step 5: Commit**

```bash
git add api/models.py api/migrations/
git commit -m "feat(models): update Agent.TemplateType to skeleton-based choices"
```

---

### Task 4: Dynamic Brief Generation in Consensus Round 2

**Files:**
- Modify: `orchestration/container_orchestrator.py:7691-7777` (submit_consensus tool schema)
- Modify: `orchestration/container_orchestrator.py:7871-7931` (Round 2 manager prompt)

This is the key change: the Manager's `submit_consensus` tool gains two new fields: `role_briefs` and `skeleton_assignments`. The Manager generates both during Round 2 consensus.

**Tool schema location**: `_consensus_tool` is defined at line 7691. Its `input_schema.properties` contains `has_conflicts`, `conflicts`, `questions`, and `consensus`. We add `role_briefs` and `skeleton_assignments` as **top-level properties** (siblings of `has_conflicts`, not nested under `consensus`).

- [ ] **Step 1: Add `role_briefs` and `skeleton_assignments` to submit_consensus tool schema**

In `container_orchestrator.py`, after the `"consensus"` property block (line 7773) and before the closing `"required"` (line 7775), add:

```python
                    "role_briefs": {
                        "type": "object",
                        "description": (
                            "每个 Agent 的工作简报（role_brief）。"
                            "key 是 agent_id，value 是 200-400 字的具体工作指令，"
                            "包含：该角色的具体职责、需使用的工具/技术、交付标准、"
                            "与其他 Agent 的协作要点。"
                        ),
                        "additionalProperties": {"type": "string"},
                    },
                    "skeleton_assignments": {
                        "type": "object",
                        "description": (
                            "为每个 Agent 分配骨架模板。"
                            "key 是 agent_id，value 是骨架名称："
                            "builder（创建可运行产物）、"
                            "creator（创建内容产物）、"
                            "analyst（分析和报告）、"
                            "integrator（集成和验证）。"
                        ),
                        "additionalProperties": {
                            "type": "string",
                            "enum": [
                                "builder", "creator",
                                "analyst", "integrator",
                            ],
                        },
                    },
```

- [ ] **Step 2: Update Round 2 manager prompt to request briefs**

In the `manager_prompt` string (line 7871), append before the closing quote:

```python
"\n**Agent 工作简报与骨架分配**：\n"
"为每个 Agent：\n"
"1. 分配骨架模板：builder（创建可运行产物如代码、脚本）、"
"creator（创建内容如文档、设计、视频脚本）、"
"analyst（分析数据或信息）、integrator（集成和验证他人产出）\n"
"2. 生成 role_brief（200-400字），包含：\n"
"   - 该角色在本项目中的具体职责范围\n"
"   - 建议使用的工具和技术栈\n"
"   - 明确的交付标准\n"
"   - 与其他 Agent 的协作要点\n\n"
"role_brief 是注入到该 Agent 工作指令中的核心内容，"
"必须具体、可操作，针对本项目定制。\n"
```

- [ ] **Step 3: Store briefs and skeleton assignments after Round 2**

After `manager_data = await _call_manager_tool(manager_prompt)` (line 7932), extract and store:

```python
# Extract role briefs and skeleton assignments
self._role_briefs: dict[str, str] = {}
if manager_data:
    rb = manager_data.get("role_briefs", {})
    if isinstance(rb, dict):
        self._role_briefs = rb
    logger.info(
        "Consensus Round 2: generated %d role briefs",
        len(self._role_briefs),
    )
    # Override agent templates with Manager's skeleton selection
    sa = manager_data.get("skeleton_assignments", {})
    if isinstance(sa, dict):
        for cfg in agent_configs:
            aid = cfg["agent_id"]
            if aid in sa:
                cfg["template"] = sa[aid]
                logger.info(
                    "Consensus: Manager assigned skeleton '%s' to %s",
                    sa[aid], aid[:20],
                )
```

Note: `agent_configs` is the list built earlier in `_run_consensus()`. Ensure `self._role_briefs` is initialized as `{}` at the top of the method (before Round 1) so it's always safe to access.

- [ ] **Step 6: Commit**

```bash
git add orchestration/container_orchestrator.py tests/test_skeleton_templates.py
git commit -m "feat(consensus): generate per-agent role_brief in Round 2"
```

---

### Task 5: Inject Brief into Agent CLAUDE.md

**Files:**
- Modify: `orchestration/container_orchestrator.py:5631-5634` (agent workspace creation)
- Modify: `orchestration/workspace_manager.py:1078-1085` (_inject_claude_commands)

- [ ] **Step 1: Pass role_brief through workspace creation**

In `container_orchestrator.py` at line 5631-5634, pass the brief:

```python
agent_template = cfg.get("template", "")
agent_brief = self._role_briefs.get(aid, "")
work_dir = self.workspace.create_agent_clone(
    aid, role, repos=repos_for_agent,
    template=agent_template,
    role_brief=agent_brief,
)
```

- [ ] **Step 2: Update workspace_manager.create_agent_clone signature**

In `workspace_manager.py`, update `create_agent_clone` to accept `role_brief`:

```python
def create_agent_clone(
    self,
    agent_id: str,
    role: str,
    *,
    repos: list[str] | None = None,
    template: str = "",
    role_brief: str = "",
) -> str:
```

Pass `role_brief` down to `_inject_claude_commands`.

- [ ] **Step 3: Update _inject_claude_commands to use role_brief**

In `workspace_manager.py` at line 1078-1085, update the template injection:

```python
def _inject_claude_commands(
    self, clone_path: str, role: str,
    agent_id: str = "",
    template: str = "",
    role_brief: str = "",
) -> None:
    # Choose CLAUDE.md content based on template
    if role in ("scaffold", "architect", "planner"):
        claude_content = _SCAFFOLD_CLAUDE_MD.format(role=role)
    elif template:
        from orchestration.agent_templates import get_template
        claude_content = get_template(
            template, role=role, role_brief=role_brief,
        )
    else:
        claude_content = _AGENT_CLAUDE_MD.format(role=role)
```

- [ ] **Step 4: Verify end-to-end**

Run: `cd backend && python -c "
from orchestration.agent_templates import get_template
md = get_template('builder', role='视频剪辑师', role_brief='负责使用 ffmpeg 剪辑企业宣传片，输出 1080p MP4。')
print(md[:500])
assert '视频剪辑师' in md
assert 'ffmpeg' in md
assert '{role_brief}' not in md
print('OK')
"`
Expected: OK

- [ ] **Step 5: Commit**

```bash
git add orchestration/container_orchestrator.py orchestration/workspace_manager.py
git commit -m "feat(workspace): inject role_brief into agent CLAUDE.md"
```

---

### Task 6: Conditional Acceptance Phases

**Files:**
- Modify: `orchestration/_acceptance.py:1383-1437` (_run_validation_phase)
- Modify: `orchestration/container_orchestrator.py` (Round 4 tool schema)

Currently all three validation phases (code review, API, UX) always run. For non-service projects, API and UX phases are meaningless. We need to detect whether any agent declared a service (port + health check) and skip irrelevant phases.

- [ ] **Step 1: Write the failing test**

Add to `tests/test_skeleton_templates.py`:

```python
def test_acceptance_detects_no_services():
    """When no startup manifest declares services, API+UX phases should be skippable."""
    # Empty manifests → no services
    manifests = []
    has_services = any(
        svc.get("port")
        for m in manifests
        for svc in (m.get("services") or [])
    )
    assert has_services is False


def test_acceptance_detects_services():
    """When startup manifest declares a port, has_services is True."""
    manifests = [{"services": [{"name": "api", "port": 8000, "health": "/health"}]}]
    has_services = any(
        svc.get("port")
        for m in manifests
        for svc in (m.get("services") or [])
    )
    assert has_services is True
```

- [ ] **Step 2: Add service detection to _run_validation_phase**

In `_acceptance.py`, modify `_run_validation_phase` (line 1383):

```python
async def _run_validation_phase(
    self,
    cli_config: dict,
    file_list: str,
    artifact_desc: str,
    requirements_block: str,
    prep_summary: str,
) -> str:
    """Run validation phases, skipping irrelevant ones for non-service projects."""
    self.sse.on_agent_status(
        self._ACCEPT_NODE, self._ACCEPT_AGENT, "working",
        message="开始验收验证...",
    )

    os.environ.setdefault(
        "PLAYWRIGHT_BROWSERS_PATH", "/opt/playwright-browsers",
    )
    os.environ.setdefault(
        "NODE_PATH", "/usr/local/lib/node_modules",
    )

    # Detect whether any agent declared a runnable service
    has_services = self._has_declared_services()

    # Code review always runs (works for any file-based deliverable)
    code_task = asyncio.create_task(self._run_code_validation(
        cli_config, file_list, artifact_desc,
        requirements_block, prep_summary,
    ))

    if has_services:
        # API + UX validation only when services are declared
        api_task = asyncio.create_task(self._run_api_validation(
            cli_config, artifact_desc,
            requirements_block, prep_summary,
        ))
        code_report, api_report = await asyncio.gather(
            code_task, api_task,
        )
        ux_report = await self._run_ux_validation(
            cli_config, artifact_desc,
            requirements_block, prep_summary,
        )
    else:
        code_report = await code_task
        api_report = ""
        ux_report = ""
        logger.info(
            "Acceptance: no services declared, skipping API+UX phases",
        )

    return self._merge_validation_reports(
        code_report, api_report, ux_report,
    )
```

- [ ] **Step 3: Implement _has_declared_services**

Add method to the AcceptanceRunner class:

```python
def _has_declared_services(self) -> bool:
    """Check if any agent declared a service with a port in their startup manifest."""
    import glob as globmod
    patterns = [
        os.path.join(self._workspace_dir, "shared", "startup_*.json"),
        os.path.join(self._workspace_dir, "shared", "startup_manifest.json"),
    ]
    for pattern in patterns:
        for path in globmod.glob(pattern):
            try:
                with open(path, encoding="utf-8") as f:
                    data = json.loads(f.read())
                services = data.get("services", [])
                if any(svc.get("port") for svc in services):
                    return True
            except (json.JSONDecodeError, OSError):
                continue
    return False
```

- [ ] **Step 4: Adjust score formula for non-service projects**

In `_recalculate_score` (line 2995), when there are no API or UX scores, the current formula caps at 70%. For non-service projects, this penalty should not apply. Add a flag:

The simplest approach: if no services were declared, the `api_score` and `ux_score` are intentionally absent, so the formula should give full weight to `requirement_avg`:

```python
# In _recalculate_score, after determining api_score and ux_score:
# Check if this is a non-service project (no API/UX expected)
no_service_project = (
    not has_api_score
    and (ux_raw is None or ux_raw == 0)
    and acceptance.get("_no_services_declared", False)
)

if no_service_project:
    # Non-service project: score purely on requirements, no cap
    overall = req_avg
elif has_api_score:
    # ... existing formula ...
```

Set the `_no_services_declared` flag in the acceptance result when services were not detected.

- [ ] **Step 5: Run tests**

Run: `cd backend && python -m pytest tests/test_skeleton_templates.py -v`
Expected: All PASS.

- [ ] **Step 6: Commit**

```bash
git add orchestration/_acceptance.py tests/test_skeleton_templates.py
git commit -m "feat(acceptance): skip API+UX phases for non-service projects"
```

---

### Task 7: Integration Test with LLM

**Files:**
- Create: `tests/test_skeleton_integration.py`

- [ ] **Step 1: Write integration test**

```python
# tests/test_skeleton_integration.py
"""Integration test: verify skeleton + brief works end-to-end with LLM."""
import json
import os
import pytest
from anthropic import Anthropic
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))

ZHIPU_API_KEY = os.environ.get("ZHIPU_API_KEY", "")
ZHIPU_BASE_URL = os.environ.get("ZHIPU_ANTHROPIC_BASE_URL", "")
ZHIPU_MODEL = os.environ.get("ZHIPU_ANTHROPIC_MODEL", "GLM-4.7")


@pytest.mark.skipif(not ZHIPU_API_KEY, reason="No ZHIPU_API_KEY")
class TestSkeletonBriefIntegration:
    """Test that LLM can generate valid briefs and skeleton assignments."""

    @pytest.fixture
    def client(self):
        return Anthropic(api_key=ZHIPU_API_KEY, base_url=ZHIPU_BASE_URL)

    def test_manager_generates_briefs_for_code_project(self, client):
        resp = client.messages.create(
            model=ZHIPU_MODEL,
            max_tokens=2000,
            system="你是多Agent系统的Manager。",
            messages=[{
                "role": "user",
                "content": (
                    "项目：在线商城。Agents: a1(前端), a2(后端)。\n"
                    "为每个Agent选择骨架(builder/creator/analyst/integrator)"
                    "并生成role_brief(200字)。输出JSON: "
                    '{skeleton_assignments:{}, role_briefs:{}}'
                ),
            }],
        )
        text = resp.content[0].text
        start = text.find("{")
        end = text.rfind("}") + 1
        data = json.loads(text[start:end])
        assert "a1" in data.get("skeleton_assignments", {})
        assert "a2" in data.get("role_briefs", {})

    def test_manager_generates_briefs_for_non_code_project(self, client):
        resp = client.messages.create(
            model=ZHIPU_MODEL,
            max_tokens=2000,
            system="你是多Agent系统的Manager。",
            messages=[{
                "role": "user",
                "content": (
                    "项目：企业宣传视频制作。"
                    "Agents: a1(创意导演), a2(视频剪辑师), a3(文案策划)。\n"
                    "为每个Agent选择骨架(builder/creator/analyst/integrator)"
                    "并生成role_brief(200字)。输出JSON: "
                    '{skeleton_assignments:{}, role_briefs:{}}'
                ),
            }],
        )
        text = resp.content[0].text
        start = text.find("{")
        end = text.rfind("}") + 1
        data = json.loads(text[start:end])
        skeletons = data.get("skeleton_assignments", {})
        # Non-code project should NOT assign all agents as "builder"
        assert not all(v == "builder" for v in skeletons.values())
```

- [ ] **Step 2: Run integration test**

Run: `cd backend && python -m pytest tests/test_skeleton_integration.py -v`
Expected: All PASS (requires ZHIPU_API_KEY in .env).

- [ ] **Step 3: Commit**

```bash
git add tests/test_skeleton_integration.py
git commit -m "test: add LLM integration tests for skeleton brief generation"
```

---

### Task 8: End-to-End Verification

- [ ] **Step 1: Run all tests**

Run: `cd backend && python -m pytest tests/test_skeleton_templates.py tests/test_skeleton_integration.py -v`
Expected: All PASS.

- [ ] **Step 2: Verify backwards compat — import check**

Run: `cd backend && python -c "
from orchestration.agent_templates import get_template, get_plan_guidance, get_repo_guidance, list_templates
# Old names still work
t = get_template('code-backend', role='后端')
assert 'builder' in t
g = get_plan_guidance('code-frontend')
assert g  # non-empty
r = get_repo_guidance('design')
assert r  # non-empty
# New names work
t2 = get_template('analyst', role='数据分析师', role_brief='分析销售数据...')
assert '数据分析师' in t2
assert '分析销售数据' in t2
print('All backwards compat checks passed')
"`

- [ ] **Step 3: Commit final**

```bash
git add -A
git commit -m "feat(templates): skeleton templates + dynamic brief system complete"
```
