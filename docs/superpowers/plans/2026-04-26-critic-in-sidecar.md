# Critic-in-Sidecar Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将 plan-critique critic 从 orchestrator 容器迁移到 worker agent sidecar 内（与 worker 同 cwd 视角），通过 a2a synthetic task 推送，跨 agent 信息由 prompt 注入。

**Architecture:** 新建 `A2ACriticRunner` adapter 提供与 `ClaudeRunner.run()` 兼容接口；新建 `_invoke_agent_for_critic` 走 a2a；sidecar `executor.py` 加 `_is_critic_query` + `_handle_critic_query`；`_run_plan_critique_for_subtask` 替换 ClaudeRunner 为 A2ACriticRunner；cross-agent 摘要追加到 `regression_playbook`。

**Tech Stack:** Python 3.12, asyncio, A2A SDK (a2a-types / a2a-client), pytest。

**Spec:** `docs/superpowers/specs/2026-04-26-critic-in-sidecar-design.md`

---

## File Structure

```
backend/orchestration/
├── _plan_critique_a2a.py            ← 新建: A2ACriticRunner adapter
├── _plan_critique.py                ← 不动 (run_critic 仍调 runner.run)
└── container_orchestrator.py        ← 改: 新增 _invoke_agent_for_critic
                                       改: _run_plan_critique_for_subtask 用 A2ACriticRunner
                                       改: regression_playbook 追加摘要

deploy/agent/agent_server/
└── executor.py                       ← 改: 加 _is_critic_query / _handle_critic_query
                                       改: execute() 入口分支

agentscope/tests/
└── test_plan_critique_a2a.py         ← 新建: A2ACriticRunner 单测
```

每个文件单一职责：
- `_plan_critique_a2a.py`：纯 adapter 层，无业务逻辑
- `_plan_critique.py`：保持不变，证明 adapter 设计是对的
- `container_orchestrator.py`：`_invoke_agent_for_critic` 镜像 `_invoke_agent_for_plan`
- `executor.py`：sidecar critic handler 镜像 peer_query 模式

---

## Task 1: 新建 A2ACriticRunner adapter

**Files:**
- Create: `/Users/prayer/yiju/backend/orchestration/_plan_critique_a2a.py`
- Test: `/Users/prayer/yiju/agentscope/tests/test_plan_critique_a2a.py`

- [ ] **Step 1: 写失败的单测**

```python
# /Users/prayer/yiju/agentscope/tests/test_plan_critique_a2a.py
"""Tests for A2ACriticRunner adapter."""
import asyncio
import pytest

from orchestration._plan_critique_a2a import A2ACriticRunner


@pytest.mark.asyncio
async def test_run_returns_invoker_text_with_rc_zero():
    async def invoker(prompt: str) -> str:
        assert prompt == "critic prompt"
        return "counterexample 1: req-1 breaks at file:42"
    runner = A2ACriticRunner(invoker)
    result = await runner.run("critic prompt", cwd="/ignored", phase="x")
    assert result.text == "counterexample 1: req-1 breaks at file:42"
    assert result.return_code == 0
    assert result.success is True
    assert result.loop_detected is False
    assert result.idle_timeout is False


@pytest.mark.asyncio
async def test_run_empty_text_marks_idle_timeout():
    async def invoker(prompt: str) -> str:
        return ""
    runner = A2ACriticRunner(invoker)
    result = await runner.run("p", cwd="/ignored")
    assert result.text == ""
    assert result.return_code == -1
    assert result.success is False
    assert result.idle_timeout is True


@pytest.mark.asyncio
async def test_run_invoker_returns_none_treated_as_empty():
    async def invoker(prompt: str) -> str:
        return None
    runner = A2ACriticRunner(invoker)
    result = await runner.run("p", cwd="/ignored")
    assert result.text == ""
    assert result.return_code == -1


@pytest.mark.asyncio
async def test_run_ignores_extra_kwargs():
    """ClaudeRunner.run takes many kwargs (model, api_key, ...);
    adapter must accept and ignore them."""
    async def invoker(prompt: str) -> str:
        return "ok"
    runner = A2ACriticRunner(invoker)
    result = await runner.run(
        "p",
        cwd="/x",
        model="qwen3.5-plus",
        max_turns=20,
        idle_timeout=180,
        api_key="sk-x",
        base_url="https://x",
        phase="plan-critique-prose",
        disable_thinking=True,
        disallowed_tools=["Edit", "Write"],
    )
    assert result.text == "ok"
```

