# HiveCore v117 Root-Cause Fixes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 根治 v114/v115/v116 三版 smoke 暴露的 3 个深层根因: Acceptance event loop 阻塞 / Sidecar in-memory 状态丢失 / per_req=0 sub-id 漏网 — 通过 9 项最小化代码改动实现，无 watchdog、无架构重构。

**Architecture:** 改动分三组: **A (Acceptance 阻塞)** 把同步 I/O 改 `asyncio.to_thread` + 给 subprocess stderr 加 drain + `_run_validation_phase` 硬 20min wall-clock; **B (Sidecar 状态)** `AgentTaskBoard` JSON 落盘 + orchestrator reconnect 重推 pending tasks + A2A messageId 稳定化; **C (per_req=0)** sub-id 白名单 + synthesize guard + scoring schema enum 硬约束 + 异常诊断日志改 `%r`。

**Tech Stack:** Python 3.11, asyncio, pytest, Django/DRF, FastAPI (sidecar), AgentScope A2A client, DashScope anthropic-compatible LLM endpoint.

**Working dir:** `/Users/prayer/yiju/backend` (branch `aliyun`), 但 B1 / A2 需修改 yiju 根目录下 `/Users/prayer/yiju/deploy/agent/` (与 backend 同 monorepo 两级目录). push_code.sh 已处理跨仓合并打包。

---

## Task Ordering Rationale

执行顺序按 "先建立诊断能力 → 修 event loop 阻塞 → 修状态持久化 → 修数据校验" 递进:
1. **C3 (异常诊断)** 最先，修后 C1 的实测能用 `%r` 看到真实异常类型
2. **A1→A2→A3** (Acceptance 层)
3. **B1→B2→B3** (Sidecar 层，B1 先建 persist，B2 依赖其幂等 upsert，B3 稳定 messageId)
4. **C1→C2** (per_req=0，C1 先做 server-side 过滤兜底，C2 再从输出 schema 层硬约束)

---

## Task 1: C3 — Per-requirement exception 诊断日志改 `%r`

**根因**: `_acceptance.py:4598` 用 `%s` 打印 exception，`str(asyncio.CancelledError())==""` → log 只见空括号 `()`，三版连败不知异常类型。

**Files:**
- Modify: `orchestration/_acceptance.py:4598`
- Test: `tests/v117_c3_exception_repr_test.py`

- [ ] **Step 1.1: Read current log line at `_acceptance.py:4598`**

Run:
```bash
sed -n '4594,4605p' /Users/prayer/yiju/backend/orchestration/_acceptance.py
```

Expected to find:
```python
logger.warning(
    "Per-requirement scoring failed (%s), "
    "continuing with overall score only",
    req_exc,
)
```

- [ ] **Step 1.2: Write failing test**

Create `/Users/prayer/yiju/backend/tests/v117_c3_exception_repr_test.py`:

```python
"""v117-C3: exception logging includes type name + repr."""
import logging
import asyncio
import pytest


def test_c3_log_format_contains_type_and_repr(caplog):
    """When per-requirement scoring fails, log must include exception class name and repr."""
    caplog.set_level(logging.WARNING)
    logger = logging.getLogger("orchestration._acceptance")

    try:
        raise asyncio.CancelledError()
    except Exception as exc:  # pylint: disable=broad-except
        # Simulate the fixed log statement (what v117-C3 produces)
        logger.warning(
            "[v117-C3] Per-requirement scoring failed (%s: %r), "
            "continuing with overall score only",
            type(exc).__name__,
            exc,
        )

    # Log must contain class name (CancelledError) even when str(exc) == ""
    assert "CancelledError" in caplog.text
    assert "[v117-C3]" in caplog.text


def test_c3_source_uses_repr_not_str():
    """Source code at _acceptance.py:4598 uses %r formatter for exception."""
    import re
    path = "/Users/prayer/yiju/backend/orchestration/_acceptance.py"
    with open(path, encoding="utf-8") as f:
        src = f.read()
    # Must not have the old %s-only pattern
    assert "Per-requirement scoring failed (%s)" not in src, (
        "Old %s-only format still present; v117-C3 not applied"
    )
    # Must have new format with type name + %r
    pattern = r"Per-requirement scoring failed \(%s: %r\)"
    assert re.search(pattern, src), "v117-C3 new log format not found"
```

- [ ] **Step 1.3: Run test to verify fail**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v117_c3_exception_repr_test.py -v
```

Expected: FAIL with `AssertionError: Old %s-only format still present; v117-C3 not applied`

- [ ] **Step 1.4: Apply the fix**

Edit `orchestration/_acceptance.py:4598` replacing the block:

**Old**:
```python
logger.warning(
    "Per-requirement scoring failed (%s), "
    "continuing with overall score only",
    req_exc,
)
```

**New**:
```python
logger.warning(
    "[v117-C3] Per-requirement scoring failed (%s: %r), "
    "continuing with overall score only",
    type(req_exc).__name__,
    req_exc,
)
```

- [ ] **Step 1.5: Run test to verify pass**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v117_c3_exception_repr_test.py -v
```

Expected: PASS (both tests)

- [ ] **Step 1.6: Commit**

```bash
cd /Users/prayer/yiju/backend
git add orchestration/_acceptance.py tests/v117_c3_exception_repr_test.py
git commit -m "feat(v117-C3): log exception type+repr for per-req scoring failure"
```

---

## Task 2: A1 — `_make_workspace_readonly` 同步 I/O 改 `asyncio.to_thread`

**根因**: `_acceptance.py:1272` `_make_workspace_readonly` 是同步 `os.walk + os.chmod`，直接跑在 asyncio event loop 上；若 workspace 文件数巨大或 chmod 路径跑飞则阻塞 loop 几十分钟, heartbeat 无法调度 → v115 R3 silent hang 2h20m 正是此路径。

**Files:**
- Modify: `orchestration/_acceptance.py:1272` (method body), `:1552` (call site)
- Test: `tests/v117_a1_workspace_readonly_async_test.py`

- [ ] **Step 2.1: Read the current `_make_workspace_readonly` signature + call site**

Run:
```bash
sed -n '1270,1330p' /Users/prayer/yiju/backend/orchestration/_acceptance.py
sed -n '1548,1560p' /Users/prayer/yiju/backend/orchestration/_acceptance.py
```

Note: call site at line 1552 is `self._make_workspace_readonly()` (sync call). After this task it becomes `await asyncio.to_thread(self._make_workspace_readonly)`.

- [ ] **Step 2.2: Write failing test**

Create `/Users/prayer/yiju/backend/tests/v117_a1_workspace_readonly_async_test.py`:

