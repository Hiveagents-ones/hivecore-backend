# 收敛性修复 B+ Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 修 2026-05-12 三个 round 实证收敛性 bug — case 3 死锁、regression 漏追文件、parser 漏 thinking、v131 吞栈、monitor 误判、bundle 滞后

**Architecture:** 在 caller 端切 case 3 (roundtable 不再依赖 agent text 信号,全 reverify 由代码事实判断);其他几项分别在 backend / bundle / 本地 skill 内最小化修复

**Tech Stack:** Python 3.12, pytest 8.4, asyncio, anthropic SDK 0.75, claude code CLI

**Spec:** `docs/superpowers/specs/2026-05-12-convergence-bplus-fixes-design.md`

---

## Pre-flight

- [ ] **Pre.1: 确认当前 git 分支是 `aliyun`**

```bash
cd /Users/prayer/yiju/backend && git branch --show-current
```
Expected: `aliyun`

- [ ] **Pre.2: 确认 backend/spec 已提交 (or 不提交)**

```bash
cd /Users/prayer/yiju/backend && git status docs/superpowers/specs/2026-05-12-convergence-bplus-fixes-design.md
```
若 untracked,本计划 Task 1 顺手把 spec + plan 一起 commit。

---

## File Structure

- **Backend** (`/Users/prayer/yiju/backend/`, branch=aliyun):
  - Modify: `orchestration/_acceptance.py:2236-2267` — Roundtable touched → full reverify
  - Modify: `orchestration/container_orchestrator.py:7357-7363` — v131 catch-all 加 traceback
  - Modify: `orchestration/container_orchestrator.py:8308-8350` — Regression hint glob fallback
  - Create: `tests/test_roundtable_reverify_bplus.py` — Task 1 单测
  - Create: `tests/test_regression_glob_fallback.py` — Task 6 单测
- **Bundle 源** (`/Users/prayer/yiju/deploy/`):
  - Modify: `agent/claude_runner.py:561,732,952,368-382` — parser thinking 支持
  - Modify: `agent/agent_server/executor.py:1626-1652` — A2A relay thinking SSE
  - Create: `backend/tests/test_claude_runner_thinking.py` — Task 2 单测 (放 backend/tests 内,因 backend pytest 配置完整)
- **本地 skill**:
  - Modify: `/Users/prayer/yiju/.claude/skills/monitor/scripts/eci-monitor.sh:681` — 动态 agent 列表
  - Modify: 同文件,delivery check 段 — 识别 keepalive
- **Ops**:
  - 删除 ECI `eci-bp1d21tqp3lofj4sokfz` (a2400b75)

---

## Task 1: Framework — Roundtable 全 reverify (case 3 死锁修复)

**Files:**
- Modify: `backend/orchestration/_acceptance.py:2236-2267`
- Test: `backend/tests/test_roundtable_reverify_bplus.py` (新增)

### Step 1.1: 写失败测试

- [ ] Create `backend/tests/test_roundtable_reverify_bplus.py`:

```python
"""Test B+ T1: Roundtable reverify runs for all dispatched rids,
not just those with non-empty agent_response (case 3 fix).

Background: 1ed6bfa7 实证 — agent 走 tool_use 干完事 (git push),
但跳过 final text turn → agent_response="" → 原逻辑认为 "没修" →
reverify 跳过 → score 不升级 → 死锁.

Fix: 不再用 agent_response 当 gate, 所有 dispatched rid 全部进 reverify.
"""
from unittest.mock import AsyncMock, MagicMock, patch
import pytest


@pytest.mark.asyncio
async def test_reverify_runs_for_empty_response_when_dispatched():
    """case 3: agent_response 空但 rid 被 dispatched → 仍进 reverify."""
    from orchestration._acceptance import AcceptanceValidator

    av = AcceptanceValidator.__new__(AcceptanceValidator)
    av._agent_instances = {"agent-A": MagicMock(agent_id="agent-A", url="http://x")}
    av._reverify_after_roundtable = AsyncMock()

    acceptance = {
        "per_requirement": {
            "req-1": {"passed": False, "score": 0.0, "reason": "broken"},
        },
    }
    # Simulate: rid dispatched to agent-A, but agent_response is empty
    issues = [{
        "requirement_id": "req-1",
        "agent_id": "agent-A",
        "agent_response": "",  # ← case 3
        "reason": "broken",
    }]

    # Inline the dispatch tail logic we want to assert about.
    # Call helper directly so we don't have to spin up the whole
    # _post_process_per_requirement pipeline.
    await av._dispatch_reverify_bplus(acceptance, issues)

    # Reverify must have been invoked with the dispatched issue —
    # the agent_response="" should NOT have filtered it out.
    av._reverify_after_roundtable.assert_called_once()
    call_args = av._reverify_after_roundtable.call_args
    forwarded_issues = call_args[0][1]
    assert len(forwarded_issues) == 1
    assert forwarded_issues[0]["requirement_id"] == "req-1"
    assert acceptance["roundtable_dispatched"] == ["req-1"]


@pytest.mark.asyncio
async def test_reverify_skips_non_dispatched_issues():
    """rid 没 agent_id 或不在 instances → 不进 reverify."""
    from orchestration._acceptance import AcceptanceValidator

    av = AcceptanceValidator.__new__(AcceptanceValidator)
    av._agent_instances = {"agent-A": MagicMock()}
    av._reverify_after_roundtable = AsyncMock()

    acceptance = {"per_requirement": {}}
    issues = [
        {"requirement_id": "req-1", "agent_id": None, "agent_response": "anything"},
        {"requirement_id": "req-2", "agent_id": "unknown", "agent_response": "x"},
    ]

    await av._dispatch_reverify_bplus(acceptance, issues)

    av._reverify_after_roundtable.assert_not_called()
    assert "roundtable_dispatched" not in acceptance
```