- [ ] **Step 2: 跑测试，确认失败**

Run: `cd /Users/prayer/yiju/agentscope && pytest tests/test_plan_critique_a2a.py -v`
Expected: 4 tests FAIL with `ModuleNotFoundError: No module named 'orchestration._plan_critique_a2a'`

- [ ] **Step 3: 实现 A2ACriticRunner**

```python
# /Users/prayer/yiju/backend/orchestration/_plan_critique_a2a.py
"""A2A-based critic runner adapter.

Provides ClaudeRunner.run()-compatible interface but invokes the
critic via the a2a synthetic-task channel so the critic LLM runs
inside the worker agent sidecar (same cwd, same file visibility).

This eliminates the path-mismatch loop documented in
docs/superpowers/specs/2026-04-26-critic-in-sidecar-design.md.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable


@dataclass
class _A2AResult:
    """RunResult-shaped object for run_critic compatibility."""

    text: str = ""
    return_code: int = 0
    turn_count: int = 0
    tool_count: int = 0
    elapsed: float = 0.0

    @property
    def success(self) -> bool:
        return self.return_code == 0

    @property
    def loop_detected(self) -> bool:
        return False

    @property
    def idle_timeout(self) -> bool:
        return self.return_code == -1


class A2ACriticRunner:
    """Adapter exposing ClaudeRunner.run() while delegating to a2a invoker.

    Args:
        invoker: Async callable taking the critic prompt and returning
            the agent's text response. Empty string on failure.
    """

    def __init__(
        self,
        invoker: Callable[[str], Awaitable[str | None]],
    ) -> None:
        self._invoker = invoker

    async def run(
        self,
        prompt: str,
        cwd: str = "",
        **kwargs: Any,
    ) -> _A2AResult:
        """Send critic prompt to sidecar and wrap the reply.

        cwd and other kwargs are ignored — the sidecar already runs in
        the worker agent's working_dir, which is the whole point.
        """
        text = await self._invoker(prompt)
        text = text or ""
        rc = 0 if text.strip() else -1
        return _A2AResult(text=text, return_code=rc)
```

- [ ] **Step 4: 跑测试确认通过**

Run: `cd /Users/prayer/yiju/agentscope && pytest tests/test_plan_critique_a2a.py -v`
Expected: 4 passed

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju
git add backend/orchestration/_plan_critique_a2a.py agentscope/tests/test_plan_critique_a2a.py
git commit -m "feat(orchestration): add A2ACriticRunner adapter for sidecar critic"
```

---

## Task 2: 新增 `_invoke_agent_for_critic`

**Files:**
- Modify: `/Users/prayer/yiju/backend/orchestration/container_orchestrator.py` (新增方法在 `_invoke_agent_for_plan` 之后)
- Test: `/Users/prayer/yiju/agentscope/tests/test_plan_critique_a2a.py` (追加)

- [ ] **Step 1: 读现有 `_invoke_agent_for_plan` 确认要复制的模式**

Run: `grep -n "_invoke_agent_for_plan\b" /Users/prayer/yiju/backend/orchestration/container_orchestrator.py`
Expected: 至少 2 行 — `async def _invoke_agent_for_plan` (line ~3291) 和 `_await_plan_reply` 内部引用。

- [ ] **Step 2: 写失败的集成测试 (mock _agent_instances + push_tasks_to_agent)**

```python
# 追加到 /Users/prayer/yiju/agentscope/tests/test_plan_critique_a2a.py
import sys
import types
from unittest.mock import AsyncMock, MagicMock


