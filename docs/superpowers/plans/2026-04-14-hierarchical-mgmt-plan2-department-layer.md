# Hierarchical Management — Sub-plan 2: Department Layer

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the manager MCP server, department manager Skills, and workspace isolation — enabling department managers to autonomously coordinate agents within their department.

**Architecture:** A new `manager-mcp` stdio MCP server (FastMCP) runs inside each department manager's Claude Code container, providing tools to manage agents via A2A HTTP. Five structured Skills guide the department manager through consensus → assign → monitor → review → fix. Workspace manager creates dept-level isolated directories.

**Tech Stack:** Python 3, FastMCP (`mcp.server.fastmcp`), httpx (A2A HTTP), YAML frontmatter Skills

**Spec:** `docs/superpowers/specs/2026-04-13-hierarchical-management-design.md`

**Depends on:** Sub-plan 1 (Department model, Event Bus)

---

## File Structure

| File | Action | Responsibility |
|------|--------|---------------|
| `orchestration/manager_mcp/__init__.py` | Create | Package init |
| `orchestration/manager_mcp/__main__.py` | Create | Entry point: `python3 -m orchestration.manager_mcp` |
| `orchestration/manager_mcp/server.py` | Create | FastMCP server with 7 manager tools |
| `orchestration/manager_mcp/a2a_client.py` | Create | Thin wrapper for A2A HTTP calls to agents |
| `orchestration/dept_manager_skills.py` | Create | 5 department manager Skill templates as string constants |
| `orchestration/workspace_manager.py` | Modify | Add dept-level workspace creation |
| `tests/test_manager_mcp.py` | Create | Unit tests for MCP tools (mocked A2A) |
| `tests/test_dept_manager_skills.py` | Create | Skill template validation tests |
| `tests/test_workspace_dept.py` | Create | Workspace isolation tests |

---

### Task 1: A2A Client Wrapper

**Files:**
- Create: `orchestration/manager_mcp/a2a_client.py`
- Create: `orchestration/manager_mcp/__init__.py`
- Create: `tests/test_manager_mcp.py`

This thin wrapper encapsulates HTTP calls to agent A2A endpoints, used by the MCP tools.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_manager_mcp.py
"""Tests for manager MCP a2a_client."""
import json
import pytest
from unittest.mock import AsyncMock, patch


@pytest.mark.asyncio
async def test_push_task_to_agent():
    """Push a task to an agent's task board."""
    from orchestration.manager_mcp.a2a_client import ManagerA2AClient

    client = ManagerA2AClient(base_urls={"agent-1": "http://localhost:48001"})

    mock_resp = AsyncMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"tasks": [{"id": "t1", "status": "pending"}]}

    with patch("httpx.AsyncClient.post", return_value=mock_resp) as mock_post:
        result = await client.push_task("agent-1", "实现登录功能", {"priority": "high"})
        assert result["tasks"][0]["id"] == "t1"
        mock_post.assert_called_once()


@pytest.mark.asyncio
async def test_get_agent_status():
    """Query agent board status."""
    from orchestration.manager_mcp.a2a_client import ManagerA2AClient

    client = ManagerA2AClient(base_urls={"agent-1": "http://localhost:48001"})

    mock_resp = AsyncMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "tasks": [
            {"id": "t1", "status": "completed", "description": "登录功能"},
        ]
    }

    with patch("httpx.AsyncClient.get", return_value=mock_resp):
        result = await client.get_board("agent-1")
        assert result["tasks"][0]["status"] == "completed"


@pytest.mark.asyncio
async def test_push_task_unknown_agent():
    """Push to unknown agent raises KeyError."""
    from orchestration.manager_mcp.a2a_client import ManagerA2AClient

    client = ManagerA2AClient(base_urls={})
    with pytest.raises(KeyError, match="unknown-agent"):
        await client.push_task("unknown-agent", "task", {})


@pytest.mark.asyncio
async def test_health_check():
    """Health check returns True for healthy agent."""
    from orchestration.manager_mcp.a2a_client import ManagerA2AClient

    client = ManagerA2AClient(base_urls={"agent-1": "http://localhost:48001"})

    mock_resp = AsyncMock()
    mock_resp.status_code = 200

    with patch("httpx.AsyncClient.get", return_value=mock_resp):
        healthy = await client.health_check("agent-1")
        assert healthy is True
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd backend && python -m pytest tests/test_manager_mcp.py -v`
Expected: FAIL — module does not exist.

- [ ] **Step 3: Create package and implement a2a_client**

```python
# orchestration/manager_mcp/__init__.py
"""Manager MCP server package for department managers."""