### Step 1.2: 跑测试看它失败

- [ ] Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/test_roundtable_reverify_bplus.py -v
```
Expected: FAIL with `AttributeError: ... has no attribute '_dispatch_reverify_bplus'`

### Step 1.3: 改 `_acceptance.py:2236-2267`

- [ ] 把 L2236-2267 整段:
```python
# B3: record which rids were actually touched by Roundtable
# (agent ack'd the A2A). Next round can use this to know
# "these are being worked on, don't re-dispatch" and to
# re-weight regression detection (touched → expect change).
touched = [
    i["requirement_id"] for i in issues
    if i.get("agent_response")
]
if touched:
    acceptance["roundtable_touched"] = touched
    logger.info(
        "Roundtable: %d rid(s) touched", len(touched),
    )

# v135: re-verify acceptance for rids that the roundtable just
# asked agents to fix.  Without this, a successful hot-patch
# (agent fixed + git push) lands AFTER acceptance score is
# frozen → rid stays marked fail in final acceptance_map even
# though the code on disk now satisfies the requirement.
# 461 v133 evidence: req-2953.c (workflow permission UI) was
# asked at 12:23 and agent committed the fix at 12:24:46,
# but final acceptance written at 12:34 still flagged it
# failed.  Re-verify pulls latest delivery and asks a quick
# verifier LLM whether each fixed rid now passes.
if touched:
    try:
        await self._reverify_after_roundtable(
            acceptance, [
                i for i in issues if i.get("agent_response")
            ],
        )
    except Exception as exc:
        logger.warning(
            "[v135] _reverify_after_roundtable raised: %s",
            exc, exc_info=True,
        )
```

替换为对新 helper `_dispatch_reverify_bplus` 的调用:

```python
# B+ T1 (case 3 死锁修复): 不再用 agent_response 当 trigger 信号.
# agent 在 tool_use only 模式下可能没产 final text 但已 git push,
# 让 reverify 用代码事实判断,而非预筛.  实证: 1ed6bfa7 R4 全部
# agent (0 chars) 实际多数都已经 commit 了改动.
await self._dispatch_reverify_bplus(acceptance, issues)
```

- [ ] 在 `_reverify_after_roundtable` 方法**之前** (L2271 前) 加新 helper:

```python
async def _dispatch_reverify_bplus(
    self,
    acceptance: dict[str, Any],
    issues: list[dict[str, Any]],
) -> None:
    """v_bplus T1: re-verify ALL dispatched rids (case 3 fix).

    Background: prior to v_bplus, ``touched`` was filtered by
    ``i.get("agent_response")``.  qwen3.5-plus偶发跳过 final
    text turn 即 case 3 (executor.py:_handle_peer_query — agent
    did real work via Read/Write/Bash + git push but emitted no
    final summary text), making agent_response empty and falsely
    bypassing reverify.  1ed6bfa7 R4 实证: 11/11 task rc=0 +
    output_tokens 1k-25k 但 result.text="".

    Fix: trigger reverify for every dispatched rid (rid that
    has a known agent in our instance pool).  Reverify itself
    inspects on-disk code via verifier LLM and is silent on
    failure — no false positives, only catches missed positives.
    """
    if not issues:
        return
    dispatched = [
        i for i in issues
        if i.get("requirement_id")
        and i.get("agent_id") in self._agent_instances
    ]
    if not dispatched:
        return

    rids = [i["requirement_id"] for i in dispatched]
    acceptance["roundtable_dispatched"] = rids
    logger.info(
        "Roundtable: %d rid(s) dispatched for reverify (B+ T1)",
        len(rids),
    )
    try:
        await self._reverify_after_roundtable(acceptance, dispatched)
    except Exception as exc:
        logger.warning(
            "[B+ T1] _reverify_after_roundtable raised: %s",
            exc, exc_info=True,
        )
```

### Step 1.4: 跑测试看它通过

- [ ] Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/test_roundtable_reverify_bplus.py -v
```
Expected: 2 passed

### Step 1.5: 确认无 `roundtable_touched` 外部 reader

- [ ] Run:
```bash
cd /Users/prayer/yiju && grep -rn "roundtable_touched" --include="*.py" --include="*.ts" --include="*.tsx" --include="*.sh" 2>/dev/null | grep -v __pycache__ | grep -v node_modules | grep -v worktrees
```
Expected: 仅 backend/orchestration/_acceptance.py 旧代码(已被本 task 删除);若有任何其它 reader,需要同步改名

### Step 1.6: 跑相关回归测试

- [ ] Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/ -k "roundtable or reverify or acceptance" -v 2>&1 | tail -30
```
Expected: 已有 roundtable/reverify/acceptance 测试不破

### Step 1.7: Commit

- [ ] Run:
```bash
cd /Users/prayer/yiju/backend && \
  git add docs/superpowers/specs/2026-05-12-convergence-bplus-fixes-design.md \
          docs/superpowers/plans/2026-05-12-convergence-bplus-fixes.md \
          orchestration/_acceptance.py \
          tests/test_roundtable_reverify_bplus.py && \
  git commit -m "fix(roundtable): reverify all dispatched rids (case 3 死锁修复)