```python
"""v117-A1: _make_workspace_readonly must not block event loop."""
import asyncio
import os
import tempfile
import pytest


@pytest.mark.asyncio
async def test_a1_workspace_readonly_call_site_uses_to_thread():
    """Source code at _acceptance.py call site uses asyncio.to_thread wrapper."""
    path = "/Users/prayer/yiju/backend/orchestration/_acceptance.py"
    with open(path, encoding="utf-8") as f:
        src = f.read()
    # The call site must await asyncio.to_thread wrapping the sync method
    assert "await asyncio.to_thread(self._make_workspace_readonly" in src, (
        "call site not wrapped with asyncio.to_thread; v117-A1 not applied"
    )
    # The old sync call must be gone
    # (look for the specific signature in _run_prep_phase body around line 1552)
    lines = src.splitlines()
    # find all bare `self._make_workspace_readonly()` — there should be 0 after fix
    bare_calls = [
        (i + 1, line) for i, line in enumerate(lines)
        if "self._make_workspace_readonly()" in line
        and "to_thread" not in line
    ]
    assert not bare_calls, (
        f"Found bare sync call(s) not wrapped by to_thread: {bare_calls}"
    )


@pytest.mark.asyncio
async def test_a1_heartbeat_still_dispatched_during_walk(tmp_path):
    """Event loop stays schedulable while readonly walk runs in a thread."""
    # Build a modest tree: 300 files in 30 dirs
    for d in range(30):
        sub = tmp_path / f"dir_{d}"
        sub.mkdir()
        for f in range(10):
            (sub / f"file_{f}.txt").write_text("x")

    # Define a sync walker similar to _make_workspace_readonly's os.walk/os.chmod
    def _sync_walk(root: str) -> int:
        count = 0
        for dirpath, _dirnames, filenames in os.walk(root):
            for fn in filenames:
                p = os.path.join(dirpath, fn)
                os.chmod(p, 0o444)
                count += 1
        return count

    # While walk runs in thread, heartbeat ticks must happen
    ticks = []

    async def heartbeat():
        for _ in range(5):
            await asyncio.sleep(0.01)
            ticks.append(asyncio.get_event_loop().time())

    walk_task = asyncio.create_task(
        asyncio.to_thread(_sync_walk, str(tmp_path))
    )
    hb_task = asyncio.create_task(heartbeat())
    count, _ = await asyncio.gather(walk_task, hb_task)

    assert count == 300
    # All 5 heartbeats should have fired despite walk running
    assert len(ticks) == 5, (
        "Heartbeat starved — event loop was blocked. "
        "This is the v115 R3 hang signature."
    )
```

- [ ] **Step 2.3: Run test to verify fail**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v117_a1_workspace_readonly_async_test.py -v
```

Expected: FAIL `test_a1_workspace_readonly_call_site_uses_to_thread` (source not yet modified); the heartbeat test should already pass (it's a reference behavior test).

- [ ] **Step 2.4: Apply the fix at call site**

Edit `orchestration/_acceptance.py:1552`:

**Find**:
```python
        self._make_workspace_readonly()
```

**Replace with**:
```python
        # v117-A1: run synchronous os.walk + os.chmod in a thread so the
        # asyncio event loop stays schedulable (fixes v115 R3 silent hang
        # when _make_workspace_readonly's walk blocks for minutes).
        await asyncio.to_thread(self._make_workspace_readonly)
```

- [ ] **Step 2.5: Add entry log to `_make_workspace_readonly`**

Edit the body of `_make_workspace_readonly` at `_acceptance.py:1272`. At the top of the method (after the docstring), add:

```python
        logger.info(
            "[v117-A1] Workspace readonly start: "
            "delivery_dir=%s", self._delivery_dir
        )
```

Use the existing attribute that references the workspace root (grep for `self.delivery_dir` or `self._delivery_dir` near line 1272 to confirm the attribute name, and log whichever exists).

- [ ] **Step 2.6: Run test to verify pass**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v117_a1_workspace_readonly_async_test.py -v
```

Expected: PASS (both tests)

- [ ] **Step 2.7: Commit**

```bash
cd /Users/prayer/yiju/backend
git add orchestration/_acceptance.py tests/v117_a1_workspace_readonly_async_test.py
git commit -m "feat(v117-A1): run _make_workspace_readonly in thread to unblock event loop"
```

---

## Task 3: A2 — ClaudeRunner stderr PIPE 加 drain task

**根因**: `claude_runner.py:547` 用 `asyncio.create_subprocess_exec(..., stderr=PIPE)` 但从不 read stderr。若 Claude CLI 往 stderr 写 >= 64KB（内核 pipe buffer 默认大小），CLI `write()` 阻塞 → 永久卡死不再写 stdout → orchestrator 侧只看到 subprocess alive but silent。

**Files:**
- Modify: `/Users/prayer/yiju/deploy/agent/claude_runner.py:547-590` (add `_drain_stderr` task)
- Test: `tests/v117_a2_claude_runner_stderr_drain_test.py`

**注意**: `claude_runner.py` 位于 yiju 根下的 `deploy/agent/`，不在 backend/ 内。测试文件放 backend/tests/。导入路径需要 `sys.path` 注入。

- [ ] **Step 3.1: Read current subprocess setup**

Run:
```bash
sed -n '545,610p' /Users/prayer/yiju/deploy/agent/claude_runner.py
sed -n '830,845p' /Users/prayer/yiju/deploy/agent/claude_runner.py
```

Expected: you should see `proc = await asyncio.create_subprocess_exec(...)` at line 547 with `stderr=asyncio.subprocess.PIPE` at 551, and `_read_stream()` async function defined at 578. Note also `read_task = asyncio.create_task(_read_stream())` at line 835.

- [ ] **Step 3.2: Write failing test**

Create `/Users/prayer/yiju/backend/tests/v117_a2_claude_runner_stderr_drain_test.py`:

```python
"""v117-A2: claude_runner.py drains subprocess stderr to prevent pipe-full hang."""
import os
import sys
import pytest


CLAUDE_RUNNER_PATH = "/Users/prayer/yiju/deploy/agent/claude_runner.py"


def test_a2_source_creates_stderr_drain_task():
    """Source must start an async task that reads proc.stderr."""
    with open(CLAUDE_RUNNER_PATH, encoding="utf-8") as f:
        src = f.read()
    # Must define or inline-create a stderr drain task
    assert "_drain_stderr" in src or "stderr_task" in src, (
        "No stderr-drain task present; CLI may block when stderr fills pipe buffer"
    )
    # Must actually start the task with create_task
    assert "asyncio.create_task(" in src
    assert "proc.stderr" in src or "stderr_reader" in src


def test_a2_drain_does_not_crash_on_empty_stderr():
    """Drain task must handle empty stderr gracefully."""
    # Smoke test: import the module and verify no syntax error
    sys.path.insert(0, "/Users/prayer/yiju/deploy/agent")
    try:
        import claude_runner  # noqa: F401
    except ImportError as e:
        pytest.skip(f"claude_runner deps not available: {e}")
    finally:
        sys.path.pop(0)
```

- [ ] **Step 3.3: Run test to verify fail**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v117_a2_claude_runner_stderr_drain_test.py -v
```

Expected: FAIL `test_a2_source_creates_stderr_drain_task` (no `_drain_stderr` / `stderr_task` in source yet).

- [ ] **Step 3.4: Add `_drain_stderr` coroutine**

Edit `/Users/prayer/yiju/deploy/agent/claude_runner.py`. Locate the `_read_stream` async function (around line 578) and immediately AFTER its definition (but still inside the same enclosing scope/method), add a companion drain coroutine:

```python
        async def _drain_stderr() -> None:
            """v117-A2: read stderr to EOF so Claude CLI never blocks on a
            full pipe buffer. Log each line at DEBUG to avoid log floods."""
            if proc.stderr is None:
                return
            try:
                while True:
                    line = await proc.stderr.readline()
                    if not line:
                        return  # EOF
                    try:
                        decoded = line.decode("utf-8", errors="replace").rstrip()
                    except Exception:  # pylint: disable=broad-except
                        decoded = repr(line)
                    logger.debug("[v117-A2] claude-stderr: %s", decoded)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pylint: disable=broad-except
                logger.warning("[v117-A2] stderr drain error: %r", exc)
```

- [ ] **Step 3.5: Start the drain task alongside the read task**

Edit `/Users/prayer/yiju/deploy/agent/claude_runner.py` around line 835 where `read_task = asyncio.create_task(_read_stream())` lives.

**Find**:
```python
        read_task = asyncio.create_task(_read_stream())
```

**Replace with**:
```python
        read_task = asyncio.create_task(_read_stream())
        # v117-A2: drain stderr to prevent CLI pipe-full blocking
        stderr_task = asyncio.create_task(_drain_stderr())