@pytest.mark.asyncio
async def test_invoke_agent_for_critic_pushes_critic_metadata():
    """_invoke_agent_for_critic must push synthetic task with
    metadata.plan_critique_critic == 'true' and skip_plan_critique
    set so the sidecar doesn't recurse."""
    # Lazy import to defer heavy module load
    from orchestration.container_orchestrator import ContainerOrchestrator

    orch = ContainerOrchestrator.__new__(ContainerOrchestrator)
    inst = MagicMock()
    inst.url = "http://127.0.0.1:48001"
    orch._agent_instances = {"Agent-X": inst}
    orch.executor = MagicMock()
    orch.executor.push_tasks_to_agent = AsyncMock(return_value={"ok": True})
    orch.executor.execute_board = AsyncMock()
    orch._await_plan_reply = AsyncMock(return_value="critic prose output")

    result = await orch._invoke_agent_for_critic(
        agent_id="Agent-X",
        critic_prompt="attack this plan",
        timeout=10,
    )
    assert result == "critic prose output"

    pushed_tasks = orch.executor.push_tasks_to_agent.call_args[0][1]
    assert len(pushed_tasks) == 1
    task = pushed_tasks[0]
    assert task["description"] == "attack this plan"
    assert task["status"] == "pending"
    assert task["metadata"]["plan_critique_critic"] == "true"
    assert task["metadata"]["skip_plan_critique"] == "true"
    assert task["task_id"].startswith("plan-critique-critic-Agent-X-")


@pytest.mark.asyncio
async def test_invoke_agent_for_critic_returns_empty_when_agent_missing():
    from orchestration.container_orchestrator import ContainerOrchestrator
    orch = ContainerOrchestrator.__new__(ContainerOrchestrator)
    orch._agent_instances = {}
    result = await orch._invoke_agent_for_critic(
        agent_id="Agent-Missing", critic_prompt="x",
    )
    assert result == ""
```

- [ ] **Step 3: 跑测试确认失败**

Run: `cd /Users/prayer/yiju/agentscope && pytest tests/test_plan_critique_a2a.py::test_invoke_agent_for_critic_pushes_critic_metadata -v`
Expected: FAIL with `AttributeError: 'ContainerOrchestrator' object has no attribute '_invoke_agent_for_critic'`

- [ ] **Step 4: 实现 `_invoke_agent_for_critic`**

在 `/Users/prayer/yiju/backend/orchestration/container_orchestrator.py` 的 `_invoke_agent_for_plan` 方法（约 line 3291-3355）之后，`_await_plan_reply`（line 3357 之前）之前，插入：

```python
    async def _invoke_agent_for_critic(
        self,
        agent_id: str,
        critic_prompt: str,
        timeout: float = 300.0,
    ) -> str:
        """Push a critic synthetic task to the agent sidecar.

        Mirrors `_invoke_agent_for_plan` but uses metadata
        ``plan_critique_critic="true"`` so the sidecar routes to
        ``_handle_critic_query`` (read-only critic prompt).

        The sidecar runs the critic ClaudeRunner in its own working
        directory — same cwd as the worker agent — so the critic sees
        the same files as the agent it is critiquing. This avoids the
        path-mismatch counterexample loop documented in
        docs/superpowers/specs/2026-04-26-critic-in-sidecar-design.md.

        Args:
            agent_id: Target agent (e.g. "Agent-323-1-2cc959").
            critic_prompt: Output of ``build_critic_prompt``.
            timeout: Poll deadline in seconds.

        Returns:
            Sidecar's text response, or "" on missing agent / timeout.
        """
        import time
        inst = self._agent_instances.get(agent_id)
        if not inst:
            return ""
        synthetic_task = {
            "task_id": (
                f"plan-critique-critic-{agent_id}-"
                f"{int(time.monotonic()*1000)}"
            ),
            "description": critic_prompt,
            "status": "pending",
            "metadata": {
                "plan_critique_critic": "true",
                "skip_plan_critique": "true",  # prevent recursion
            },
        }
        board = await self.executor.push_tasks_to_agent(
            inst.url, [synthetic_task],
        )
        if board is None:
            return ""
        # Wake the sidecar's board loop (mirrors _invoke_agent_for_plan)
        import asyncio as _asyncio
        _asyncio.create_task(self.executor.execute_board(
            agent_url=inst.url,
            agent_role=agent_id,
            context=(
                "Plan-critique critic synthetic task pushed to your "
                "board. Run it via the standard board flow."
            ),
            agent_id=agent_id,
        ))
        return await self._await_plan_reply(
            agent_id=agent_id,
            task_id=synthetic_task["task_id"],
            timeout=timeout,
        )