不再用 agent_response 当 trigger 信号. qwen3.5-plus 在 tool_use
only 模式下偶发跳过 final text turn,agent_response 永远空但
agent 实际已 git push. 让 reverify 直接判断代码事实.

实证: 1ed6bfa7 R4 11/11 task rc=0 + output_tokens 1k-25k 但
result.text='',touched 空 → reverify 跳过 → score 不升级 →
死锁."
```

---

## Task 2: Parser — claude_runner.py thinking block 支持

**Files:**
- Modify: `deploy/agent/claude_runner.py:368-382, 561, 732-745, 951-954`
- Modify: `deploy/agent/agent_server/executor.py:1626-1652`
- Test: `backend/tests/test_claude_runner_thinking.py` (新增)

### Step 2.1: 写失败测试

- [ ] Create `backend/tests/test_claude_runner_thinking.py`:

```python
"""Test B+ T2: claude_runner extracts thinking block as fallback
when text block is empty (qwen3.5-plus drift mitigation).

Verifies the static parser _extract_text_from_stream_json:
- text block present → use text (clean output, no thinking pollution)
- text empty + thinking present → fallback to thinking with prefix
- both present → text only (正常情况, qwen 默认输出双 block)
"""
import sys
import pytest

# Make claude_runner importable from deploy/agent
sys.path.insert(0, "/Users/prayer/yiju/deploy/agent")


def test_extract_text_only():
    """正常: text block 有内容, 干净抽 text."""
    from claude_runner import _extract_text_from_stream_json

    raw = '\n'.join([
        '{"type": "assistant", "message": {"content": ['
        '{"type": "text", "text": "Hello world"}'
        ']}}',
    ])
    assert _extract_text_from_stream_json(raw) == "Hello world"


def test_extract_thinking_fallback_when_text_empty():
    """drift: 只有 thinking block 没 text → 用 thinking 兜底."""
    from claude_runner import _extract_text_from_stream_json

    raw = '\n'.join([
        '{"type": "assistant", "message": {"content": ['
        '{"type": "thinking", "thinking": "Let me reason about this..."}'
        ']}}',
    ])
    result = _extract_text_from_stream_json(raw)
    assert "[thinking-only fallback]" in result
    assert "Let me reason about this..." in result


def test_extract_text_preferred_over_thinking():
    """text 优先: 两 block 都有时, 只用 text (避免冗长 thinking 污染)."""
    from claude_runner import _extract_text_from_stream_json

    raw = '\n'.join([
        '{"type": "assistant", "message": {"content": ['
        '{"type": "thinking", "thinking": "Internal reasoning..."},'
        '{"type": "text", "text": "Final answer"}'
        ']}}',
    ])
    result = _extract_text_from_stream_json(raw)
    assert result == "Final answer"
    assert "Internal reasoning" not in result


def test_extract_empty_when_both_empty():
    """没 text 没 thinking → 空字符串 (维持现有行为)."""
    from claude_runner import _extract_text_from_stream_json

    raw = '\n'.join([
        '{"type": "assistant", "message": {"content": ['
        '{"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}'
        ']}}',
    ])
    assert _extract_text_from_stream_json(raw) == ""
```

### Step 2.2: 跑测试看它失败

- [ ] Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/test_claude_runner_thinking.py -v
```
Expected: `test_extract_thinking_fallback_when_text_empty` FAIL (现在 thinking 被丢)

### Step 2.3: 改 `claude_runner.py:368-382` 静态 parser

- [ ] 把:
```python
def _extract_text_from_stream_json(raw_output: str) -> str:
    """Extract text content from raw stream-json output."""
    texts: list[str] = []
    for line in raw_output.split("\n"):
        try:
            evt = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if evt.get("type") == "assistant" and "message" in evt:
            for block in evt["message"].get("content", []):
                if isinstance(block, dict) and block.get("type") == "text":
                    t = block.get("text", "")
                    if t:
                        texts.append(t)
    return "\n".join(texts)
```

改为(text 优先, thinking 兜底):

```python
def _extract_text_from_stream_json(raw_output: str) -> str:
    """Extract text content from raw stream-json output.

    Strategy: text block has priority (clean output). If no text
    block produced content (qwen3.5-plus偶发 drift to thinking-only),
    fall back to thinking block content with a clear prefix.
    """
    texts: list[str] = []
    thinkings: list[str] = []
    for line in raw_output.split("\n"):
        try:
            evt = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if evt.get("type") == "assistant" and "message" in evt:
            for block in evt["message"].get("content", []):
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    t = block.get("text", "")
                    if t:
                        texts.append(t)
                elif btype == "thinking":
                    t = block.get("thinking", "")
                    if t:
                        thinkings.append(t)
    if texts:
        return "\n".join(texts)
    if thinkings:
        return "[thinking-only fallback]\n" + "\n".join(thinkings)
    return ""
```

### Step 2.4: 跑静态 parser 测试通过