# orchestration/manager_mcp/a2a_client.py
# -*- coding: utf-8 -*-
"""Thin A2A HTTP client for department manager → agent communication.

Wraps the task board REST API that agents expose. Used by the
manager MCP server tools.
"""
from __future__ import annotations

import json
import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# Match the existing orchestrator timeout pattern
_DEFAULT_TIMEOUT = 30


class ManagerA2AClient:
    """HTTP client for managing agents via their A2A task board API.

    Args:
        base_urls: Dict mapping agent_id → base URL
            (e.g. ``{"agent-1": "http://localhost:48001"}``).
    """

    def __init__(self, base_urls: dict[str, str]) -> None:
        self._urls = base_urls

    def _url(self, agent_id: str) -> str:
        """Resolve agent URL, raising KeyError if not found."""
        if agent_id not in self._urls:
            raise KeyError(agent_id)
        return self._urls[agent_id]

    async def push_task(
        self,
        agent_id: str,
        description: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict:
        """Push a task to agent's task board.

        Args:
            agent_id: Target agent identifier.
            description: Task description text.
            metadata: Optional metadata dict.

        Returns:
            Response dict from agent's task board.
        """
        url = self._url(agent_id)
        payload = {
            "tasks": [{
                "description": description,
                "metadata": metadata or {},
            }],
        }
        async with httpx.AsyncClient(timeout=_DEFAULT_TIMEOUT) as http:
            resp = await http.post(
                f"{url}/taskboard/tasks",
                json=payload,
            )
            resp.raise_for_status()
            return resp.json()

    async def get_board(self, agent_id: str) -> dict:
        """Get agent's task board state.

        Args:
            agent_id: Target agent identifier.

        Returns:
            Board state dict with tasks list.
        """
        url = self._url(agent_id)
        async with httpx.AsyncClient(timeout=_DEFAULT_TIMEOUT) as http:
            resp = await http.get(f"{url}/taskboard")
            resp.raise_for_status()
            return resp.json()

    async def health_check(self, agent_id: str) -> bool:
        """Check if agent is healthy.

        Args:
            agent_id: Target agent identifier.

        Returns:
            True if agent responds with 200 to /health.
        """
        url = self._url(agent_id)
        try:
            async with httpx.AsyncClient(timeout=5) as http:
                resp = await http.get(f"{url}/health")
                return resp.status_code == 200
        except (httpx.ConnectError, httpx.ReadTimeout):
            return False

    async def collect_files(
        self, agent_id: str, pattern: str = "**/*",
    ) -> list[str]:
        """List files in agent's workspace matching a pattern.

        Uses the agent's file listing endpoint if available,
        otherwise returns empty list.

        Args:
            agent_id: Target agent identifier.
            pattern: Glob pattern for file matching.

        Returns:
            List of file paths.
        """
        url = self._url(agent_id)
        try:
            async with httpx.AsyncClient(timeout=_DEFAULT_TIMEOUT) as http:
                resp = await http.get(
                    f"{url}/workspace/files",
                    params={"pattern": pattern},
                )
                if resp.status_code == 200:
                    return resp.json().get("files", [])
        except (httpx.ConnectError, httpx.ReadTimeout):
            pass
        return []
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd backend && python -m pytest tests/test_manager_mcp.py -v`
Expected: All PASS.

- [ ] **Step 5: Commit**

```bash
git add orchestration/manager_mcp/ tests/test_manager_mcp.py
git commit -m "feat(manager-mcp): A2A client wrapper for dept manager → agent communication"
```

---

### Task 2: Manager MCP Server

**Files:**
- Create: `orchestration/manager_mcp/server.py`
- Create: `orchestration/manager_mcp/__main__.py`
- Modify: `tests/test_manager_mcp.py`

The MCP server uses FastMCP (same pattern as peer-comm and reflection). It exposes 7 tools for department managers to manage their agents.

- [ ] **Step 1: Write the failing test**

Add to `tests/test_manager_mcp.py`:

```python
def test_server_has_required_tools():
    """Manager MCP server exposes all 7 required tools."""
    # Import and check tool registration
    import orchestration.manager_mcp.server as srv
    tool_names = {t.name for t in srv.mcp.list_tools()}
    expected = {
        "assign_task",
        "get_agent_status",
        "collect_deliverables",
        "trigger_qa",
        "report_to_orchestrator",
        "listen_cross_domain_events",
        "send_peer_message",
    }
    assert expected.issubset(tool_names), f"Missing: {expected - tool_names}"
```

- [ ] **Step 2: Implement server.py**

```python
# orchestration/manager_mcp/server.py
# -*- coding: utf-8 -*-
"""Manager MCP server — tools for department managers to manage agents.

Launched as stdio MCP server inside the department manager's
Claude Code container: ``python3 -m orchestration.manager_mcp``

Environment variables:
    AGENT_URLS: JSON dict mapping agent_id → base URL
    QA_AGENT_URL: URL of this department's QA agent
    ORCHESTRATOR_URL: URL of the orchestrator's event bus API
    DEPT_NAME: This department's name
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any

logger = logging.getLogger(__name__)


def _get_mcp():
    """Lazy-init FastMCP to avoid import errors in test environments."""
    from mcp.server.fastmcp import FastMCP
    return FastMCP("manager-mcp")


mcp = _get_mcp()

# Read config from environment
_AGENT_URLS: dict[str, str] = json.loads(os.environ.get("AGENT_URLS", "{}"))
_QA_URL: str = os.environ.get("QA_AGENT_URL", "")
_ORCH_URL: str = os.environ.get("ORCHESTRATOR_URL", "")
_DEPT_NAME: str = os.environ.get("DEPT_NAME", "")


def _get_client():
    """Get or create A2A client singleton."""
    from .a2a_client import ManagerA2AClient
    return ManagerA2AClient(base_urls=_AGENT_URLS)


@mcp.tool()
async def assign_task(
    agent_id: str,
    task_description: str,
    brief: str = "",
    metadata: str = "{}",
) -> str:
    """给 Agent 分配任务。

    Args:
        agent_id: 目标 Agent ID
        task_description: 任务描述
        brief: 角色工作简报（可选）
        metadata: JSON 格式的元数据（可选）

    Returns:
        任务分配结果的 JSON 字符串
    """
    client = _get_client()
    meta = json.loads(metadata) if metadata else {}
    if brief:
        meta["role_brief"] = brief
    result = await client.push_task(agent_id, task_description, meta)
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
async def get_agent_status(agent_id: str) -> str:
    """查询 Agent 的任务状态和进度。

    Args:
        agent_id: 目标 Agent ID

    Returns:
        Agent 任务板状态的 JSON 字符串
    """
    client = _get_client()
    result = await client.get_board(agent_id)
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
async def collect_deliverables(agent_id: str) -> str:
    """收集 Agent 的交付物文件列表。

    Args:
        agent_id: 目标 Agent ID

    Returns:
        交付物文件列表的 JSON 字符串
    """
    client = _get_client()
    files = await client.collect_files(agent_id)
    return json.dumps({"agent_id": agent_id, "files": files}, ensure_ascii=False, indent=2)


@mcp.tool()
async def trigger_qa(
    acceptance_criteria: str,
    deliverables_summary: str = "",
) -> str:
    """触发部门 QA Agent 进行验收。

    将验收标准和交付物摘要发送给 QA Agent。

    Args:
        acceptance_criteria: 验收标准（详细描述）
        deliverables_summary: 交付物摘要（可选）

    Returns:
        QA 任务触发结果
    """
    if not _QA_URL:
        return json.dumps({"error": "QA_AGENT_URL not configured"})

    import httpx
    payload = {
        "tasks": [{
            "description": f"执行部门验收。\n\n## 验收标准\n{acceptance_criteria}\n\n## 交付物\n{deliverables_summary}",
            "metadata": {"type": "dept_qa", "dept": _DEPT_NAME},
        }],
    }
    async with httpx.AsyncClient(timeout=30) as http:
        resp = await http.post(f"{_QA_URL}/taskboard/tasks", json=payload)
        return json.dumps(resp.json(), ensure_ascii=False, indent=2)


@mcp.tool()
async def report_to_orchestrator(
    event_type: str,
    payload: str = "{}",
) -> str:
    """向总经理（Orchestrator）上报事件。

    Args:
        event_type: 事件类型，如 "dept_complete", "dependency_ready", "help_needed"
        payload: JSON 格式的事件数据

    Returns:
        上报结果
    """
    if not _ORCH_URL:
        return json.dumps({"error": "ORCHESTRATOR_URL not configured"})

    import httpx
    data = {
        "source": _DEPT_NAME,
        "event_type": event_type,
        "payload": json.loads(payload) if payload else {},
    }
    async with httpx.AsyncClient(timeout=10) as http:
        resp = await http.post(f"{_ORCH_URL}/events/publish", json=data)
        return json.dumps(resp.json(), ensure_ascii=False, indent=2)


@mcp.tool()
async def listen_cross_domain_events() -> str:
    """监听来自其他部门或总经理的跨域事件。

    Returns:
        事件列表的 JSON 字符串
    """
    if not _ORCH_URL:
        return json.dumps({"error": "ORCHESTRATOR_URL not configured"})

    import httpx
    async with httpx.AsyncClient(timeout=10) as http:
        resp = await http.get(
            f"{_ORCH_URL}/events/subscribe",
            params={"target": _DEPT_NAME},
        )
        return json.dumps(resp.json(), ensure_ascii=False, indent=2)


@mcp.tool()
async def send_peer_message(
    target_dept: str,
    message: str,
) -> str:
    """通过总经理中转，给其他部门经理发消息。

    Args:
        target_dept: 目标部门名称
        message: 消息内容

    Returns:
        发送结果
    """
    if not _ORCH_URL:
        return json.dumps({"error": "ORCHESTRATOR_URL not configured"})

    import httpx
    data = {
        "source": _DEPT_NAME,
        "event_type": "peer_message",
        "payload": {"message": message},
        "target": target_dept,
    }
    async with httpx.AsyncClient(timeout=10) as http:
        resp = await http.post(f"{_ORCH_URL}/events/publish", json=data)
        return json.dumps(resp.json(), ensure_ascii=False, indent=2)
```

- [ ] **Step 3: Create __main__.py**

```python
# orchestration/manager_mcp/__main__.py
"""Entry point: python3 -m orchestration.manager_mcp"""
from .server import mcp

if __name__ == "__main__":
    mcp.run(transport="stdio")
```

- [ ] **Step 4: Run tests**

Run: `cd backend && python -m pytest tests/test_manager_mcp.py -v`
Expected: All PASS.

- [ ] **Step 5: Commit**

```bash
git add orchestration/manager_mcp/server.py orchestration/manager_mcp/__main__.py tests/test_manager_mcp.py
git commit -m "feat(manager-mcp): MCP server with 7 department management tools"
```

---

### Task 3: Department Manager Skills

**Files:**
- Create: `orchestration/dept_manager_skills.py`
- Create: `tests/test_dept_manager_skills.py`

5 structured Skills as string constants, following the existing SKILL.md pattern (YAML frontmatter + markdown body).

- [ ] **Step 1: Write the failing test**

```python
# tests/test_dept_manager_skills.py
"""Tests for department manager Skills."""
import pytest


def test_all_five_skills_defined():
    """All 5 required skills exist as non-empty strings."""
    from orchestration.dept_manager_skills import (
        SKILL_DEPT_CONSENSUS,
        SKILL_DEPT_ASSIGN,
        SKILL_DEPT_MONITOR,
        SKILL_DEPT_REVIEW,
        SKILL_DEPT_FIX,
    )
    for name, skill in [
        ("consensus", SKILL_DEPT_CONSENSUS),
        ("assign", SKILL_DEPT_ASSIGN),
        ("monitor", SKILL_DEPT_MONITOR),
        ("review", SKILL_DEPT_REVIEW),
        ("fix", SKILL_DEPT_FIX),
    ]:
        assert isinstance(skill, str), f"{name} is not a string"
        assert len(skill) > 100, f"{name} is too short"


def test_skills_have_yaml_frontmatter():
    """Each skill starts with YAML frontmatter."""
    from orchestration.dept_manager_skills import (
        SKILL_DEPT_CONSENSUS,
        SKILL_DEPT_ASSIGN,
        SKILL_DEPT_MONITOR,
        SKILL_DEPT_REVIEW,
        SKILL_DEPT_FIX,
    )
    for name, skill in [
        ("consensus", SKILL_DEPT_CONSENSUS),
        ("assign", SKILL_DEPT_ASSIGN),
        ("monitor", SKILL_DEPT_MONITOR),
        ("review", SKILL_DEPT_REVIEW),
        ("fix", SKILL_DEPT_FIX),
    ]:
        assert skill.strip().startswith("---"), f"{name} missing YAML frontmatter"
        # Must have closing ---
        parts = skill.strip().split("---")
        assert len(parts) >= 3, f"{name} frontmatter not closed"


def test_skills_have_name_and_description():
    """Each skill's frontmatter contains name and description."""
    from orchestration.dept_manager_skills import (
        SKILL_DEPT_CONSENSUS,
        SKILL_DEPT_ASSIGN,
        SKILL_DEPT_MONITOR,
        SKILL_DEPT_REVIEW,
        SKILL_DEPT_FIX,
    )
    for name, skill in [
        ("consensus", SKILL_DEPT_CONSENSUS),
        ("assign", SKILL_DEPT_ASSIGN),
        ("monitor", SKILL_DEPT_MONITOR),
        ("review", SKILL_DEPT_REVIEW),
        ("fix", SKILL_DEPT_FIX),
    ]:
        assert "name:" in skill, f"{name} missing 'name:' in frontmatter"
        assert "description:" in skill, f"{name} missing 'description:' in frontmatter"


def test_consensus_skill_references_mcp_tools():
    """Consensus skill mentions manager MCP tools."""
    from orchestration.dept_manager_skills import SKILL_DEPT_CONSENSUS
    assert "assign_task" in SKILL_DEPT_CONSENSUS or "get_agent_status" in SKILL_DEPT_CONSENSUS


def test_review_skill_references_qa():
    """Review skill mentions triggering QA."""
    from orchestration.dept_manager_skills import SKILL_DEPT_REVIEW
    assert "trigger_qa" in SKILL_DEPT_REVIEW or "QA" in SKILL_DEPT_REVIEW


def test_fix_skill_references_incremental():
    """Fix skill mentions incremental round."""
    from orchestration.dept_manager_skills import SKILL_DEPT_FIX
    assert "增量" in SKILL_DEPT_FIX or "修复" in SKILL_DEPT_FIX


def test_get_dept_manager_skills_returns_dict():
    """Helper returns skill name → content dict."""
    from orchestration.dept_manager_skills import get_dept_manager_skills
    skills = get_dept_manager_skills()
    assert isinstance(skills, dict)
    assert set(skills.keys()) == {
        "dept-consensus", "dept-assign", "dept-monitor", "dept-review", "dept-fix",
    }
```

- [ ] **Step 2: Implement dept_manager_skills.py**

```python
# orchestration/dept_manager_skills.py
# -*- coding: utf-8 -*-
"""Department manager Skills — structured workflow for dept managers.

Each skill is a SKILL.md template injected into the department
manager's ``.claude/skills/`` directory. The manager invokes them
via ``/dept-consensus``, ``/dept-assign``, etc.
"""
from __future__ import annotations

SKILL_DEPT_CONSENSUS = """\
---
name: dept-consensus
description: >
  部门分会共识：和本部门 Agent 讨论技术方案、确定分工和仓库拆分。
  这是部门经理启动后的第一个 Skill。
---

## 部门分会共识

你是部门经理。执行以下步骤和本部门的 Agent 达成共识。

### 第 1 步：了解部门配置

读取 `/workspace/dept-config.json`，了解：
- 本部门名称和职责描述
- 分配给本部门的需求列表
- 本部门的 Agent 列表（ID、角色）
- 跨域依赖（需要等待或提供什么）

### 第 2 步：逐个联系 Agent

使用 `get_agent_status` 工具确认每个 Agent 已就绪。

### 第 3 步：讨论方案

向每个 Agent 提出以下问题（通过 `assign_task` 发送讨论任务）：
1. 你对分配的需求有什么技术方案？
2. 需要什么工具和依赖？
3. 预计的交付物是什么？
4. 和其他 Agent 有什么依赖关系？

### 第 4 步：综合分歧

收集所有 Agent 的回答，识别分歧点，提出解决方案。

### 第 5 步：确定分工

输出最终分工方案，包含：
- 每个 Agent 的具体职责
- 仓库/目录拆分（如果是代码项目）
- Agent 之间的依赖顺序
- 跨域依赖的处理方式

完成后执行 `/dept-assign` 进入任务分配。
"""

SKILL_DEPT_ASSIGN = """\
---
name: dept-assign
description: >
  任务分配：给每个 Agent 生成 brief、分配具体任务，给 QA 生成验收标准。
---

## 任务分配

基于分会共识的结果，给每个 Agent 分配任务。

### 第 1 步：为每个 Agent 生成 brief

根据共识中确定的分工，为每个 Agent 生成 role_brief（200-400 字），包含：
- 该 Agent 在本项目中的具体职责
- 需要使用的工具和技术栈
- 交付标准
- 与其他 Agent 的协作要点

### 第 2 步：分配任务

使用 `assign_task` 工具给每个 Agent 推送任务：
- task_description: 具体任务描述
- brief: 第 1 步生成的 role_brief
- metadata: 包含优先级、依赖关系等

### 第 3 步：生成验收标准

为本部门的 QA Agent 生成验收标准文档，写入 `/workspace/shared/acceptance/criteria.md`：
- 每个 Agent 的预期交付物
- 每个交付物的验收方法（build 检查、文件存在、格式校验、LLM 审查等）
- 通过/失败的判定标准

### 第 4 步：通知跨域依赖

如果本部门的工作依赖其他部门，使用 `report_to_orchestrator` 上报：
- event_type: "dependency_needed"
- payload: 描述需要什么、来自哪个部门

如果本部门能提供其他部门需要的产出，上报：
- event_type: "dependency_ready"
- payload: 描述提供了什么

完成后执行 `/dept-monitor` 进入执行监控。
"""

SKILL_DEPT_MONITOR = """\
---
name: dept-monitor
description: >
  执行监控：监控 Agent 进度，处理依赖和冲突，等待所有 Agent 完成。
---

## 执行监控

Agent 已经在执行任务。你的职责是监控进度、处理问题。

### 持续监控循环

每隔一段时间执行以下检查：

1. **查询 Agent 状态**：使用 `get_agent_status` 检查每个 Agent 的任务完成情况
2. **检查跨域事件**：使用 `listen_cross_domain_events` 查看是否有其他部门的通知
3. **处理问题**：
   - Agent 遇到困难 → 提供指导或调整任务
   - 跨域依赖就绪 → 通知相关 Agent
   - Agent 之间冲突 → 协调解决

### 完成判定

当所有 Agent 的任务状态为 "completed" 时，执行 `/dept-review` 进入验收。

如果某个 Agent 长时间无进展，可以：
- 通过 `assign_task` 发送提醒
- 调整任务分配
- 向总经理上报（`report_to_orchestrator`，event_type: "help_needed"）
"""

SKILL_DEPT_REVIEW = """\
---
name: dept-review
description: >
  部门验收：收集 Agent 产出，交给 QA Agent 验收，获取验收报告。
---

## 部门验收

所有 Agent 完成任务后，启动部门级验收。

### 第 1 步：收集交付物

使用 `collect_deliverables` 收集每个 Agent 的交付物清单。

汇总写入 `/workspace/shared/acceptance/deliverables_summary.md`。

### 第 2 步：触发 QA 验收

使用 `trigger_qa` 工具，传入：
- acceptance_criteria: 之前在 /dept-assign 生成的验收标准
- deliverables_summary: 第 1 步收集的交付物摘要

### 第 3 步：等待 QA 结果

使用 `get_agent_status` 查询 QA Agent 的任务完成状态。
QA Agent 完成后，读取其验收报告。

### 第 4 步：判断结果

- **通过**（分数 ≥ 阈值）：
  使用 `report_to_orchestrator` 上报 event_type: "dept_complete"，
  payload 包含验收分数和摘要。

- **未通过**：
  执行 `/dept-fix` 进入增量修复。
"""

SKILL_DEPT_FIX = """\
---
name: dept-fix
description: >
  增量修复：根据 QA 报告安排 Agent 修复问题，重新验收。
---

## 增量修复

QA 验收未通过，需要安排修复。

### 第 1 步：分析失败原因

读取 QA 验收报告，识别每个失败项：
- 是哪个 Agent 的问题？
- 具体失败原因是什么？
- 需要改什么？

### 第 2 步：分配修复任务

使用 `assign_task` 给相关 Agent 推送修复任务：
- 明确指出哪里失败了
- 给出修复方向
- 标记为修复任务（metadata: {"type": "fix"}）

### 第 3 步：监控修复

和 `/dept-monitor` 类似，等待 Agent 完成修复。

### 第 4 步：重新验收

修复完成后，回到 `/dept-review` 重新触发 QA 验收。

### 循环上限

部门内增量修复最多 3 轮。如果 3 轮后仍未通过，
使用 `report_to_orchestrator` 上报 event_type: "dept_complete"，
payload 包含当前最高分数和未解决的问题清单。
让总经理决定下一步。
"""


def get_dept_manager_skills() -> dict[str, str]:
    """Return all department manager skills as a name → content dict.

    Returns:
        Dict mapping skill name to SKILL.md content string.
    """
    return {
        "dept-consensus": SKILL_DEPT_CONSENSUS,
        "dept-assign": SKILL_DEPT_ASSIGN,
        "dept-monitor": SKILL_DEPT_MONITOR,
        "dept-review": SKILL_DEPT_REVIEW,
        "dept-fix": SKILL_DEPT_FIX,
    }
```

- [ ] **Step 3: Run tests**

Run: `cd backend && python -m pytest tests/test_dept_manager_skills.py -v`
Expected: All PASS.

- [ ] **Step 4: Commit**

```bash
git add orchestration/dept_manager_skills.py tests/test_dept_manager_skills.py
git commit -m "feat(skills): add 5 department manager Skills (consensus/assign/monitor/review/fix)"
```

---

### Task 4: Workspace Isolation

**Files:**
- Modify: `orchestration/workspace_manager.py`
- Create: `tests/test_workspace_dept.py`

Add methods to create department-level workspace directories with proper isolation.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_workspace_dept.py
"""Tests for department-level workspace isolation."""
import os
import tempfile
import pytest


def test_create_dept_workspace():
    """Create workspace directories for a department."""
    from orchestration.workspace_manager import create_dept_workspace

    with tempfile.TemporaryDirectory() as base:
        result = create_dept_workspace(
            base_dir=base,
            dept_name="code",
            agent_ids=["agent-1", "agent-2"],
            qa_agent_id="qa-code",
        )
        assert os.path.isdir(result["dept_dir"])
        assert os.path.isdir(result["shared_dir"])
        assert os.path.isdir(os.path.join(result["dept_dir"], "repos"))
        assert os.path.isdir(os.path.join(result["dept_dir"], "deliverables"))
        assert os.path.isdir(os.path.join(result["dept_dir"], "_agent-homes", "agent-1"))
        assert os.path.isdir(os.path.join(result["dept_dir"], "_agent-homes", "agent-2"))
        assert os.path.isdir(os.path.join(result["dept_dir"], "_agent-homes", "qa-code"))
        assert os.path.isdir(os.path.join(result["dept_dir"], "shared", "contracts"))
        assert os.path.isdir(os.path.join(result["dept_dir"], "shared", "acceptance"))


def test_create_dept_workspace_global_shared():
    """Global shared directory is created at workspace root."""
    from orchestration.workspace_manager import create_dept_workspace

    with tempfile.TemporaryDirectory() as base:
        result = create_dept_workspace(
            base_dir=base, dept_name="code", agent_ids=[], qa_agent_id="qa",
        )
        global_shared = os.path.join(base, "shared")
        assert os.path.isdir(global_shared)
        assert os.path.isdir(os.path.join(global_shared, "contracts"))
        assert os.path.isdir(os.path.join(global_shared, "deliverables"))
        assert result["shared_dir"] == global_shared


def test_create_multiple_dept_workspaces():
    """Multiple departments get isolated directories."""
    from orchestration.workspace_manager import create_dept_workspace

    with tempfile.TemporaryDirectory() as base:
        code = create_dept_workspace(base, "code", ["a1"], "qa-code")
        content = create_dept_workspace(base, "content", ["a2"], "qa-content")

        assert code["dept_dir"] != content["dept_dir"]
        assert code["shared_dir"] == content["shared_dir"]  # same global shared
        assert "dept-code" in code["dept_dir"]
        assert "dept-content" in content["dept_dir"]


def test_dept_config_json_written():
    """dept-config.json is written for the department manager."""
    from orchestration.workspace_manager import create_dept_workspace

    with tempfile.TemporaryDirectory() as base:
        result = create_dept_workspace(
            base, "code", ["a1", "a2"], "qa-code",
            dept_config={"name": "代码部", "requirements": [1, 2]},
        )
        config_path = os.path.join(result["dept_dir"], "dept-config.json")
        assert os.path.isfile(config_path)
        import json
        with open(config_path) as f:
            data = json.load(f)
        assert data["name"] == "代码部"
```

- [ ] **Step 2: Implement create_dept_workspace**

Add this function to `orchestration/workspace_manager.py` (at the module level, not inside the class — it's a standalone utility):

```python
def create_dept_workspace(
    base_dir: str,
    dept_name: str,
    agent_ids: list[str],
    qa_agent_id: str,
    *,
    dept_config: dict | None = None,
) -> dict[str, str]:
    """Create workspace directories for a department.

    Creates isolated dept directory plus global shared directory.

    Args:
        base_dir: Root workspace directory (``/workspace/``).
        dept_name: Department name (used in directory name).
        agent_ids: List of work agent IDs in this department.
        qa_agent_id: QA agent ID for this department.
        dept_config: Optional config dict to write as dept-config.json.

    Returns:
        Dict with keys:
        - ``dept_dir``: Department workspace path
        - ``shared_dir``: Global shared directory path
    """
    import json

    dept_dir = os.path.join(base_dir, f"dept-{dept_name}")
    shared_dir = os.path.join(base_dir, "shared")

    # Department structure
    for subdir in [
        "repos",
        "deliverables",
        os.path.join("shared", "contracts"),
        os.path.join("shared", "acceptance"),
    ]:
        os.makedirs(os.path.join(dept_dir, subdir), exist_ok=True)

    # Agent home directories
    for aid in agent_ids:
        os.makedirs(os.path.join(dept_dir, "_agent-homes", aid), exist_ok=True)
    if qa_agent_id:
        os.makedirs(os.path.join(dept_dir, "_agent-homes", qa_agent_id), exist_ok=True)

    # Global shared structure
    for subdir in ["contracts", "deliverables", "events"]:
        os.makedirs(os.path.join(shared_dir, subdir), exist_ok=True)

    # Write dept config
    if dept_config:
        config_path = os.path.join(dept_dir, "dept-config.json")
        with open(config_path, "w", encoding="utf-8") as f:
            json.dump(dept_config, f, ensure_ascii=False, indent=2)

    return {"dept_dir": dept_dir, "shared_dir": shared_dir}
```

- [ ] **Step 3: Run tests**

Run: `cd backend && python -m pytest tests/test_workspace_dept.py -v`
Expected: All PASS.

- [ ] **Step 4: Commit**

```bash
git add orchestration/workspace_manager.py tests/test_workspace_dept.py
git commit -m "feat(workspace): add department-level workspace isolation"
```

---

### Task 5: End-to-End Verification

- [ ] **Step 1: Run all Sub-plan 2 tests**

Run: `cd backend && python -m pytest tests/test_manager_mcp.py tests/test_dept_manager_skills.py tests/test_workspace_dept.py -v`
Expected: All PASS.

- [ ] **Step 2: Run all foundation + department tests together**

Run: `cd backend && python -m pytest tests/test_department_model.py tests/test_domain_splitter.py tests/test_domain_splitter_db.py tests/test_event_bus.py tests/test_manager_mcp.py tests/test_dept_manager_skills.py tests/test_workspace_dept.py -v`
Expected: All PASS, no regressions.

- [ ] **Step 3: Verify imports**

Run: `cd backend && python -c "
from orchestration.manager_mcp.a2a_client import ManagerA2AClient
from orchestration.manager_mcp.server import mcp
from orchestration.dept_manager_skills import get_dept_manager_skills, SKILL_DEPT_CONSENSUS
from orchestration.workspace_manager import create_dept_workspace
print('All department layer imports OK')
print(f'MCP tools: {len(mcp.list_tools())}')
print(f'Skills: {list(get_dept_manager_skills().keys())}')
"`

- [ ] **Step 4: Commit**

```bash
git add -A
git commit -m "feat(dept-layer): complete department management layer (MCP + Skills + Workspace)"
```