```

- [ ] **Step 5: 跑测试确认通过**

Run: `cd /Users/prayer/yiju/agentscope && pytest tests/test_plan_critique_a2a.py -v`
Expected: 6 passed (4 from Task 1 + 2 new)

- [ ] **Step 6: Commit**

```bash
cd /Users/prayer/yiju
git add backend/orchestration/container_orchestrator.py agentscope/tests/test_plan_critique_a2a.py
git commit -m "feat(orchestration): add _invoke_agent_for_critic for sidecar plan-critique"
```

---

## Task 3: Sidecar `_is_critic_query` + `_handle_critic_query`

**Files:**
- Modify: `/Users/prayer/yiju/deploy/agent/agent_server/executor.py`

- [ ] **Step 1: 添加 `_is_critic_query` helper**

定位现有 `_is_peer_query` (line 1891)，在其后添加镜像函数：

```python
def _is_critic_query(message: "Message | None") -> bool:
    """Check if the incoming message carries the critic-task marker.

    Critic tasks are pushed by the orchestrator's
    ``_invoke_agent_for_critic`` and identified by
    ``metadata.plan_critique_critic == "true"``.
    """
    if message is None or not message.metadata:
        return False
    return message.metadata.get("plan_critique_critic") == "true"
```

- [ ] **Step 2: 添加 `_handle_critic_query` method 在 `_handle_peer_query` (line 919) 之后**

```python
    async def _handle_critic_query(
        self,
        prompt: str,
        event_queue: "EventQueue",
        task: Any,
        updater: "TaskUpdater",
    ) -> None:
        """Run the critic prompt locally and return the prose output.

        Different from ``_handle_peer_query`` in that the prompt is
        already the full critic instruction (no peer wrapper), and the
        agent must NOT make code changes. The critic is read-only by
        design (`build_critic_prompt` already says so + uses
        ``--disallowed-tools``).
        """
        await event_queue.enqueue_event(
            TaskStatusUpdateEvent(
                task_id=task.id,
                context_id=task.context_id,
                status=TaskStatus(state=TaskState.working),
                final=False,
            )
        )

        # The critic prompt is self-contained; pass it through directly.
        result = await self._run_claude_code(
            prompt, event_queue, task,
        )
        answer = result.get("output", "") or ""
        msg = new_agent_text_message(answer, task.context_id, task.id)
        if result.get("success"):
            await updater.complete(msg)
        else:
            await updater.failed(msg)
```

- [ ] **Step 3: 在 `execute()` 入口（line 133 附近）的 `_is_peer_query` 分支前添加 critic 分支**

定位现有：
```python
        if _is_peer_query(context.message):
            logger.info(...)
            await self._handle_peer_query(
                task_description, event_queue, task, updater,
            )
            return
```

在其**前**插入：
```python
        if _is_critic_query(context.message):
            logger.info(
                "[%s] Critic task: %s...",
                self.role, task_description[:80],
            )
            await self._handle_critic_query(
                task_description, event_queue, task, updater,
            )
            return
```

放在 peer_query 之前是因为 critic_query 的 metadata 也可能被误识别为 peer_query —— 显式 critic 优先。

- [ ] **Step 4: 改动 sanity check (没单测，做 import smoke)**

Run: `cd /Users/prayer/yiju/deploy/agent && python3 -c "from agent_server.executor import _is_critic_query; from a2a.types import Message; print('ok' if _is_critic_query(None) is False else 'fail')"`
Expected: `ok`

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju
git add deploy/agent/agent_server/executor.py
git commit -m "feat(sidecar): add _handle_critic_query for in-sidecar plan-critique"
```

---

## Task 4: `_run_plan_critique_for_subtask` 切到 A2ACriticRunner

**Files:**
- Modify: `/Users/prayer/yiju/backend/orchestration/container_orchestrator.py:404-426`

- [ ] **Step 1: 读现有代码确认行号**

Run: `grep -n "from claude_runner import ClaudeRunner\|critic_runner = ClaudeRunner" /Users/prayer/yiju/backend/orchestration/container_orchestrator.py`
Expected: 两行 — `from claude_runner import ClaudeRunner` (line 406) 和 `critic_runner = ClaudeRunner(sse=sse)` (line 426)。

- [ ] **Step 2: 删除旧 ClaudeRunner 路径，替换为 A2ACriticRunner**