- [ ] Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/test_claude_runner_thinking.py -v
```
Expected: 4 passed

### Step 2.5: 改 main stream loop `claude_runner.py:561`

- [ ] 在 L561 `text_chunks: list[str] = []` 之后插入:
```python
thinking_chunks: list[str] = []  # B+ T2: thinking fallback storage
```

### Step 2.6: 改 main stream loop `claude_runner.py:732-745`

- [ ] 在 L732 `elif block.get("type") == "text":` 那个分支**之后**(L745 结束后),新增 `thinking` 分支:

```python
elif block.get("type") == "thinking":
    # B+ T2: qwen3.5-plus 默认输出 [thinking, text] 双 block;
    # 偶发 drift 到 thinking-only (no text). 单独存,
    # final text empty 时兜底,正常情况不污染 text 输出.
    _last_activity = (
        asyncio.get_event_loop().time()
    )
    _thinking_text = block.get("thinking", "")
    if _thinking_text:
        thinking_chunks.append(_thinking_text)
        logger.debug(
            "[%s] [thinking] %s",
            phase, _thinking_text[:200],
        )
```

### Step 2.7: 改 final text 装配 `claude_runner.py:951-954`

- [ ] 把:
```python
elapsed = asyncio.get_event_loop().time() - _start
text = "\n".join(text_chunks)
if not text.strip():
    text = _extract_text_from_stream_json("\n".join(output_lines))
```

改为:

```python
elapsed = asyncio.get_event_loop().time() - _start
text = "\n".join(text_chunks)
if not text.strip():
    # First fallback: re-parse output_lines (now handles thinking too)
    text = _extract_text_from_stream_json("\n".join(output_lines))
if not text.strip() and thinking_chunks:
    # B+ T2: live-stream thinking_chunks (set in stream loop above) —
    # final defense when both text branches found nothing.
    text = "[thinking-only fallback]\n" + "\n".join(thinking_chunks)
    logger.info(
        "[%s] result.text fallback to thinking blocks "
        "(%d chunks, %d chars)",
        phase, len(thinking_chunks), len(text),
    )
```

### Step 2.8: 改 A2A relay `executor.py:1626-1652`

- [ ] 在 `_handle_stream_event` 的 `text` 分支 (L1630-1652) 之后,`tool_use` 分支 (L1653) 之前,插入 `thinking` 分支:

```python
elif block.get("type") == "thinking":
    # B+ T2: A2A SSE relay — show thinking to orchestrator
    # (with [thinking] prefix) for debugging. Final output
    # collection happens in claude_runner (text + fallback);
    # do NOT push to output_chunks here.
    thinking_text = block.get("thinking", "")
    if thinking_text:
        preview = thinking_text[:200].replace("\n", " ")
        status_msg = new_agent_text_message(
            f"[{self.role}] [thinking]{preview}",
            task.context_id,
            task.id,
        )
        await event_queue.enqueue_event(
            TaskStatusUpdateEvent(
                task_id=task.id,
                context_id=task.context_id,
                status=TaskStatus(
                    state=TaskState.working,
                    message=status_msg,
                ),
                final=False,
            )
        )
```

### Step 2.9: 跑测试

- [ ] Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/test_claude_runner_thinking.py -v
```
Expected: 4 passed

- [ ] 烟测 syntax: `python3 -c "import sys; sys.path.insert(0, '/Users/prayer/yiju/deploy/agent'); import claude_runner; print('ok')"`
Expected: `ok`

- [ ] 烟测 executor: `python3 -c "import sys; sys.path.insert(0, '/Users/prayer/yiju/deploy/agent'); from agent_server import executor; print('ok')"`
Expected: `ok` (若 import 链有 a2a 依赖问题,只要 module-level 不报错即可)

### Step 2.10: Commit

- [ ] Run:
```bash
cd /Users/prayer/yiju && \
  git -C deploy add agent/claude_runner.py agent/agent_server/executor.py && \
  git -C backend add tests/test_claude_runner_thinking.py && \
  git -C deploy commit -m "fix(parser): handle thinking block as fallback (qwen drift mitigation)

qwen3.5-plus 默认输出 [thinking, text] 双 block. parser 三处仅
抽 text 导致 drift to thinking-only 时 result.text 空. 修复:
text 优先, thinking 兜底, A2A SSE 转发 thinking 给 orchestrator.

实证: 本地复现 qwen3.5-plus 输出 final.content = [thinking_block,
text_block]." && \
  git -C backend commit -m "test(parser): thinking block fallback unit tests"
```

---

## Task 3: v131 plan-critique catch-all 打栈帧

**Files:**
- Modify: `backend/orchestration/container_orchestrator.py:7357-7363`

### Step 3.1: 改 catch-all

- [ ] 把 L7357-7363:
```python
                except Exception as exc:
                    # Silent skip — plan-critique failure must not
                    # break the fix-round dispatch.
                    logger.warning(
                        "[v131] plan-critique batch item failed for %s: %s",
                        agent_id, exc,
                    )
```

改为:

```python
                except Exception as exc:
                    # B+ T3: print full traceback for diagnosis.
                    # 1ed6bfa7 实证 R3 12 条 "'list' object has no
                    # attribute 'get'" 全部吞栈,无法定位是哪个 .get()
                    # 在 _inject_plan_critique_result / mitigations
                    # path 上踩到 list. 保留 silent skip 语义
                    # (warning 级,不破坏 fix-round dispatch).
                    import traceback as _tb
                    logger.warning(
                        "[v131] plan-critique batch item failed for %s: %s\n%s",
                        agent_id, exc, _tb.format_exc(),
                    )
```