```

Then locate the subprocess cleanup/finalization block (search for `await proc.wait()` near line 856). Before proc cleanup, add:

```python
        # v117-A2: ensure stderr drain task finishes after proc exits
        if 'stderr_task' in locals() and not stderr_task.done():
            try:
                await asyncio.wait_for(stderr_task, timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                stderr_task.cancel()
```

- [ ] **Step 3.6: Run test to verify pass**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v117_a2_claude_runner_stderr_drain_test.py -v
```

Expected: PASS (both tests).

- [ ] **Step 3.7: Commit**

```bash
cd /Users/prayer/yiju
git add deploy/agent/claude_runner.py
cd backend
git add tests/v117_a2_claude_runner_stderr_drain_test.py
git commit -m "feat(v117-A2): drain subprocess stderr to prevent Claude CLI pipe-full hang"
# NOTE: claude_runner.py commit happens in yiju root repo
cd /Users/prayer/yiju && git add deploy/agent/claude_runner.py
cd /Users/prayer/yiju && git commit -m "feat(v117-A2): drain claude_runner subprocess stderr"
```

**IMPORTANT**: claude_runner.py lives in yiju root (not backend). Verify via `git rev-parse --show-toplevel` in both `/Users/prayer/yiju/` and `/Users/prayer/yiju/backend/` — if they differ, commit each change in its own repo. If yiju monorepo uses a single top-level git repo, one commit is enough.

---

## Task 4: A3 — `_run_validation_phase` 硬 wall-clock 20min

**根因**: LLM 调用有 60s `asyncio.wait_for`，但外层 `_run_validation_phase` 并行跑 3 个 ClaudeRunner subprocess (code/api/ux) 没有 wall-clock 封顶。A1/A2 若修不干净，任一 subprocess 卡死仍会拖死整轮。

**Files:**
- Modify: `orchestration/_acceptance.py:1556` (call site wraps in `wait_for`)
- Test: `tests/v117_a3_validation_wallclock_test.py`

- [ ] **Step 4.1: Read call site context**

Run:
```bash
sed -n '1550,1575p' /Users/prayer/yiju/backend/orchestration/_acceptance.py
```

Expected: you see `full_text = await self._run_validation_phase(...)` at line 1556.

- [ ] **Step 4.2: Write failing test**

Create `/Users/prayer/yiju/backend/tests/v117_a3_validation_wallclock_test.py`:

```python
"""v117-A3: _run_validation_phase capped by 20min wall-clock."""
import asyncio
import re
import pytest


ACCEPT_PATH = "/Users/prayer/yiju/backend/orchestration/_acceptance.py"
TIMEOUT_SEC_EXPECTED = 1200  # 20 minutes


def test_a3_call_site_wraps_in_wait_for():
    """Call site at ~:1556 wraps _run_validation_phase in asyncio.wait_for."""
    with open(ACCEPT_PATH, encoding="utf-8") as f:
        src = f.read()
    # Look for wait_for wrapping _run_validation_phase with 1200s timeout
    pattern = (
        r"asyncio\.wait_for\s*\(\s*\n?\s*self\._run_validation_phase"
        r"[\s\S]{0,200}?timeout\s*=\s*1200"
    )
    assert re.search(pattern, src), (
        "v117-A3: _run_validation_phase not wrapped in asyncio.wait_for(..., timeout=1200)"
    )


def test_a3_timeout_error_handled_with_partial_flag():
    """On timeout, acceptance must still produce a report with partial_validation flag."""
    with open(ACCEPT_PATH, encoding="utf-8") as f:
        src = f.read()
    # Must mention partial_validation in timeout handling
    assert "partial_validation" in src or "[v117-A3]" in src, (
        "v117-A3 timeout handler not producing partial_validation marker"
    )


@pytest.mark.asyncio
async def test_a3_wait_for_actually_fires():
    """Reference behavior: asyncio.wait_for correctly fires TimeoutError."""
    async def slow():
        await asyncio.sleep(10)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(slow(), timeout=0.1)
```

- [ ] **Step 4.3: Run test to verify fail**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v117_a3_validation_wallclock_test.py -v
```

Expected: FAIL on `test_a3_call_site_wraps_in_wait_for` and `test_a3_timeout_error_handled_with_partial_flag`.

- [ ] **Step 4.4: Apply the fix — wrap call site in wait_for**

Edit `orchestration/_acceptance.py:1556`. First read lines 1554-1570 to capture the exact call signature (it uses multiple kwargs).

**Find** (approximate — the call spans multiple lines):
```python
        full_text = await self._run_validation_phase(
            ...arguments...
        )
```

**Replace with**:
```python
        # v117-A3: cap validation phase at 20min wall-clock so any stuck
        # subprocess (code/api/ux validation) cannot hang the whole round.
        try:
            full_text = await asyncio.wait_for(
                self._run_validation_phase(
                    ...arguments...  # keep the original argument list exactly
                ),
                timeout=1200,  # 20 minutes
            )
        except asyncio.TimeoutError:
            logger.warning(
                "[v117-A3] Validation phase timeout 20min, marking partial_validation"
            )
            full_text = (
                "[v117-A3] partial_validation: validation phase timed out. "
                "Scoring based on available outputs (code/api/ux may be incomplete)."
            )
```

**CRITICAL**: preserve the original argument list exactly — do not paraphrase or reorder. The `...arguments...` placeholder in this plan means "copy verbatim".

- [ ] **Step 4.5: Run test to verify pass**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v117_a3_validation_wallclock_test.py -v
```

Expected: PASS (all 3 tests).

- [ ] **Step 4.6: Commit**

```bash
cd /Users/prayer/yiju/backend
git add orchestration/_acceptance.py tests/v117_a3_validation_wallclock_test.py
git commit -m "feat(v117-A3): cap _run_validation_phase at 20min wall-clock with partial fallback"
```

---

## Task 5: B1 — AgentTaskBoard JSON 落盘 + startup 恢复

**根因**: `deploy/agent/agent_server/main.py:195` `AgentTaskBoard()` in-memory，sidecar OOM(exit=137) 被 OnFailure 重启后 board 空 → orchestrator reconnect 拿到空 agent-card，executor `use_board=False` → Claude Code 空转 24min。

**Files:**
- Modify: `src/hivecore_core/ones/task_board.py` (AgentTaskBoard 加 persist 支持)
- Modify: `/Users/prayer/yiju/deploy/agent/agent_server/main.py:195` (构造时传 persist_path)
- Modify: `/Users/prayer/yiju/deploy/agent/agent_server/taskboard_routes.py` (mutation 后调用 persist)
- Test: `tests/v117_b1_taskboard_persistence_test.py`

- [ ] **Step 5.1: Read current AgentTaskBoard class**

Run:
```bash
sed -n '69,175p' /Users/prayer/yiju/backend/src/hivecore_core/ones/task_board.py
```

- [ ] **Step 5.2: Write failing test**

Create `/Users/prayer/yiju/backend/tests/v117_b1_taskboard_persistence_test.py`:

```python
"""v117-B1: AgentTaskBoard persists to/restores from JSON on disk."""
import json
import os
from datetime import datetime, timezone

import pytest

from hivecore_core.ones.task_board import (
    AgentTaskBoard,
    TaskItem,
    TaskItemStatus,
)


def test_b1_board_persists_on_add_task(tmp_path):
    """Adding a task writes JSON snapshot to persist_path."""
    persist = tmp_path / "agent_boards" / "后端开发.json"
    board = AgentTaskBoard(
        agent_id="agent-335-2",
        agent_name="HiveCore-后端开发",
        role="后端开发",
        persist_path=str(persist),
    )
    board.add_task(TaskItem(task_id="t1", description="test task"))

    assert persist.exists(), "Board did not write JSON on add_task"
    data = json.loads(persist.read_text(encoding="utf-8"))
    assert data["agent_id"] == "agent-335-2"
    assert data["role"] == "后端开发"
    assert "t1" in data["tasks"]
    assert data["tasks"]["t1"]["description"] == "test task"


def test_b1_board_restores_from_disk(tmp_path):
    """Constructing with existing persist_path loads prior state."""
    persist = tmp_path / "agent_boards" / "前端开发.json"
    persist.parent.mkdir(parents=True)
    persist.write_text(json.dumps({
        "agent_id": "agent-335-1",
        "agent_name": "HiveCore-前端开发",
        "role": "前端开发",
        "current_task_id": "t7",
        "status": "working",
        "tasks": {
            "t7": {
                "task_id": "t7",
                "description": "resumed task",
                "status": "in_progress",
                "assigned_to": "agent-335-1",
                "parent_task_id": None,
                "output": None,
                "error": None,
                "created_at": "2026-04-22T00:00:00+00:00",
                "updated_at": "2026-04-22T00:05:00+00:00",
                "metadata": {},
            },
        },
    }, ensure_ascii=False), encoding="utf-8")

    board = AgentTaskBoard(
        agent_id="agent-335-1",
        agent_name="HiveCore-前端开发",
        role="前端开发",
        persist_path=str(persist),
    )
    assert "t7" in board.tasks
    assert board.tasks["t7"].description == "resumed task"
    assert board.tasks["t7"].status == TaskItemStatus.IN_PROGRESS
    assert board.current_task_id == "t7"
    assert board.status == "working"


def test_b1_no_persist_path_keeps_in_memory(tmp_path):
    """Backward-compat: if persist_path is None, behavior unchanged (no file I/O)."""
    board = AgentTaskBoard(
        agent_id="x",
        agent_name="x",
        role="x",
    )
    board.add_task(TaskItem(task_id="t1", description="d"))
    # No error, no file created
    assert "t1" in board.tasks


def test_b1_persist_is_atomic(tmp_path):
    """Persist uses temp-file + rename to avoid corrupted reads during crash."""
    persist = tmp_path / "board.json"
    board = AgentTaskBoard(
        agent_id="x",
        agent_name="x",
        role="x",
        persist_path=str(persist),
    )
    board.add_task(TaskItem(task_id="t1", description="d"))
    # Post condition: file exists AND is valid JSON (not half-written)
    data = json.loads(persist.read_text(encoding="utf-8"))
    assert data["tasks"]["t1"]["task_id"] == "t1"
    # Post condition: no leftover *.tmp file
    leftovers = list(persist.parent.glob("*.tmp"))
    assert not leftovers, f"Temp file not cleaned: {leftovers}"


def test_b1_status_updates_persist(tmp_path):
    """Mutations via start_task/complete_task/fail_task all persist."""
    persist = tmp_path / "board.json"
    board = AgentTaskBoard(
        agent_id="x",
        agent_name="x",
        role="x",
        persist_path=str(persist),
    )
    board.add_task(TaskItem(task_id="t1", description="d"))
    board.start_task("t1")
    board.complete_task("t1", output="done")

    data = json.loads(persist.read_text(encoding="utf-8"))
    assert data["tasks"]["t1"]["status"] == "completed"
    assert data["tasks"]["t1"]["output"] == "done"
```

- [ ] **Step 5.3: Run test to verify fail**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v117_b1_taskboard_persistence_test.py -v
```

Expected: FAIL — `AgentTaskBoard.__init__() got an unexpected keyword argument 'persist_path'`.

- [ ] **Step 5.4: Extend AgentTaskBoard with persist support**

Edit `src/hivecore_core/ones/task_board.py`. Replace the `AgentTaskBoard` class (starting line 69) with an extended version. Keep the existing API; add `persist_path` field + `_persist` + `__post_init__` + dict (de)serializers.

**Append to the imports at top of file** (after existing `from typing ... TYPE_CHECKING`):

```python
import json
import os
import tempfile
from pathlib import Path
```

**Replace `class AgentTaskBoard:` dataclass body** (starting at line 69). Find the existing class and update it to:

```python
@dataclass
class AgentTaskBoard:
    """Task board for a single agent.

    v117-B1: Optional disk persistence. When ``persist_path`` is provided:
      - __post_init__ loads prior state from disk (if file exists)
      - every mutation (add/start/complete/fail) writes JSON atomically
      - survives sidecar OOM restart (InMemoryTaskStore alone did not)
    """

    agent_id: str
    agent_name: str
    role: str = ""
    tasks: dict[str, TaskItem] = field(default_factory=dict)
    current_task_id: str | None = None
    status: str = "idle"  # idle, working, blocked, completed
    persist_path: str | None = None  # v117-B1: if set, JSON-persist each mutation

    def __post_init__(self) -> None:
        """v117-B1: restore from disk if persist_path exists."""
        if not self.persist_path:
            return
        try:
            if os.path.exists(self.persist_path):
                with open(self.persist_path, encoding="utf-8") as f:
                    data = json.load(f)
                self._apply_loaded_state(data)
        except Exception as exc:  # pylint: disable=broad-except
            # Corrupt file: log and continue with empty board (don't crash sidecar)
            import logging
            logging.getLogger(__name__).warning(
                "[v117-B1] Failed to load board from %s: %r",
                self.persist_path, exc,
            )

    def _apply_loaded_state(self, data: dict) -> None:
        """Populate self.* from JSON dict."""
        self.current_task_id = data.get("current_task_id")
        self.status = data.get("status", "idle")
        tasks_raw = data.get("tasks", {}) or {}
        for tid, t in tasks_raw.items():
            self.tasks[tid] = TaskItem(
                task_id=t["task_id"],
                description=t["description"],
                status=TaskItemStatus(t["status"]),
                assigned_to=t.get("assigned_to"),
                parent_task_id=t.get("parent_task_id"),
                output=t.get("output"),
                error=t.get("error"),
                created_at=datetime.fromisoformat(t["created_at"])
                    if t.get("created_at") else datetime.now(timezone.utc),
                updated_at=datetime.fromisoformat(t["updated_at"])
                    if t.get("updated_at") else datetime.now(timezone.utc),
                metadata=t.get("metadata", {}),
            )

    def _persist(self) -> None:
        """v117-B1: atomic JSON write. No-op if persist_path not set."""
        if not self.persist_path:
            return
        try:
            target = Path(self.persist_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            data = {
                "agent_id": self.agent_id,
                "agent_name": self.agent_name,
                "role": self.role,
                "current_task_id": self.current_task_id,
                "status": self.status,
                "tasks": {
                    tid: {
                        "task_id": t.task_id,
                        "description": t.description,
                        "status": t.status.value,
                        "assigned_to": t.assigned_to,
                        "parent_task_id": t.parent_task_id,
                        "output": t.output,
                        "error": t.error,
                        "created_at": t.created_at.isoformat(),
                        "updated_at": t.updated_at.isoformat(),
                        "metadata": t.metadata,
                    }
                    for tid, t in self.tasks.items()
                },
            }
            # atomic rename: write to tmp in same dir, fsync, rename
            fd, tmp = tempfile.mkstemp(
                prefix=target.name + ".", suffix=".tmp", dir=str(target.parent)
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, target)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except Exception as exc:  # pylint: disable=broad-except
            import logging
            logging.getLogger(__name__).warning(
                "[v117-B1] Persist failed for %s: %r",
                self.persist_path, exc,
            )

    def add_task(self, task: TaskItem) -> None:
        """Add a task to this agent's board."""
        task.assigned_to = self.agent_id
        self.tasks[task.task_id] = task
        self._persist()

    def start_task(self, task_id: str) -> None:
        """Start working on a task."""
        if task_id in self.tasks:
            self.tasks[task_id].start()
            self.current_task_id = task_id
            self.status = "working"
            self._persist()

    def complete_task(self, task_id: str, output: str | None = None) -> None:
        """Mark a task as completed."""
        if task_id in self.tasks:
            self.tasks[task_id].complete(output)
            if self.current_task_id == task_id:
                self.current_task_id = None
                pending = self.get_pending_tasks()
                self.status = "idle" if not pending else "working"
            self._persist()

    def fail_task(self, task_id: str, error: str | None = None) -> None:
        """Mark a task as failed."""
        if task_id in self.tasks:
            self.tasks[task_id].fail(error)
            if self.current_task_id == task_id:
                self.current_task_id = None
                self.status = "blocked"
            self._persist()

    def get_pending_tasks(self) -> list[TaskItem]:
        """Get all pending tasks."""
        return [
            t for t in self.tasks.values()
            if t.status == TaskItemStatus.PENDING
        ]

    def get_completed_tasks(self) -> list[TaskItem]:
        """Get all completed tasks."""
        return [
            t for t in self.tasks.values()
            if t.status == TaskItemStatus.COMPLETED
        ]

    def completion_rate(self) -> float:
        """Calculate task completion rate (excludes cancelled tasks)."""
        active = [
            t for t in self.tasks.values()
            if t.status != TaskItemStatus.CANCELLED
        ]
        if not active:
            return 0.0
        completed = sum(
            1 for t in active if t.status == TaskItemStatus.COMPLETED
        )
        return completed / len(active)

    def to_summary(self) -> str:
        """Generate a summary of this agent's task board."""
        lines = [f"## {self.agent_name} ({self.role})"]
        lines.append(f"状态: {self.status}")
        lines.append(f"任务完成率: {self.completion_rate():.0%}")
        lines.append("")
        # Preserve remainder of method from original (copy from lines 149+ of original file)
        return "\n".join(lines)
```

Then also update `taskboard_routes.py` at `/Users/prayer/yiju/deploy/agent/agent_server/taskboard_routes.py`:

Search for every site that mutates `board.tasks` directly (e.g., `board.tasks[...] = ...`, `del board.tasks[...]`, `board.tasks = rebuilt` at line 343). After each such mutation, add `board._persist()`:

Example edits:
- Line 208 (`board.tasks[schema.task_id] = item`): after this line, add `board._persist()`
- Line 235 (`del board.tasks[tid]`): after the loop containing this, add `board._persist()`
- Line 343 (`board.tasks = rebuilt`): after this line, add `board._persist()`
- Line 329 (`del board.tasks[schema.task_id]`): after this line, add `board._persist()`

- [ ] **Step 5.5: Wire persist_path in agent_server/main.py**

Edit `/Users/prayer/yiju/deploy/agent/agent_server/main.py:195`:

**Find**:
```python
    board = AgentTaskBoard(
        agent_id=agent_id,
        agent_name=f"HiveCore-{config['role']}",
        role=config["role"],
    )
```

**Replace with**:
```python
    # v117-B1: persist board to disk so OOM-triggered sidecar restart recovers state
    persist_dir = os.environ.get(
        "AGENT_BOARD_PERSIST_DIR",
        "/workspace/shared/agent_boards",
    )
    persist_path = os.path.join(persist_dir, f"{config['role']}.json")
    board = AgentTaskBoard(
        agent_id=agent_id,
        agent_name=f"HiveCore-{config['role']}",
        role=config["role"],
        persist_path=persist_path,
    )
```

- [ ] **Step 5.6: Run test to verify pass**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v117_b1_taskboard_persistence_test.py -v
```

Expected: PASS (all 5 tests).

- [ ] **Step 5.7: Commit**

```bash
cd /Users/prayer/yiju/backend
git add src/hivecore_core/ones/task_board.py tests/v117_b1_taskboard_persistence_test.py
git commit -m "feat(v117-B1): persist AgentTaskBoard to JSON for OOM-restart recovery"

# claude_runner.py and main.py and taskboard_routes.py live in yiju root
cd /Users/prayer/yiju
git add deploy/agent/agent_server/main.py deploy/agent/agent_server/taskboard_routes.py
git commit -m "feat(v117-B1): wire persist_path in agent sidecar taskboard"
```

If yiju is a single top-level git repo, both commits happen there. Run `git rev-parse --show-toplevel` in both dirs first to confirm.

---

## Task 6: B2 — Orchestrator reconnect 重推 pending tasks

**根因**: 即使 B1 保留 board state，仍有竞态 — sidecar crash 时磁盘写入不完整。orchestrator 已 dispatch 但未收 success 的 tasks 必须在 reconnect 后重新 push（幂等，task_id 相同 upsert）。

**Files:**
- Modify: `orchestration/container_orchestrator.py:2377` (reconnect 后加重推逻辑)
- Test: `tests/v117_b2_reconnect_repush_test.py`

- [ ] **Step 6.1: Locate reconnect code block**

Run:
```bash
grep -n "Streaming disconnected\|reconnecting\|agent-card.json" /Users/prayer/yiju/backend/orchestration/container_orchestrator.py | head -20
sed -n '2370,2410p' /Users/prayer/yiju/backend/orchestration/container_orchestrator.py
```

Note where reconnection happens and where we have access to `self.executor.push_tasks_to_agent` + the list of dispatched tasks (see `self._task_dispatch_cache` from v115-2a).

- [ ] **Step 6.2: Write failing test**

Create `/Users/prayer/yiju/backend/tests/v117_b2_reconnect_repush_test.py`:

```python
"""v117-B2: orchestrator re-pushes pending tasks after streaming reconnect."""
import re
from pathlib import Path


ORCH_PATH = Path("/Users/prayer/yiju/backend/orchestration/container_orchestrator.py")


def test_b2_reconnect_calls_get_pending_and_repush():
    """Source contains a v117-B2 helper that re-pushes pending tasks."""
    src = ORCH_PATH.read_text(encoding="utf-8")
    assert "[v117-B2]" in src, "v117-B2 marker absent"
    # Must call push_tasks_to_agent (the existing upsert primitive) inside
    # the reconnect success path
    assert re.search(
        r"\[v117-B2\][^\n]*reconnect[^\n]*re-?pushed",
        src,
    ), "No re-push log line; reconnect path may not retry tasks"


def test_b2_does_not_rebuild_task_list_from_scratch():
    """Re-push uses existing dispatch cache (v115-2a) not re-plan."""
    src = ORCH_PATH.read_text(encoding="utf-8")
    # A correct B2 must reference _task_dispatch_cache (from v115-2a) to find
    # in-flight tasks; it must NOT call consensus/planning again during reconnect
    assert "_task_dispatch_cache" in src, (
        "B2 must consult _task_dispatch_cache to know what to re-push"
    )
```

- [ ] **Step 6.3: Run test to verify fail**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v117_b2_reconnect_repush_test.py -v
```

Expected: FAIL — no `[v117-B2]` marker yet.

- [ ] **Step 6.4: Add helper + wire into reconnect path**

Edit `orchestration/container_orchestrator.py`. First, add a new helper method near `_redispatch_task_v115` (search for `def _redispatch_task_v115`). Add:

```python
    async def _v117_repush_pending_on_reconnect(
        self, agent_role: str, agent_url: str
    ) -> int:
        """v117-B2: after A2A streaming reconnect, re-push any tasks we
        dispatched to this agent that haven't returned success yet.

        Returns: number of tasks re-pushed.
        """
        # _task_dispatch_cache is built by v115-2a; key = (agent_role, task_id)
        cache = getattr(self, "_task_dispatch_cache", None)
        if not cache:
            return 0
        pending = []
        for key, task in cache.items():
            # cache stores dispatched tasks; filter by role + not-yet-completed
            cached_role, _task_id = key if isinstance(key, tuple) else (None, key)
            if cached_role != agent_role:
                continue
            # task dict has status field if updated via success callback
            if isinstance(task, dict) and task.get("status") == "completed":
                continue
            pending.append(task)
        if not pending:
            return 0
        try:
            await self.executor.push_tasks_to_agent(agent_url, pending)
            logger.info(
                "[v117-B2] reconnect: re-pushed %d pending task(s) to %s",
                len(pending), agent_role,
            )
            return len(pending)
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning(
                "[v117-B2] reconnect re-push failed for %s: %r",
                agent_role, exc,
            )
            return 0
```

Then locate the reconnect success path. Search the file for the log string already observed in v116 logs: `Successfully fetched agent card data`. Just after the reconnect completes successfully (i.e., the new A2AClient is constructed and `.send_message_streaming()` is about to be re-entered), invoke the helper:

Find (inside the reconnect loop, approximately after line 2347-2355):
```python
                        messageId=str(uuid.uuid4()),
```

Immediately BEFORE the streaming resumes (look for the next `async for event in` or equivalent line — this should be around line 2408), insert:

```python
                # v117-B2: re-push in-flight tasks before resuming stream
                try:
                    await self._v117_repush_pending_on_reconnect(
                        agent_role=role_for_agent,  # or whatever the variable is
                        agent_url=agent_url,
                    )
                except Exception as exc:  # pylint: disable=broad-except
                    logger.warning(
                        "[v117-B2] repush pre-stream error: %r", exc
                    )
```

**CRITICAL**: the exact variable name for agent role/URL depends on the loop's scope. Read lines 2300-2410 first to identify the correct variable names (likely `agent_role`, `agent_url`, `role`, or similar). Don't rename — use whatever exists.

- [ ] **Step 6.5: Run test to verify pass**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v117_b2_reconnect_repush_test.py -v
```

Expected: PASS (both tests).

- [ ] **Step 6.6: Commit**

```bash
cd /Users/prayer/yiju/backend
git add orchestration/container_orchestrator.py tests/v117_b2_reconnect_repush_test.py
git commit -m "feat(v117-B2): re-push pending tasks after A2A streaming reconnect"
```

---

## Task 7: B3 — A2A messageId 稳定化

**根因**: `container_orchestrator.py:1998` 和 `:2355` 两处都有 `messageId=str(uuid.uuid4())` — 每次 reconnect 都换新 id，A2A server 可能视为新订阅；配合 B1 持久化后，同一 round×agent 应保持同一 messageId 让 server 端识别 "这是同一次订阅" 而非重建。

**Files:**
- Modify: `orchestration/container_orchestrator.py:1998` + `:2355`
- Test: `tests/v117_b3_message_id_stable_test.py`

- [ ] **Step 7.1: Read both messageId sites**

Run:
```bash
sed -n '1990,2010p' /Users/prayer/yiju/backend/orchestration/container_orchestrator.py
sed -n '2345,2360p' /Users/prayer/yiju/backend/orchestration/container_orchestrator.py
```

Note both sites and what `execution_round_id` + `agent_role`/`role` variables are in scope.

- [ ] **Step 7.2: Write failing test**

Create `/Users/prayer/yiju/backend/tests/v117_b3_message_id_stable_test.py`:

```python
"""v117-B3: A2A messageId is stable (execution_round_id + agent_role)."""
import re
from pathlib import Path


ORCH_PATH = Path("/Users/prayer/yiju/backend/orchestration/container_orchestrator.py")


def test_b3_no_bare_uuid4_messageId():
    """No more messageId=str(uuid.uuid4()) in streaming construction paths."""
    src = ORCH_PATH.read_text(encoding="utf-8")
    # Search for the old pattern; only allow it inside a test or a comment
    lines = src.splitlines()
    offending = []
    for i, line in enumerate(lines, 1):
        if "messageId=str(uuid.uuid4())" in line:
            offending.append((i, line.strip()))
    assert not offending, (
        f"v117-B3: bare uuid4 messageId still present at lines: {offending}"
    )


def test_b3_stable_message_id_pattern_present():
    """Replacement uses execution_round_id + agent role or similar stable key."""
    src = ORCH_PATH.read_text(encoding="utf-8")
    assert "[v117-B3]" in src, "No v117-B3 marker comment"
    # Must use execution_round_id in messageId construction
    assert re.search(
        r"messageId\s*=\s*f?\"[^\"]*\{[^\"]*execution_round_id[^\"]*\}",
        src,
    ) or re.search(
        r"messageId\s*=\s*f?'[^']*\{[^']*execution_round_id[^']*\}",
        src,
    ), "messageId does not incorporate execution_round_id"
```

- [ ] **Step 7.3: Run test to verify fail**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v117_b3_message_id_stable_test.py -v
```

Expected: FAIL — both tests fail (uuid4 still present, no v117-B3 marker).

- [ ] **Step 7.4: Replace both messageId sites**

Edit `orchestration/container_orchestrator.py`.

At **line 1998**, find:
```python
                messageId=str(uuid.uuid4()),
```

Replace with:
```python
                # v117-B3: stable messageId — same round × agent = same subscription
                messageId=f"{self.execution_round_id}:{agent_role}",
```

At **line 2355**, same replacement:
```python
                            # v117-B3: stable messageId — same round × agent
                            messageId=f"{self.execution_round_id}:{agent_role}",
```

**CRITICAL**: identify the correct variable names in each scope:
- At line 1998: check if `self.execution_round_id` is accessible AND what the agent role variable is called (likely `agent_role`, `role`, or a field on a task object). If the naming differs, use whatever's in scope — don't invent new vars.
- At line 2355: same check. This site is inside the reconnect loop; it may use `role_for_agent` or similar.

If a scope lacks `execution_round_id`, search for where it is set/passed and use that; fall back to `round_id` or equivalent if used consistently in the file.

- [ ] **Step 7.5: Run test to verify pass**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v117_b3_message_id_stable_test.py -v
```

Expected: PASS (both tests).

- [ ] **Step 7.6: Commit**

```bash
cd /Users/prayer/yiju/backend
git add orchestration/container_orchestrator.py tests/v117_b3_message_id_stable_test.py
git commit -m "feat(v117-B3): stable A2A messageId (round_id:role) for reconnect continuity"
```

---

## Task 8: C1 — sub-id 白名单过滤 + synthesize guard

**根因** (见 spec 详细):
1. `_acceptance.py:4563-4589` 的 `if results:` block **无条件**用 LLM 原始 sub-id results 重建 `per_requirement`，覆盖已 synthesize 好的结果
2. `_missing_required_req_fields` (`:609`) 的 `if passed: continue` 跳过 passed items 的 id 校验，sub-id 漏网
3. 需要 `_canonicalize_req_id` 把 sub-id 归并到 main req_id

**Files:**
- Modify: `orchestration/_acceptance.py:609-660` (`_missing_required_req_fields`)
- Modify: `orchestration/_acceptance.py:4563-4589` (`if results:` block)
- Modify: `orchestration/_acceptance.py` (add `_canonicalize_req_id` helper near class top)
- Test: `tests/v117_c1_sub_id_filter_test.py`

- [ ] **Step 8.1: Read both sites**

Run:
```bash
sed -n '605,670p' /Users/prayer/yiju/backend/orchestration/_acceptance.py
sed -n '4540,4600p' /Users/prayer/yiju/backend/orchestration/_acceptance.py
```

- [ ] **Step 8.2: Write failing test**

Create `/Users/prayer/yiju/backend/tests/v117_c1_sub_id_filter_test.py`:

```python
"""v117-C1: sub-id whitelist filter + synthesize guard for per_requirement."""
import re
from pathlib import Path


ACCEPT_PATH = Path("/Users/prayer/yiju/backend/orchestration/_acceptance.py")


def test_c1_canonicalize_helper_defined():
    src = ACCEPT_PATH.read_text(encoding="utf-8")
    assert "def _canonicalize_req_id" in src, (
        "v117-C1 _canonicalize_req_id helper not defined"
    )


def test_c1_results_block_guarded_by_synthesize_flag():
    """if results: block respects per_requirement_synthesized flag."""
    src = ACCEPT_PATH.read_text(encoding="utf-8")
    # Find "if results:" in the file (may occur multiple times; we only care
    # that the C1 site at ~4563 now has synthesize guard)
    assert "per_requirement_synthesized" in src
    # New guard pattern: `if results and not data.get("per_requirement_synthesized")`
    pattern = (
        r"if\s+results\s+and\s+not\s+data\.get\(\s*[\"']per_requirement_synthesized"
    )
    assert re.search(pattern, src), (
        "v117-C1 synthesize guard not applied at `if results:` site"
    )


def test_c1_results_filters_invalid_ids():
    """Items with id not in req_ids_set (and not canonicalizable) are dropped."""
    src = ACCEPT_PATH.read_text(encoding="utf-8")
    # Must filter results before using them
    assert re.search(
        r"\[v117-C1\].{0,80}Dropped.{0,40}invalid.{0,40}req_ids",
        src,
    ), "v117-C1: no drop-log line for invalid ids"


def test_c1_missing_required_removes_passed_skip():
    """_missing_required_req_fields no longer skips passed items."""
    src = ACCEPT_PATH.read_text(encoding="utf-8")
    # Find the function body and ensure no `if passed: continue` or similar
    # inside it. We use a strict regex on the known helper.
    match = re.search(
        r"def _missing_required_req_fields\([^)]*\)[\s\S]*?\n\n(?:def |class )",
        src,
    )
    assert match, "helper not found"
    body = match.group(0)
    assert 'if item.get("passed"): continue' not in body, (
        "v117-C1: old passed-skip still present; sub-id on passed items will leak"
    )
    assert 'if item.get("passed"):\n            continue' not in body, (
        "v117-C1: old passed-skip (multiline) still present"
    )


def test_c1_canonicalize_behavior():
    """Basic unit test for _canonicalize_req_id."""
    import sys
    sys.path.insert(0, "/Users/prayer/yiju/backend")
    try:
        from orchestration._acceptance import _canonicalize_req_id
    except ImportError:
        # helper may be a method rather than module fn; OK
        return
    req_ids = {"req-1553.a", "req-1553.b", "req-1554.a"}
    # Already canonical
    assert _canonicalize_req_id("req-1553.a", req_ids) == "req-1553.a"
    # Sub-id with -sub suffix
    assert _canonicalize_req_id("req-1553.a-sub1", req_ids) == "req-1553.a"
    # Sub-id with extra numeric segment
    assert _canonicalize_req_id("req-1553.a.1", req_ids) == "req-1553.a"
    # Totally unrelated
    assert _canonicalize_req_id("req-9999.z", req_ids) is None
```

- [ ] **Step 8.3: Run test to verify fail**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v117_c1_sub_id_filter_test.py -v
```

Expected: FAIL — helper not defined, guard not applied.

- [ ] **Step 8.4: Add `_canonicalize_req_id` helper (module-level)**

Edit `orchestration/_acceptance.py`. Near the top of the file (after existing helpers like `_missing_required_req_fields`), add:

```python
def _canonicalize_req_id(rid: str, req_ids_set: set[str]) -> str | None:
    """v117-C1: map a possibly-sub-id requirement id to a main req_id.

    Main req_ids look like ``req-1553.a`` (one dot). Sub-id forms seen in
    production:
      - ``req-1553.a-sub1`` (dash suffix)
      - ``req-1553.a.1`` (extra numeric segment)

    Returns the canonical main req_id if it maps into ``req_ids_set``,
    otherwise ``None``.
    """
    if not rid:
        return None
    if rid in req_ids_set:
        return rid
    # strip "-sub<N>" suffix
    base = rid.split("-sub", 1)[0]
    if base in req_ids_set:
        return base
    # strip trailing ".<N>" (extra numeric segment after letter)
    # e.g. "req-1553.a.1" -> "req-1553.a"
    parts = base.split(".")
    if len(parts) >= 3:
        trimmed = ".".join(parts[:2])
        if trimmed in req_ids_set:
            return trimmed
    return None
```

- [ ] **Step 8.5: Remove passed-skip in `_missing_required_req_fields`**

Edit `orchestration/_acceptance.py:609-660`. Read the function body first:

```bash
sed -n '640,660p' /Users/prayer/yiju/backend/orchestration/_acceptance.py
```

Find the `if item.get("passed"):` line and the `continue` that follows it. Remove both lines. The function now validates ids for ALL items (passed or not).

- [ ] **Step 8.6: Apply synthesize guard + whitelist filter to `if results:` block**

Edit `orchestration/_acceptance.py:4563-4589`. Read the block first:

```bash
sed -n '4560,4595p' /Users/prayer/yiju/backend/orchestration/_acceptance.py
```

Find the line `if results:` (around 4563) and modify the block so that:

1. The outer guard becomes `if results and not data.get("per_requirement_synthesized"):`
2. Inside, before iterating `results` to rebuild per_req, first filter + canonicalize:

Replace the existing block body with:

```python
            # v117-C1: guard against overwriting fallback-synthesized per_req
            if results and not data.get("per_requirement_synthesized"):
                req_ids_set = set(req_ids)
                filtered = []
                dropped = []
                for item in results:
                    rid = item.get("id", "") if isinstance(item, dict) else ""
                    canonical = _canonicalize_req_id(rid, req_ids_set)
                    if canonical is None:
                        dropped.append(rid)
                        continue
                    if canonical != rid:
                        item["id"] = canonical
                    filtered.append(item)
                if dropped:
                    logger.warning(
                        "[v117-C1] Dropped %d invalid req_ids: %s",
                        len(dropped), dropped[:5],
                    )
                results = filtered
                # ... (keep the subsequent per_req rebuild loop, now operating
                # on filtered list only)
            else:
                logger.info(
                    "[v117-C1] Skip per_req rebuild: "
                    "synthesized=%s, results_count=%d",
                    data.get("per_requirement_synthesized"), len(results or []),
                )
```

**CRITICAL**: preserve the rest of the per_req rebuild loop exactly — this change only adds the outer guard + filter step. Read the full original block 4563-4589 before editing so you can keep lines inside the `if` body unchanged (they now operate on the filtered `results` list).

- [ ] **Step 8.7: Run test to verify pass**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v117_c1_sub_id_filter_test.py -v
```

Expected: PASS (all 5 tests).

- [ ] **Step 8.8: Commit**

```bash
cd /Users/prayer/yiju/backend
git add orchestration/_acceptance.py tests/v117_c1_sub_id_filter_test.py
git commit -m "feat(v117-C1): sub-id whitelist filter + synthesize guard for per_requirement"
```

---

## Task 9: C2 — Scoring schema enum 硬约束

**根因**: C1 是 server-side 过滤 (兜底)。**源头**治理是让 LLM 输出层就不可能写出 sub-id。DashScope anthropic-compatible endpoint 遵循 JSON Schema，`enum` keyword 会被转为硬约束。

**Files:**
- Modify: `orchestration/_acceptance.py` scoring_prompt 里 `submit_requirements` tool schema
- Test: `tests/v117_c2_schema_enum_test.py`

- [ ] **Step 9.1: Locate scoring schema**

Run:
```bash
grep -n "submit_requirements\|per_requirement.*\"type\": \"array\"\|\"id\":\s*{" /Users/prayer/yiju/backend/orchestration/_acceptance.py | head -20
```

Find the block where the `submit_requirements` tool's JSON Schema defines the `id` field inside `per_requirement` items.

- [ ] **Step 9.2: Write failing test**

Create `/Users/prayer/yiju/backend/tests/v117_c2_schema_enum_test.py`:

```python
"""v117-C2: scoring_prompt tool schema uses enum constraint on per_req id."""
import re
from pathlib import Path


ACCEPT_PATH = Path("/Users/prayer/yiju/backend/orchestration/_acceptance.py")


def test_c2_schema_mentions_enum_for_req_id():
    src = ACCEPT_PATH.read_text(encoding="utf-8")
    assert "[v117-C2]" in src, "no v117-C2 marker"
    # Must build an enum that uses req_ids as the allowed list
    # Pattern example: "enum": req_ids  OR  "enum": list(req_ids_set)
    assert re.search(
        r'"enum"\s*:\s*(req_ids|list\(req_ids_set\)|sorted\(req_ids',
        src,
    ), "schema not using enum=req_ids constraint for id"


def test_c2_describes_main_req_only():
    src = ACCEPT_PATH.read_text(encoding="utf-8")
    # Description should explicitly forbid sub-ids
    assert (
        "sub-id" in src.lower() or "sub id" in src.lower()
        or "main req" in src.lower() or "sub-ids not allowed" in src.lower()
    ), "schema description does not mention sub-id prohibition"
```

- [ ] **Step 9.3: Run test to verify fail**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v117_c2_schema_enum_test.py -v
```

Expected: FAIL.

- [ ] **Step 9.4: Apply enum constraint**

Edit `orchestration/_acceptance.py`. In the `submit_requirements` tool schema (locate by the grep in Step 9.1), find the `"id": { ... }` sub-schema inside `"per_requirement"` items.

Current schema (example):
```python
                        "id": {
                            "type": "string",
                            "description": "Requirement ID",
                        },
```

Replace with:
```python
                        "id": {
                            "type": "string",
                            "enum": req_ids,  # v117-C2: hard-constraint to main req_ids; sub-ids not allowed
                            "description": (
                                "Main requirement ID (e.g. 'req-1553.a'). "
                                "Sub-ids (e.g. 'req-1553.a-sub1' or 'req-1553.a.1') "
                                "are not allowed — DashScope will reject them."
                            ),
                        },
```

**CRITICAL**: confirm `req_ids` (or `list(req_ids_set)` or similar) is in scope at the point the schema is constructed. If the schema is a module-level constant dict, you'll need to refactor it into a function that accepts `req_ids` and returns the schema dict. Search for the function that produces scoring_prompt and pipe `req_ids` through. Example refactor sketch:

```python
def _build_submit_requirements_tool(req_ids: list[str]) -> dict:
    return {
        "name": "submit_requirements",
        ...
        "input_schema": {
            ...
            "properties": {
                ...
                "per_requirement": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {
                                "type": "string",
                                "enum": req_ids,
                                "description": (
                                    "Main requirement ID. v117-C2: enum-constrained. "
                                    "Sub-ids not allowed."
                                ),
                            },
                            ...
                        },
                    },
                },
            },
        },
    }