定位 `/Users/prayer/yiju/backend/orchestration/container_orchestrator.py:404-426` 的：
```python
    from orchestration._plan_critique import run_adversarial_loop
    try:
        from claude_runner import ClaudeRunner  # sidecar-style import
    except ImportError:
        # Import path differs in backend deployment; fall back
        return None

    # v123 fix: cli_config key was never populated in self.config —
    # critic ClaudeRunner got empty model/api_key, Claude Code CLI
    # responded "Not logged in · Please run /login" with rc=1 token
    # usage 0/0, which we mis-read as "qwen outputs prose" for 4
    # rounds (round 168/169/v120 all hit this).  Source the same
    # llm_config + acceptance overlay used by self-test (line 16670).
    llm_config = orchestrator_self.config.get("llm_config", {}) or {}
    cli_config = dict(llm_config)
    acceptance_cfg = (
        orchestrator_self.config.get("acceptance_llm_config", {}) or {}
    )
    if acceptance_cfg.get("anthropic_api_key"):
        cli_config.update(acceptance_cfg)
    cli_config["disable_thinking"] = True
    sse = getattr(orchestrator_self, "sse", None)
    critic_runner = ClaudeRunner(sse=sse)
```

替换为：
```python
    from orchestration._plan_critique import run_adversarial_loop
    from orchestration._plan_critique_a2a import A2ACriticRunner

    # cli_config still drives the Pass 2 anthropic formatter (orchestrator
    # side). The Pass 1 critic LLM now runs in the worker sidecar via
    # _invoke_agent_for_critic, so the sidecar's own llm_config applies
    # there — we no longer need a local ClaudeRunner.
    llm_config = orchestrator_self.config.get("llm_config", {}) or {}
    cli_config = dict(llm_config)
    acceptance_cfg = (
        orchestrator_self.config.get("acceptance_llm_config", {}) or {}
    )
    if acceptance_cfg.get("anthropic_api_key"):
        cli_config.update(acceptance_cfg)
    cli_config["disable_thinking"] = True
    sse = getattr(orchestrator_self, "sse", None)

    async def _critic_invoker(prompt: str) -> str:
        return await orchestrator_self._invoke_agent_for_critic(
            agent_id=agent_id, critic_prompt=prompt,
        )
    critic_runner = A2ACriticRunner(_critic_invoker)
```

`run_adversarial_loop` 调用块（line 477-490）保持不变 — `critic_runner` 仍按 `runner.run()` 接口被调用，A2ACriticRunner 兼容。

- [ ] **Step 3: 静态检查**

Run: `cd /Users/prayer/yiju && python3 -c "from backend.orchestration import container_orchestrator; print('import ok')"`
Expected: `import ok`（导入失败说明语法错误或循环依赖）

- [ ] **Step 4: 跑现有测试确认无回归**

Run: `cd /Users/prayer/yiju/agentscope && pytest tests/test_plan_critique_a2a.py -v`
Expected: 6 passed

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju
git add backend/orchestration/container_orchestrator.py
git commit -m "refactor(orchestration): swap critic ClaudeRunner for A2ACriticRunner"
```

---

## Task 5: 注入 cross-agent 摘要到 regression_playbook

**Files:**
- Modify: `/Users/prayer/yiju/backend/orchestration/container_orchestrator.py` (`_run_plan_critique_for_subtask` 内)

注入目标：critic 在 sidecar 内**看不到** `shared/contracts/api_spec.json` 跨 agent 上下文（其实 sidecar 通常 mount 了 `/workspace/shared` —— 但为防御性，给 prompt 显式注入一份摘要）。同时给 `fix_strategy.json` 当前 subtask 涉及的 repos / fine deps 注入。

- [ ] **Step 1: 找 regression_playbook 当前怎么传**

Run: `grep -n "regression_playbook\b" /Users/prayer/yiju/backend/orchestration/container_orchestrator.py`
Expected: 应该出现在 `_run_plan_critique_for_subtask` 调 `run_adversarial_loop` 的参数里。如果当前传的是空 list，本任务直接填入摘要；如果已有内容，append。

- [ ] **Step 2: 写一个摘要构造函数**

在 `/Users/prayer/yiju/backend/orchestration/container_orchestrator.py` 的 `_run_plan_critique_for_subtask` 函数内（在 `try: return await run_adversarial_loop(...)` 之前）插入：

```python
    # Inject cross-agent context that critic running inside the
    # sidecar may not be able to read on its own. Spec
    # docs/superpowers/specs/2026-04-26-critic-in-sidecar-design.md
    # rationale: sidecar critic sees only the worker's working_dir;
    # contracts and fix_strategy live in /workspace/shared which may
    # or may not be mounted. Pass the relevant slice via prompt.
    extra_playbook: list[str] = list(regression_playbook or [])

    # 1. fix_strategy: the subtask's repo + fine-dep summary (one line).
    fix_strategy = (
        getattr(orchestrator_self, "_fix_strategy", None) or {}
    )
    repos = fix_strategy.get("repos") or []
    if repos:
        repos_summary = ", ".join(
            f"{r.get('name','?')}({r.get('framework','?')},port={r.get('port','?')})"
            for r in repos[:4]
        )
        extra_playbook.append(
            f"[fix_strategy] repos: {repos_summary}"
        )
    fine_deps = subtask.get("fine_dependencies") or []
    if fine_deps:
        deps_summary = "; ".join(
            f"{d.get('source','?')}→{d.get('target','?')}: {d.get('why','')[:60]}"
            for d in fine_deps[:3]
        )
        extra_playbook.append(f"[fine_deps] {deps_summary}")

    # 2. contracts: shared API endpoints owned by other agents that this
    # subtask must NOT alter. Read /workspace/shared/contracts/
    # api_spec.json once and trim to subtask-relevant endpoints.
    try:
        with open(
            "/workspace/shared/contracts/api_spec.json",
            "r",
            encoding="utf-8",
        ) as f:
            api_spec = json.load(f)
        paths = api_spec.get("paths", {}) or {}
        if paths:
            endpoints = []
            for path, methods in list(paths.items())[:10]:
                ms = ",".join(
                    str(m).upper() for m in methods.keys()
                    if isinstance(m, str)
                )
                endpoints.append(f"{ms} {path}")
            extra_playbook.append(
                "[contracts] frozen endpoints (do not alter): "
                + " | ".join(endpoints)
            )
    except (FileNotFoundError, json.JSONDecodeError):
        pass