### Step 3.2: 烟测

- [ ] Run:
```bash
cd /Users/prayer/yiju/backend && python3 -c "from orchestration.container_orchestrator import _apply_plan_critique_batch" 2>&1 | head -5
```
Expected: 无 ImportError(函数是 method 不可单独 import 也无所谓; 若提示 `cannot import name`,改成 `from orchestration import container_orchestrator; print('ok')`)

### Step 3.3: Commit

- [ ] Run:
```bash
cd /Users/prayer/yiju/backend && \
  git add orchestration/container_orchestrator.py && \
  git commit -m "fix(plan-critique): log traceback in v131 batch catch-all

1ed6bfa7 R3 12 条 'list' object has no attribute 'get' 被 catch-all
吞栈,无法定位真正出错的 .get() 位置. 加 traceback.format_exc(),
保留 warning 语义不破坏 dispatch."
```

---

## Task 4: Bundle taskboard 405 fix 进新 bundle 确认

**纯调查任务,无代码改动**(若发现 bundle 真没带 fix 才走代码修)

### Step 4.1: 找 round 797 taskboard 405 修复 commit

- [ ] Run:
```bash
cd /Users/prayer/yiju/backend && git log --oneline --all -- orchestration/manager_mcp/a2a_client.py tests/test_plan_critique_a2a.py | head -20
```
记录最关键 commit hash (注释里提 "round 797" 的那个或最近的 a2a_client 改动)

### Step 4.2: 看 bundle 打包脚本

- [ ] Read `/Users/prayer/yiju/backend/deploy/orchestrator/push_code.sh`

```bash
cat /Users/prayer/yiju/backend/deploy/orchestrator/push_code.sh
```

确认 tar 命令的源头(是 `git archive HEAD` / `tar` 当前 working tree / 固定 tag)

### Step 4.3: 确认 bundle 自动带 fix

判断逻辑:
- 若 push_code.sh 用 `git archive HEAD` 或 `tar` working tree → fix 必带,无需改动
- 若用某 tag `v_xxx` → 看 tag 是否在 fix commit 之后,**不在则需要 push 新 tag 或换 ref**

### Step 4.4: 拉最新 bundle 验证(可选,如担心 push_code 行为)

- [ ] Run:
```bash
aliyun oss ls oss://pro-hive/code-bundles/ --endpoint oss-cn-hangzhou.aliyuncs.com | tail -5
```
找最新一份 bundle,下载并 grep:
```bash
LATEST=$(aliyun oss ls oss://pro-hive/code-bundles/ --endpoint oss-cn-hangzhou.aliyuncs.com | grep orchestrator | tail -1 | awk '{print $NF}')
aliyun oss cp "$LATEST" /tmp/bundle.tar.gz --endpoint oss-cn-hangzhou.aliyuncs.com
mkdir -p /tmp/bundle && tar -xzf /tmp/bundle.tar.gz -C /tmp/bundle
grep -rn "/taskboard/tasks/" /tmp/bundle 2>/dev/null | grep -v ".pyc" | head -10
```
Expected: 应该只有 POST 调用,无 GET 单 task path (确认 405 bug 已修)

### Step 4.5: 记录结果

- [ ] 若 push_code.sh 自动带 + bundle 已含 fix → 在 plan 备注完成,无 commit
- [ ] 若 bundle 没带 fix → 创建后续小修任务 (`fix(deploy): push_code.sh ref aliyun branch HEAD`),本 task 跳过 implement,后续单独处理

---

## Task 5: Monitor 脚本动态 agent + 识别 keepalive

**Files:**
- Modify: `/Users/prayer/yiju/.claude/skills/monitor/scripts/eci-monitor.sh:681` (动态 agent)
- Modify: 同文件 delivery check 段 (识别 keepalive)

### Step 5.1: 找 sidecar agent 列表 hardcoded 位置

- [ ] Run:
```bash
grep -n 'for name in ("agent-0"' /Users/prayer/yiju/.claude/skills/monitor/scripts/eci-monitor.sh
```
Expected: L681 命中

### Step 5.2: 改动态 agent 列表

- [ ] 把 L681:
```python
    for name in ("agent-0", "agent-1", "agent-2"):
```

改为(放在 try block 顶端, 在第一个 subprocess.run 之前):

```python
    # B+ T5: 动态拿 agent 容器列表,a2400b75 只有 agent-0/1,
    # 1ed6bfa7 有 agent-0/1/2/3. hardcoded "agent-2" 在前者会
    # 显示 (error),在后者漏 agent-3.
    try:
        _cg = subprocess.run(
            ["aliyun", "eci", "DescribeContainerGroups",
             "--RegionId", "cn-hangzhou",
             "--ContainerGroupIds", json.dumps([cid])],
            capture_output=True, text=True, timeout=30,
        )
        _cg_data = json.loads(_cg.stdout)
        agent_names = sorted([
            c["Name"]
            for c in _cg_data["ContainerGroups"][0]["Containers"]
            if c["Name"].startswith("agent-")
        ])
    except Exception:
        agent_names = ["agent-0", "agent-1", "agent-2"]

    for name in agent_names:
```

### Step 5.3: 找 delivery check 段