```

and call `_build_submit_requirements_tool(req_ids)` where the schema is plugged into the request.

- [ ] **Step 9.5: Run test to verify pass**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v117_c2_schema_enum_test.py -v
```

Expected: PASS.

- [ ] **Step 9.6: Commit**

```bash
cd /Users/prayer/yiju/backend
git add orchestration/_acceptance.py tests/v117_c2_schema_enum_test.py
git commit -m "feat(v117-C2): enum-constrain scoring schema id to main req_ids"
```

---

## Post-Tasks: Build bundle + Deploy + Smoke

- [ ] **Step 10.1: Run the full test suite**

```bash
cd /Users/prayer/yiju/backend && pytest tests/v117_*.py -v
```

Expected: All v117 tests pass.

- [ ] **Step 10.2: Run pre-existing tests (no regression)**

```bash
cd /Users/prayer/yiju/backend && pytest tests/ -q --tb=short -x 2>&1 | tail -30
```

Expected: No pre-existing tests break.

- [ ] **Step 10.3: Build v117.0 bundle**

```bash
cd /Users/prayer/yiju/backend
bash deploy/orchestrator/push_code.sh v117.0 2>&1 | tail -20
```

Expected: bundle uploaded to `oss://pro-hive/code-bundles/orchestrator-v117.0.tar.gz`.