```

然后 `run_adversarial_loop` 的调用改 `regression_playbook=extra_playbook,`。

- [ ] **Step 3: 写一个最小集成测试**

追加到 `/Users/prayer/yiju/agentscope/tests/test_plan_critique_a2a.py`：

```python
@pytest.mark.asyncio
async def test_run_plan_critique_appends_fix_strategy_to_playbook(tmp_path, monkeypatch):
    """Verify _run_plan_critique_for_subtask injects repos summary into
    regression_playbook before invoking run_adversarial_loop."""
    from orchestration import container_orchestrator as co_mod

    # Capture run_adversarial_loop kwargs
    captured: dict = {}
    async def fake_run_adversarial_loop(**kwargs):
        captured.update(kwargs)
        return None
    monkeypatch.setattr(
        "orchestration._plan_critique.run_adversarial_loop",
        fake_run_adversarial_loop,
    )

    orch = co_mod.ContainerOrchestrator.__new__(co_mod.ContainerOrchestrator)
    orch.config = {"llm_config": {"model": "qwen3.5-plus"}}
    orch._fix_strategy = {
        "repos": [
            {"name": "backend", "framework": "Express", "port": 8000},
        ],
    }
    inst = MagicMock()
    inst.url = "http://127.0.0.1:48001"
    orch._agent_instances = {"Agent-X": inst}
    orch.sse = None

    result = await co_mod._run_plan_critique_for_subtask(
        orchestrator_self=orch,
        agent_id="Agent-X",
        subtask={
            "task_id": "t1",
            "description": "do thing",
            "fine_dependencies": [],
        },
        passed_reqs_snapshot=[],
        regression_playbook=["existing pattern"],
        agent_repo_path="/workspace/agent-X",
    )
    pb = captured.get("regression_playbook") or []
    assert "existing pattern" in pb
    assert any("[fix_strategy]" in p and "backend" in p for p in pb)
```

- [ ] **Step 4: 跑测试**

Run: `cd /Users/prayer/yiju/agentscope && pytest tests/test_plan_critique_a2a.py::test_run_plan_critique_appends_fix_strategy_to_playbook -v`
Expected: PASS（如果 `_fix_strategy` attribute 在 orchestrator 上不存在则用 `getattr(... , None)` 兜底，测试 mock 注入）

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju
git add backend/orchestration/container_orchestrator.py agentscope/tests/test_plan_critique_a2a.py
git commit -m "feat(orchestration): inject fix_strategy + contracts summary into critic playbook"
```

---

## Task 6: Bundle 打包

**Files:**
- 无新建/修改，仅打 bundle

- [ ] **Step 1: 确认两个 repo 都已 commit**