- [ ] Run:
```bash
grep -n 'round still running\|delivery not ready' /Users/prayer/yiju/.claude/skills/monitor/scripts/eci-monitor.sh
```
Expected: 命中 `[6/6] Final delivery check` 段

### Step 5.4: 改 delivery check (识别 keepalive)

- [ ] 把 "round still running — delivery not ready" 的判定段(read once 找到上下文)替换为:

```bash
# B+ T5: 检测 final_result.json 已上传 — 容器进 PreviewKeepAlive
# 不是 stuck,标记完成
final_oss="oss://pro-hive/deliveries/${tenant_id}/${project_id}/${round_id}/final_result.json"
if aliyun oss stat "$final_oss" --endpoint oss-cn-hangzhou.aliyuncs.com >/dev/null 2>&1; then
    echo "  ✅ Round COMPLETED — final_result.json uploaded (container in PreviewKeepAlive, not stuck)"
    aliyun oss cp "$final_oss" /tmp/${round_id}_final.json --endpoint oss-cn-hangzhou.aliyuncs.com >/dev/null 2>&1
    if [ -f /tmp/${round_id}_final.json ]; then
        python3 -c "
import json
try:
    d = json.load(open('/tmp/${round_id}_final.json'))
    s = d.get('acceptance_score', d.get('score', '?'))
    st = d.get('status', '?')
    print(f'  final_score={s}  status={st}')
except Exception as e:
    print(f'  (parse err: {e})')
"
    fi
else
    echo "  round still running — delivery not ready"
fi
```

注意 `tenant_id` / `project_id` / `round_id` 需要在前面段已经定义(从 ECI tag 拿). 若 shell variable 名不同, 改成实际名 (上文 ECI section 应能找到, 一般 `--Tag.1.Value <round_id>`).

### Step 5.5: 烟测 monitor 脚本

- [ ] 用已完成的 7307377b 测试 keepalive 识别:
```bash
bash /Users/prayer/yiju/.claude/skills/monitor/scripts/eci-monitor.sh round 7307377b-8847-48ca-9d58-365ea6a6aeb1 2>&1 | tail -15
```
Expected: 末尾显示 `Round COMPLETED — final_result.json uploaded` + final_score=0.82

- [ ] 用 1ed6bfa7(4 agent) 测试动态 sidecar:
```bash
bash /Users/prayer/yiju/.claude/skills/monitor/scripts/eci-monitor.sh round 1ed6bfa7-84bb-4619-8446-adc22da71324 2>&1 | grep -E "^---.*agent-" | head -10
```
Expected: 列出 agent-0/1/2/3 (而非 agent-0/1/2 + (error))

### Step 5.6: Commit

- [ ] Run:
```bash
cd /Users/prayer/yiju/.claude/skills/monitor && \
  git add scripts/eci-monitor.sh 2>/dev/null || true
# 注:若 .claude 不在 git 里,跳过 commit,直接保存
echo "monitor script saved locally"
```

(若 `.claude/skills/monitor/` 不在任何 git 仓库,改动直接生效无需 commit;若在某仓库内 commit 即可)

---

## Task 6: Regression hint glob fallback

**Files:**
- Modify: `backend/orchestration/container_orchestrator.py:8308-8350`
- Test: `backend/tests/test_regression_glob_fallback.py` (新增)

### Step 6.1: 写失败测试

- [ ] Create `backend/tests/test_regression_glob_fallback.py`:

```python
"""Test B+ T6: regression revert falls back to glob match when
git grep finds no tracked files in best.

Background: 7307377b R3 实证 — regression 检测到 req-3409.c /
req-3411.c 出现新失败, 但 git grep -l <hint> best 找不到任何
tracked file → 日志 'Hints extracted but no matching tracked
files in best for N regressed reqs' → 无法回滚, R3 引入回归.

Fix: hint 没找到 tracked file 时, 用 req 的 files_hint glob
模式做 fallback 匹配 (只在原逻辑 empty 时触发, 不替换).
"""
import os
import tempfile
import pytest


def test_glob_match_files_hint():
    """files_hint 命中: 返回相对路径列表."""
    from orchestration.container_orchestrator import _glob_match_in_workspace

    with tempfile.TemporaryDirectory() as wd:
        os.makedirs(os.path.join(wd, "frontend", "src", "pages"))
        open(os.path.join(wd, "frontend", "src", "pages", "Product.tsx"), "w").close()
        open(os.path.join(wd, "frontend", "src", "pages", "ProductDetail.tsx"), "w").close()
        open(os.path.join(wd, "README.md"), "w").close()

        result = _glob_match_in_workspace(
            wd, ["frontend/src/pages/Product*.tsx"], set(),
        )
        assert sorted(result) == [
            "frontend/src/pages/Product.tsx",
            "frontend/src/pages/ProductDetail.tsx",
        ]


def test_glob_empty_when_no_match():
    """无匹配: 返回空列表 (不抛)."""
    from orchestration.container_orchestrator import _glob_match_in_workspace

    with tempfile.TemporaryDirectory() as wd:
        result = _glob_match_in_workspace(
            wd, ["**/*.nonexistent"], set(),
        )
        assert result == []


def test_glob_rejects_path_traversal():
    """安全: ../ 模式必须被拒, 不能跳出 workspace."""
    from orchestration.container_orchestrator import _glob_match_in_workspace

    with tempfile.TemporaryDirectory() as wd:
        # 创建 wd 之外的文件, 验证 .. 跳不出去
        result = _glob_match_in_workspace(
            wd, ["../../etc/*"], set(),
        )
        assert result == []


def test_glob_nonexistent_workspace():
    """wd 不存在: 不崩, 返回空."""
    from orchestration.container_orchestrator import _glob_match_in_workspace

    result = _glob_match_in_workspace(
        "/nonexistent/path", ["**/*.py"], set(),
    )
    assert result == []
```