- [ ] **Step 10.4: Update aliyun orchestrator env**

```bash
ssh aliyun-hivecore 'sudo sed -i "s|orchestrator-v[0-9.]*\.tar\.gz|orchestrator-v117.0.tar.gz|" /etc/hivecore-celery-extra.env && sudo systemctl restart hivecore-celery-exec.service'
```

- [ ] **Step 10.5: Verify deployment**

```bash
ssh aliyun-hivecore 'cat /etc/hivecore-celery-extra.env | grep CODE_BUNDLE_URL'
```

Expected: output shows `orchestrator-v117.0.tar.gz`.

- [ ] **Step 10.6: Start project 335 smoke round**

```bash
curl -sS -X POST http://mainapi.yisuitec.com/api/execution/projects/335/rounds/ \
  -H "Content-Type: application/json" \
  -d '{"trigger": "smoke-v117.0"}' 2>&1 | tail -10
```

Capture the returned `round_id` for polling.

- [ ] **Step 10.7: 5min cron poll**

Use Monitor skill:
```bash
bash /Users/prayer/yiju/.claude/skills/monitor/scripts/eci-monitor.sh round <round_id>
```

Watch for:
- **R1 per_req > 0** (validates C1 + C2)
- **No 15min+ silent hang** (validates A1 + A2 + A3)
- **Best score > 58%** (v115's best) — stretch goal for v117

---

## Self-Review (plan coverage)

### Spec coverage

| Spec item | Task | Covered? |
|---|---|---|
| A1 `_make_workspace_readonly` → asyncio.to_thread | Task 2 | ✅ |
| A2 ClaudeRunner stderr drain | Task 3 | ✅ |
| A3 `_run_validation_phase` 20min wall-clock | Task 4 | ✅ |
| B1 AgentTaskBoard JSON 落盘 + restore | Task 5 | ✅ |
| B2 orchestrator reconnect 重推 pending | Task 6 | ✅ |
| B3 A2A messageId 稳定化 | Task 7 | ✅ |
| C1 sub-id 白名单 + synthesize guard | Task 8 | ✅ |
| C2 scoring schema enum | Task 9 | ✅ |
| C3 `%s` → `%r + type().__name__` | Task 1 | ✅ |

All 9 spec items covered; no gaps.

### Placeholder scan
- No `TBD` / `TODO` / "implement later" in task bodies.
- Tasks with variable-name uncertainty (Task 3/6/7 "CRITICAL" notes) give clear instructions to grep first and use existing scope names — not placeholders, but an instruction to adapt to real code.

### Type/signature consistency
- `AgentTaskBoard.persist_path` field added consistently (Task 5)
- `_canonicalize_req_id(rid, req_ids_set) -> str | None` used identically in Task 8 test + implementation
- `_v117_repush_pending_on_reconnect(agent_role, agent_url) -> int` signature consistent

### Back-compat checks
- B1: `persist_path=None` keeps legacy in-memory behavior (Task 5, test `test_b1_no_persist_path_keeps_in_memory`)
- C2: if DashScope rejects enum, C1 still filters server-side (tested independently)
- A3 timeout doesn't kill the round — falls back to `partial_validation` text for scoring

### Execution order dependencies
- Task 5 (B1) should run before Task 6 (B2) because B2 test assumes persist mechanism exists (but tests are static-analysis based so technically independent)
- Task 8 (C1) should run before Task 9 (C2) because C2 tests check for `enum` usage with `req_ids` in scope, which C1 prep may touch

---

**Plan complete and saved to `docs/superpowers/plans/2026-04-22-hivecore-v117-root-cause-fixes.md`**.

Offering execution options:

1. **Subagent-Driven (recommended)** — dispatch one fresh subagent per task, two-stage review (spec compliance + code quality) between tasks, auto-iterate to green tests.
2. **Inline Execution** — execute in this session with checkpoints for user review.

Which approach?