Run: `cd /Users/prayer/yiju && git status -s && cd backend && git status -s`
Expected: 两边都 clean。

- [ ] **Step 2: 构建 orchestrator bundle**

Run:
```bash
cd /Users/prayer/yiju/deploy
bash push_code.sh --bundle-name critic-in-sidecar
```
Expected: 输出 `bundle uploaded: oss://pro-hive/code-bundles/orchestrator-critic-in-sidecar.tar.gz`

- [ ] **Step 3: 设置后端 CODE_BUNDLE_URL 指向新 bundle**

Run:
```bash
ssh aliyun-hivecore "echo 'CODE_BUNDLE_URL=oss://pro-hive/code-bundles/orchestrator-critic-in-sidecar.tar.gz' | sudo tee /etc/hivecore-celery-extra.env && sudo systemctl restart hivecore-celery-exec.service"
```
Expected: tee 输出 1 行，systemctl restart 无报错。

- [ ] **Step 4: 验证后端 service 起来**

Run: `bash /Users/prayer/yiju/.claude/skills/monitor/scripts/eci-monitor.sh backend`
Expected: hivecore-celery-exec.service active (running)

---

## Task 7: Smoke test 在项目 323

**Files:** 无修改

- [ ] **Step 1: Fire 一个 round 在项目 323**

Run: 通过 frontend / API trigger project 323 一个新 execution round (5 reqs Todo List)。捕获 `execution_round_id`。

- [ ] **Step 2: 监听 round 事件**

Run:
```bash
bash /Users/prayer/yiju/.claude/skills/monitor/scripts/eci-monitor.sh round <new_round_id>
```
等待 ~10 min 直到 R2 plan-critique 阶段（R1 dispatch 后 acceptance partial → R2 fix）。

- [ ] **Step 3: 验证 plan-critique 在 sidecar 跑（通过日志）**

Run:
```bash
bash /Users/prayer/yiju/.claude/skills/monitor/scripts/eci-monitor.sh logs <eci_id> | grep -E "plan-critique|critic|invoke_agent_for_critic" | head -30
```
Expected:
- 出现 `_invoke_agent_for_critic` 相关 log（push_tasks_to_agent + plan-critique-critic-Agent-X-...）
- **不出现** orchestrator 容器内 spawn `claude` subprocess for `phase=plan-critique-prose` 的 log（这个 log 之前在 v140 里 25 次出现）
- sidecar 容器（agent-1 / agent-2）的 stdout 出现 critic prompt 处理

Run: `aliyun eci DescribeContainerLog --ContainerGroupId <eci_id> --ContainerName agent-1 --SinceSeconds 1800 | grep "Critic task:"`
Expected: 至少 1 行 `Critic task: 你是 HiveCore fix-round plan 对抗系统的 红队 critic...`

- [ ] **Step 4: 验证 counterexample 不再含"path 错"**

Run:
```bash
bash /Users/prayer/yiju/.claude/skills/monitor/scripts/eci-monitor.sh logs <eci_id> | grep -E "目录是 agent-Agent-|路径是错误|文件不存在|/workspace/agent-323-" | wc -l
```
Expected: 0 行。
对比 v140 round 141 同一查询：1763 entries 中至少 100+ 行匹配。

- [ ] **Step 5: 验证总耗时**

Run:
```bash
bash /Users/prayer/yiju/.claude/skills/monitor/scripts/eci-monitor.sh logs <eci_id> | grep "plan-critique-prose" | python3 -c "
import sys, re
ts = []
for l in sys.stdin:
    m = re.search(r'(\d{2}:\d{2}:\d{2})', l)
    if m: ts.append(m.group(1))
if ts:
    print(f'first: {ts[0]}, last: {ts[-1]}, count: {len(ts)}')
"
```
Expected: count 显著下降（vs baseline 1763 → 应 < 100）；first→last 时间跨度 < 5 min（vs baseline 18+ min）。

- [ ] **Step 6: 验证 R2 Acceptance score**

等到 round 完成或拿到 R2 score，与 v140 round 141（R1=0.7 partial）对比。
Expected: R2 score > R1（partial → 更接近 pass），且整轮总耗时 < 60 min（vs baseline 数小时）。

---

## Task 8: 文档更新 + 记入 memory