### Step 6.2: 跑测试看它失败

- [ ] Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/test_regression_glob_fallback.py -v
```
Expected: 4 FAIL with `ImportError: cannot import name '_glob_match_in_workspace'`

### Step 6.3: 加 `_glob_match_in_workspace` helper

- [ ] 在 `backend/orchestration/container_orchestrator.py` 的 `_revert_files_for_regressed_reqs` 方法之前 (L8228 之前) 加 module-level helper:

```python
def _glob_match_in_workspace(
    workspace_dir: str,
    files_glob: list[str],
    tags: set[str],
) -> list[str]:
    """B+ T6: glob match within workspace for regression fallback.

    Used when git grep finds no tracked files in ``best`` for the
    regression hints — fall back to file pattern matching on the
    current workspace (relative paths returned).

    Args:
        workspace_dir: Absolute path to workspace root.
        files_glob: Glob patterns like ``['frontend/src/pages/Product*.tsx']``.
        tags: Reserved for future use (semantic tag hints), currently unused
              to avoid false positives — see spec design tradeoffs.

    Returns:
        Sorted list of relative paths (relative to ``workspace_dir``).
        Empty if no match, workspace missing, or all patterns rejected.
    """
    import glob as _glob
    if not workspace_dir or not os.path.isdir(workspace_dir):
        return []
    matches: set[str] = set()
    for pattern in files_glob or []:
        # Security: reject path traversal — pattern must not escape
        # workspace_dir even via .. or absolute paths.
        if ".." in pattern or pattern.startswith("/"):
            continue
        full_pattern = os.path.join(workspace_dir, pattern)
        for p in _glob.glob(full_pattern, recursive=True):
            try:
                rel = os.path.relpath(p, workspace_dir)
            except ValueError:
                continue
            if rel.startswith(".."):
                continue
            if os.path.isfile(p):
                matches.add(rel)
    return sorted(matches)
```

### Step 6.4: 跑 helper 测试通过

- [ ] Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/test_regression_glob_fallback.py -v
```
Expected: 4 passed

### Step 6.5: 在 regression revert 里 wire fallback

- [ ] 找到 `_revert_files_for_regressed_reqs` (L8228) 的 `candidate_files` 收集后段 — L8327 之前 (`for fpath in candidate_files` 之前). 把:

```python
            # For each hint, find matching tracked files in `best`,
            # then revert them.
            candidate_files: set[str] = set()
            for hint in hints:
                try:
                    # Search tracked files in `best` ref for hint text.
                    res = subprocess.run(
                        ["git", "grep", "-l", hint, "best"],
                        cwd=clone_dir, capture_output=True,
                        text=True, timeout=15,
                    )
                    for line in res.stdout.splitlines():
                        # Format: "best:path/to/file"
                        if ":" in line:
                            fpath = line.split(":", 1)[1]
                            if fpath:
                                candidate_files.add(fpath)
                except Exception:
                    continue

            for fpath in candidate_files:
```

改为(在 `for fpath in candidate_files` 之前加 fallback 段):

```python
            # For each hint, find matching tracked files in `best`,
            # then revert them.
            candidate_files: set[str] = set()
            for hint in hints:
                try:
                    # Search tracked files in `best` ref for hint text.
                    res = subprocess.run(
                        ["git", "grep", "-l", hint, "best"],
                        cwd=clone_dir, capture_output=True,
                        text=True, timeout=15,
                    )
                    for line in res.stdout.splitlines():
                        # Format: "best:path/to/file"
                        if ":" in line:
                            fpath = line.split(":", 1)[1]
                            if fpath:
                                candidate_files.add(fpath)
                except Exception:
                    continue

            # B+ T6: glob fallback when git grep produced nothing.
            # 7307377b 实证 R3 — hints 提取出来了但 best ref 里
            # git grep 找不到匹配 (内容改写过). 用 req 的 files_hint
            # 做 file glob 匹配兜底. 只 fallback 不替换, 假阳风险有限.
            if not candidate_files:
                files_glob_hints: list[str] = []
                for rid in regressed_reqs:
                    prev = prev_per_req.get(rid)
                    if isinstance(prev, dict):
                        fh = prev.get("files_hint") or []
                        if isinstance(fh, list):
                            files_glob_hints.extend(
                                str(p) for p in fh if isinstance(p, str)
                            )
                if files_glob_hints:
                    glob_matches = _glob_match_in_workspace(
                        clone_dir, files_glob_hints, set(),
                    )
                    if glob_matches:
                        candidate_files.update(glob_matches)
                        logger.info(
                            "[Regression] %s glob fallback found "
                            "%d file(s) via files_hint",
                            aid, len(glob_matches),
                        )

            for fpath in candidate_files:
```

### Step 6.6: 跑全部相关测试