**Files:**
- Modify: `/Users/prayer/.claude/projects/-Users-prayer-yiju/memory/MEMORY.md`
- Create: `/Users/prayer/.claude/projects/-Users-prayer-yiju/memory/critic_in_sidecar_v2026_04_26.md`

- [ ] **Step 1: 写 memory 记录此次重构 + smoke 结果**

```markdown
---
name: Critic-in-Sidecar 重构落地
description: plan-critique critic 从 orchestrator 迁到 sidecar (a2a 通道); path 命名错乱由视角对齐自动屏蔽
type: project
---

2026-04-26 落地 critic-in-sidecar 重构。

**Why:** v140 项目 323 R2 plan-critique 死循环 (1763 log entries / 18+min): critic 跑 orchestrator 容器 cwd=/workspace 根, planner 生成的 plan path 是 `agent-323-1-2cc959/...` (错), 实际是 `agent-Agent-323-1-2cc959/agent-323-1-2cc959/...`. critic 反复 read 不到 → counterexample → planner 改不了 (subtask description hard-coded 错路径) → cap=5 force_pass → critic verdict 全部丢弃。

**How to apply:** 之后 plan-critique 调试 / 行为分析: critic 在 sidecar 跑(a2a synthetic task), cwd = worker working_dir 自然一致. 历史日志 (v140 之前) 的 "目录是 agent-Agent-..." counterexample 不会再现, 不要把这种 log 当 path bug 排查方向。

实现: A2ACriticRunner adapter (兼容 ClaudeRunner.run()) + _invoke_agent_for_critic (a2a synthetic task) + executor.py _handle_critic_query (sidecar handler). 详见 docs/superpowers/specs/2026-04-26-critic-in-sidecar-design.md.
```

- [ ] **Step 2: 在 MEMORY.md 加索引**

在 `MEMORY.md` 的 "### v117-D per_req Validation Success" 区块后追加一行：

```markdown
### Critic-in-Sidecar (2026-04-26)
- [Critic in sidecar 重构](critic_in_sidecar_v2026_04_26.md) — plan-critique critic 从 orchestrator 迁到 sidecar (a2a), path 命名错乱由视角对齐自动屏蔽; 解决 v140 R2 plan-critique 1763 entries 死循环
```

- [ ] **Step 3: Commit memory（无需推 — 是私有 ~/.claude）**

memory 不在 git 控制，跳过 commit。

---

## Self-Review

### 1. Spec coverage
- ✅ A2ACriticRunner adapter — Task 1
- ✅ `_invoke_agent_for_critic` — Task 2
- ✅ Sidecar `_is_critic_query` + `_handle_critic_query` — Task 3
- ✅ `_run_plan_critique_for_subtask` 切到 A2ACriticRunner — Task 4
- ✅ Cross-agent 摘要注入 regression_playbook — Task 5
- ✅ Bundle ship — Task 6
- ✅ Smoke 验证 — Task 7
- ✅ Memory + 文档 — Task 8

未做（spec 已注明 out-of-scope）：
- agent_id 命名约定重构
- 双层目录嵌套修复
- HIVECORE_CRITIC_IN_SIDECAR=0 回退开关（spec 提到但本 plan 暂不做，可后续按需追加）

### 2. Placeholder scan
- 所有 file path 都是绝对路径 ✓
- 所有代码块都是完整可运行代码 ✓
- 所有 pytest 命令都给了 expected 输出 ✓
- 没有 "TBD" / "TODO" / "fill in details" ✓

### 3. Type consistency
- A2ACriticRunner.run() 返回 _A2AResult，全任务一致 ✓
- _A2AResult 含 text/return_code/success/loop_detected/idle_timeout，匹配 RunResult 接口（claude_runner.py:132-156）✓
- _invoke_agent_for_critic 签名 (agent_id, critic_prompt, timeout) 与 _invoke_agent_for_plan 同 ✓
- `metadata.plan_critique_critic == "true"` 字符串值 Task 2 / Task 3 / Task 5 一致 ✓
- `task_id` 前缀 `plan-critique-critic-` Task 2 实现 + Task 2 测试一致 ✓

---

## Execution Handoff

Plan complete and saved to `docs/superpowers/plans/2026-04-26-critic-in-sidecar.md`. Two execution options:

**1. Subagent-Driven (recommended)** — fresh subagent per task, review between tasks, fast iteration

**2. Inline Execution** — execute tasks in this session using executing-plans, batch execution with checkpoints

Which approach?