- [ ] Run:
```bash
cd /Users/prayer/yiju/backend && \
  pytest tests/test_regression_glob_fallback.py tests/regression_revert_test.py tests/v116_regression_calibration_test.py -v 2>&1 | tail -30
```
Expected: 4 new + 已有 regression 测试都通过 (若已有测试断言 "no matching tracked files" log,需要更新断言条件)

### Step 6.7: Commit

- [ ] Run:
```bash
cd /Users/prayer/yiju/backend && \
  git add orchestration/container_orchestrator.py \
          tests/test_regression_glob_fallback.py && \
  git commit -m "fix(regression): glob fallback when git grep finds no tracked files

7307377b R3 实证 — hints 提取出来但 best ref 里 git grep 找不到
匹配 (内容改写过), 导致 'no matching tracked files' 无法回滚.
加 files_hint glob 兜底, 只 fallback 不替换原逻辑."
```

---

## Task 7: Abort a2400b75 ECI (Ops)

**纯 ops, 无代码改动**

### Step 7.1: 确认容器还在 + 状态

- [ ] Run:
```bash
aliyun eci DescribeContainerGroups --RegionId cn-hangzhou --ContainerGroupIds '["eci-bp1d21tqp3lofj4sokfz"]' 2>&1 | python3 -c "
import json, sys
d = json.load(sys.stdin)
cg = d['ContainerGroups'][0]
print('Status:', cg['Status'])
print('Created:', cg['CreationTime'])
"
```
Expected: `Status: Running` (确认还在烧)

### Step 7.2: 确认 final_result.json 已落

- [ ] Run:
```bash
aliyun oss stat oss://pro-hive/deliveries/1fda7989-929f-4f05-9785-b55d939a4423/633/a2400b75-f391-4f94-a018-dbfd4d3fffa2/final_result.json --endpoint oss-cn-hangzhou.aliyuncs.com 2>&1 | head -3
```
Expected: 显示 LastModifiedTime + Size (≥ 100 bytes). 若不存在, 暂停此 task 等数据落地后再做 (尽管 subagent 报告已确认 17:48 上传).

### Step 7.3: 删除 ECI

- [ ] Run:
```bash
aliyun eci DeleteContainerGroup --RegionId cn-hangzhou --ContainerGroupId eci-bp1d21tqp3lofj4sokfz
```
Expected: `{"RequestId": "...", "ContainerGroupId": "eci-bp1d21tqp3lofj4sokfz"}` 或类似的成功响应

### Step 7.4: 验证已删

- [ ] Run:
```bash
bash /Users/prayer/yiju/.claude/skills/monitor/scripts/eci-monitor.sh list 2>&1 | grep bp1d21tqp3lofj4sokfz
```
Expected: 无输出 (容器从 Running 列表消失)

---

## Final Smoke Test (在 Task 1-3, 5-7 都完成后)

### Step F.1: 跑完整 acceptance 测试套

- [ ] Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/ -k "acceptance or roundtable or reverify or regression or thinking or v131" -v 2>&1 | tail -30
```
Expected: 全 PASS

### Step F.2: 烟测 monitor 脚本对 7307377b + 1ed6bfa7

- [ ] Run:
```bash
bash /Users/prayer/yiju/.claude/skills/monitor/scripts/eci-monitor.sh round 7307377b-8847-48ca-9d58-365ea6a6aeb1 2>&1 | grep -E "agent-|✅|round still" | head -10
```
Expected: 显示动态 agent 列表 + ✅ COMPLETED 标记

### Step F.3: Bundle 验证 (如果 Task 4 调查发现需要)

若 Task 4 步骤 4.3 发现 bundle 没自动带 fix, 在这里 trigger 新 bundle push:

```bash
bash /Users/prayer/yiju/backend/deploy/orchestrator/push_code.sh
```

### Step F.4: 不 trigger prod

按 memory `feedback_staging_only_no_auto_prod`: 本 plan 只到 staging 验证. **不**自动 merge aliyun → main / 重启 prod / workflow_dispatch. 用户说"可以合 prod"才做下一步.

---

## Spec Coverage Check

| Spec 项 | Plan Task |
|---|---|
| #1 Framework `_acceptance.py:2236-2267` 删 touched 全 reverify | Task 1 |
| #2a `claude_runner.py:732` main loop thinking | Task 2 Step 2.6 |
| #2b `claude_runner.py:368-382` 静态 parser thinking | Task 2 Step 2.3 |
| #2c `executor.py:1626-1652` A2A relay thinking | Task 2 Step 2.8 |
| #3 v131 traceback `container_orchestrator.py:7357-7363` | Task 3 |
| #4 taskboard 405 fix 进新 bundle | Task 4 (调查) |
| #5a monitor 动态 agent `eci-monitor.sh:681` | Task 5 Step 5.2 |
| #5b monitor 识别 keepalive | Task 5 Step 5.4 |
| #6 Regression `container_orchestrator.py:8308-8350` glob fallback | Task 6 |
| #7 abort a2400b75 ECI | Task 7 |
| 单测 `test_roundtable_reverify` | Task 1.1 |
| 单测 `test_regression_glob_fallback` | Task 6.1 |
| 单测 `test_claude_runner_thinking` | Task 2.1 |
| 已存在 `test_plan_critique_a2a.py` round 797 fix | Task 4 验证 |

所有 spec 项均有对应 task。
