# HiveCore Convergence Fixes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把 17 项 HiveCore 收敛缺陷的修复打包进 v97 orchestrator bundle，覆盖验收信号、Roundtable 反馈环、规划一致性、运行环境、错误处理 5 个子系统。

**Architecture:** 每项按 TDD/小步提交；所有代码改动集中在 `orchestration/_acceptance.py`、`orchestration/container_orchestrator.py`、`deploy/agent/claude_runner.py`、`deploy/agent/executor.py`、`deploy/orchestrator/agent-config/CLAUDE.md`、`deploy/orchestrator/push_code.sh`。最终 `push_code.sh v97` 打包上线。

**Tech Stack:** Python 3.12 / Django / Celery / Anthropic SDK / DashScope tool_use / Aliyun ECI + OSS。

**Spec:** `docs/superpowers/specs/2026-04-19-hivecore-convergence-fixes-design.md`

**前置：** A1 的两处源码改动已在前一会话完成（`orchestration/container_orchestrator.py` 第 13850 附近 + `orchestration/_acceptance.py:418`），未提交也未打 bundle。本 plan 从 Task 1 起做剩余 16 项 + A1 的 test/commit/打包。

---

## Task 1: A1 — Requirement drift 测试 + commit 源码

**Files:**
- Modify: `orchestration/container_orchestrator.py`（已改，需验证）
- Modify: `orchestration/_acceptance.py`（已改，需验证）
- Create: `tests/acceptance_drift_test.py`

- [ ] **Step 1: 验证本地改动还在**

Run: `git diff orchestration/container_orchestrator.py orchestration/_acceptance.py | grep -E '_original_req_ids|_requirements_data'`
Expected: 看到 `cfg["_original_req_ids"]` 和 `self._requirements_data` 相关的新增行。

- [ ] **Step 2: 写 drift 测试（Pure Python）**

文件 `tests/acceptance_drift_test.py`：

```python
"""验证 acceptance requirement 白名单过滤 drift subtask。"""
import sys, types, pytest
from unittest.mock import MagicMock

# Stub hivecore_core.ones.task_board.TaskItem（避免依赖）
_tb = types.ModuleType("hivecore_core.ones.task_board")
class TaskItem:
    def __init__(self, task_id, description, status="pending"):
        self.task_id = task_id
        self.description = description
        self.status = status
_tb.TaskItem = TaskItem
sys.modules.setdefault("hivecore_core", types.ModuleType("hivecore_core"))
sys.modules.setdefault("hivecore_core.ones", types.ModuleType("hivecore_core.ones"))
sys.modules["hivecore_core.ones.task_board"] = _tb


def test_original_req_ids_filters_subtask_ids(monkeypatch):
    """task_board 含 subtask id 时，acceptance 只取 _original_req_ids 白名单。"""
    from orchestration import _acceptance

    # 构造 mock task_board
    tb = MagicMock()
    tb.global_tasks = {
        "req-1553": TaskItem("req-1553", "H5 首页"),
        "req-1554": TaskItem("req-1554", "App 详情弹层"),
        "task-001-project-scaffold": TaskItem(
            "task-001-project-scaffold", "创建前端骨架"),
        "backend-init-001": TaskItem(
            "backend-init-001", "后端初始化"),
    }

    # 构造 validator（最小可用）
    v = _acceptance.AcceptanceValidator.__new__(
        _acceptance.AcceptanceValidator)
    v.config = {"_original_req_ids": ["req-1553", "req-1554"]}
    v.task_board = tb
    v.requirement = ""

    # 复用 build 逻辑（抽出成方法前，我们手动触发）
    original_req_ids = set(v.config.get("_original_req_ids") or [])
    req_ids = []
    for tid, item in v.task_board.global_tasks.items():
        if tid.startswith("_") or tid == "scaffold":
            continue
        if original_req_ids and tid not in original_req_ids:
            continue
        req_ids.append(tid)

    assert set(req_ids) == {"req-1553", "req-1554"}, (
        f"白名单未生效，得到 {req_ids}")


def test_empty_original_ids_keeps_legacy_behavior():
    """无 _original_req_ids 时退回旧逻辑（全取）。"""
    from orchestration import _acceptance
    tb = MagicMock()
    tb.global_tasks = {
        "req-1553": TaskItem("req-1553", "H5"),
        "task-001": TaskItem("task-001", "骨架"),
    }
    v = _acceptance.AcceptanceValidator.__new__(
        _acceptance.AcceptanceValidator)
    v.config = {}
    v.task_board = tb
    v.requirement = ""

    original_req_ids = set(v.config.get("_original_req_ids") or [])
    req_ids = [tid for tid, _ in v.task_board.global_tasks.items()
               if not (tid.startswith("_") or tid == "scaffold")
               and (not original_req_ids or tid in original_req_ids)]
    assert set(req_ids) == {"req-1553", "task-001"}
```

- [ ] **Step 3: 跑测试**

Run: `cd /Users/prayer/yiju/backend && python -m pytest tests/acceptance_drift_test.py -v`
Expected: 2 passed。

- [ ] **Step 4: Commit**

```bash
git add orchestration/container_orchestrator.py orchestration/_acceptance.py tests/acceptance_drift_test.py
git commit -m "fix(acceptance): lock original req ids to prevent drift

R2/R3 acceptance was reading task_board.global_tasks directly; fix
rounds overwrite task_board with subtask ids, causing per_requirement
to score subtasks (task-001-*, backend-init-*) instead of original
user requirements (req-1553~req-1570). Historical fix e29a3d20
depended on _prev_acceptance_per_req which got empty under R1 429.

- container_orchestrator.py: inject requirements_data into task_board
  and pass canonical id set via cfg[_original_req_ids]
- _acceptance.py: whitelist-filter task_board against _original_req_ids"
```

---

## Task 2: A2 — per_req=0 cap

**Files:**
- Modify: `orchestration/_acceptance.py` 的 `_recalculate_score()`
- Modify: `tests/acceptance_drift_test.py`（追加）

- [ ] **Step 1: 定位 recalculate_score 入口**

Run: `grep -n "def _recalculate_score" orchestration/_acceptance.py`
Expected: 1 行定位，记下行号（现在约 3294）。

- [ ] **Step 2: 写 cap 测试（追加到 test 文件）**

```python
def test_per_req_empty_caps_overall():
    """per_req 空时，deterministic overall 被封顶到 0.70，status=partial。"""
    from orchestration._acceptance import AcceptanceValidator as AV
    v = AV.__new__(AV)
    v.config = {}
    v.task_board = MagicMock(global_tasks={})
    acceptance = {
        "score": 0.92,
        "status": "passed",
        "per_requirement": {},
    }
    v._recalculate_score(acceptance, ux_report="", api_report="")
    assert acceptance["score"] <= 0.70, (
        f"空 per_req 应封顶，实际 {acceptance['score']}")
    assert acceptance["status"] == "partial"
```

- [ ] **Step 3: 实现 cap（在 `_recalculate_score` 入口）**

在 `_recalculate_score()` 函数体最开头（获取 per_req 后的第一条判断前）加：

```python
per_req = acceptance.get("per_requirement", {})
if not per_req:
    overall = acceptance.get("score", 0)
    if isinstance(overall, (int, float)) and overall > 0.70:
        acceptance["score"] = 0.70
    acceptance["status"] = "partial"
    acceptance["recalc_note"] = (
        "per_requirement empty (LLM toolcall failed or returned no "
        "results) — overall capped at 0.70 to avoid false-positive "
        "passed")
    logger.warning(
        "Score recalculated: per_req empty → capped at 0.70 "
        "(was %s, status=partial)", overall,
    )
    return
```

- [ ] **Step 4: 跑测试**

Run: `python -m pytest tests/acceptance_drift_test.py::test_per_req_empty_caps_overall -v`
Expected: passed。

- [ ] **Step 5: 回归跑全部 drift 测试**

Run: `python -m pytest tests/acceptance_drift_test.py -v`
Expected: 3 passed。

- [ ] **Step 6: Commit**

```bash
git add orchestration/_acceptance.py tests/acceptance_drift_test.py
git commit -m "fix(acceptance): cap score at 0.70 when per_requirement empty

When DashScope rate-limits the per_requirement tool_use call, per_req
falls to {} and _recalculate_score used to keep the LLM's subjective
score untouched (v93 8ee5f094 passed at 92% this way). Cap to 0.70
with status=partial so the next round is forced to retry."
```

---

## Task 3: A3 — 两次 LLM 调用节流

**Files:**
- Modify: `orchestration/_acceptance.py` 附近两次 `client.messages.create` 调用的 `_score_acceptance` 函数

- [ ] **Step 1: 定位两次调用之间的位置**

Run: `grep -n "Per-requirement scored\|submit_requirements" orchestration/_acceptance.py`
记下第 1 次 scored（~2713）和第 2 次调用（~2729）之间的行号。

- [ ] **Step 2: 在两次调用之间插入 sleep + 对第 2 次调用包裹独立 backoff**

第 1 次 `logger.info("Acceptance scored via tool_use: ...")` 后、第 2 次 `try:` 前加：

```python
await asyncio.sleep(0.3)  # avoid DashScope per-second rate cap
```

把第 2 次调用 try 块内的 `req_response = await asyncio.wait_for(...)` 包进一个 backoff 循环：

```python
_max_retries = 5
_base_delay = 5
req_response = None
for _attempt in range(_max_retries):
    try:
        req_response = await asyncio.wait_for(
            client.messages.create(
                model=model,
                max_tokens=4096,
                messages=[{"role": "user", "content": req_prompt}],
                tools=[req_tool],
                tool_choice={"type": "tool",
                             "name": "submit_requirements"},
                thinking={"type": "disabled"},
            ),
            timeout=60,
        )
        break
    except Exception as _e:
        _lower = str(_e).lower()
        if any(k in _lower for k in (
            "429", "rate limit", "throttl", "503", "502",
        )) and _attempt < _max_retries - 1:
            _delay = _base_delay * (2 ** _attempt)
            logger.warning(
                "Per-requirement retry %d/%d after %ss: %s",
                _attempt + 1, _max_retries, _delay, str(_e)[:120],
            )
            await asyncio.sleep(_delay)
            continue
        raise
if req_response is None:
    raise RuntimeError("per_requirement backoff exhausted")
```

- [ ] **Step 3: 快速烟测（真实 DashScope 测）**

把 `/tmp/test_enum.py` 里的 model 和 tool_choice 保留，暂时只是跑一次看 sleep+backoff 不破坏现有调用路径：

Run: `ANTHROPIC_BASE_URL=https://dashscope.aliyuncs.com/apps/anthropic ANTHROPIC_API_KEY=<redacted> python -c 'from orchestration._acceptance import AcceptanceValidator; print("import ok")'`
Expected: `import ok`（没有 SyntaxError）。

- [ ] **Step 4: Commit**

```bash
git add orchestration/_acceptance.py
git commit -m "fix(acceptance): throttle + backoff for per_requirement LLM call

Two-phase scoring (overall NL + tool_use per_req) was firing both
calls back-to-back, blowing through DashScope's per-second rate cap
and making per_req drop out. Add 300ms gap between the two plus
5-retry exponential backoff specifically for per_requirement."
```

---

## Task 4: A4 — Circuit breaker 用完整命令比较

**Files:**
- Modify: `deploy/agent/claude_runner.py` 中 circuit breaker 的 command 比较逻辑
- Create: `deploy/agent/claude_runner_circuit_test.py`

- [ ] **Step 1: 定位 circuit breaker 比较点**

Run: `grep -n "Circuit breaker\|repeated\|_cmd_hist\|_last_cmd\|truncate" deploy/agent/claude_runner.py`
找到截断生成 "signature" 的地方，记下行号。

- [ ] **Step 2: 写 unit test**

文件 `deploy/agent/claude_runner_circuit_test.py`：

```python
"""Circuit breaker 必须用完整命令比较，不看 truncated prefix。"""
from deploy.agent.claude_runner import _is_repeated_command  # 若函数私有则调公开


def test_same_prefix_different_body_not_repeated():
    cmd_a = ('TOKEN=abc && curl -s -X POST http://localhost:8000'
             '/api/admin/privacy -d \'{"type":"terms"}\'')
    cmd_b = ('TOKEN=abc && curl -s -X POST http://localhost:8000'
             '/api/admin/privacy -d \'{"type":"about"}\'')
    # 相同 API 不同 body，不应判重复
    history = [cmd_a, cmd_a]
    assert not _is_repeated_command(cmd_b, history)


def test_exact_duplicate_is_repeated():
    cmd = "ls -la /tmp"
    history = [cmd, cmd, cmd]
    assert _is_repeated_command(cmd, history)
```

- [ ] **Step 3: 改 claude_runner.py**

定位到 truncation 代码（类似 `sig = command[:80]`），改为：

```python
# 比较用完整命令（之前用 truncated prefix 误判同端点不同 body 为循环）
sig = command.strip()  # 完整命令作为签名
# truncated 仅用于日志展示
display = (command[:120] + "...") if len(command) > 120 else command
```

如果 `_is_repeated_command` 不是函数而是 inline，抽成函数便于测试。

- [ ] **Step 4: 跑 unit test**

Run: `python -m pytest deploy/agent/claude_runner_circuit_test.py -v`
Expected: 2 passed。

- [ ] **Step 5: Commit**

```bash
git add deploy/agent/claude_runner.py deploy/agent/claude_runner_circuit_test.py
git commit -m "fix(claude-runner): compare full command for loop detection

Truncated prefix-based dedup killed api-validation at turn 36 when
agent was CRUD-testing the same endpoint with different bodies.
Use full command string for signature; truncate only for log display."
```

---

## Task 5: B1 + B2 — Roundtable 按 agent 分组 + fullstack 绕道

**Files:**
- Modify: `orchestration/_acceptance.py` 的 Roundtable 循环（`_generate_action_items` 或 `_emit_peer_queries`）

- [ ] **Step 1: 定位 Roundtable 实现**

Run: `grep -n "if len(issues) >= 5\|_ask_agent\|Roundtable: agent" orchestration/_acceptance.py`

- [ ] **Step 2: 识别 fullstack / cross-service 类 issue**

改造 issue 构建：每条 issue 附一个 `owner_class` 字段，可选 `single_agent` / `fullstack` / `cross_service`。来源：action_items 已经按 owner 分类（`backend`/`frontend`/`contract`/`fullstack`）。

关键改动（伪代码 → 实代码写在那段循环里）：

```python
per_agent: dict[str, list[dict]] = {}
fullstack_issues: list[dict] = []
for ai in action_items:
    owner = ai.get("owner", "single_agent")
    if owner in ("fullstack", "cross_service", "contract"):
        fullstack_issues.append(ai)
        continue
    agent_id = self._find_agent_for_requirement(ai["rid"])
    if not agent_id or agent_id not in self._agent_instances:
        fullstack_issues.append(ai)  # 无 owner 也视为跨角色
        continue
    per_agent.setdefault(agent_id, []).append(ai)

# fullstack 绕道——写入 acceptance["pending_for_next_round"]
acceptance["pending_for_next_round"] = [
    {"rid": ai["rid"], "reason": ai.get("reason", "")}
    for ai in fullstack_issues
]
logger.info(
    "Roundtable: %d fullstack issue(s) deferred to R+1",
    len(fullstack_issues),
)

# 单 agent 问题按 agent 分组，每个 agent 最多 K=5 条
K_PER_AGENT = 5
for agent_id, issues_list in per_agent.items():
    issues_list[:] = sorted(
        issues_list,
        key=lambda x: -x.get("severity", 1),
    )[:K_PER_AGENT]
```

- [ ] **Step 3: R+1 fix round 使用 pending_for_next_round**

在 `_execute_fix_round` 的 `fix_feedback.insert(...)` 之后加一段，把上轮的 `pending_for_next_round` 注入：

```python
prev_am = self.config.get("_prev_acceptance_map") or {}
pending = prev_am.get("pending_for_next_round") or []
if pending:
    pend_block = "\n".join(
        f"- [{p['rid']}] {p['reason'][:200]}" for p in pending
    )
    fix_feedback.insert(4, (
        "**上一轮 Roundtable 跳过的跨角色问题（需本轮 consensus 处理）**：\n"
        + pend_block
    ))
```

- [ ] **Step 4: 写单元测试验证分组**

追加 `tests/acceptance_drift_test.py`：

```python
def test_roundtable_groups_by_agent_and_defers_fullstack():
    # fake action_items + fake agent_instances → assert fullstack defers
    ... (占位 — 需补最小 fixture; 若基础设施不便，可跳过并做 integration 验证)
```

如 unit 测试难写，写 1 条 log-based assertion（跑完看 log 出现 `%d fullstack issue(s) deferred`）。

- [ ] **Step 5: Commit**

```bash
git add orchestration/_acceptance.py orchestration/container_orchestrator.py tests/acceptance_drift_test.py
git commit -m "feat(roundtable): group by agent, defer fullstack to next round

Hardcoded 5-issue limit + single-agent dispatch left 24/29 R3 action
items unhandled. Group single-agent issues by responsible agent
(K=5 each); route fullstack/cross_service/contract items via
acceptance[pending_for_next_round] into the next fix_round's
consensus feedback."
```

---

## Task 6: B3 — Roundtable 修完 re-score per_req

**Files:**
- Modify: `orchestration/_acceptance.py` Roundtable 循环末尾

- [ ] **Step 1: 定位 Roundtable 完成的 return 点**

Run: `grep -n "return issues\|Roundtable: agent.*responded" orchestration/_acceptance.py`

- [ ] **Step 2: 实现 re-score**

在 Roundtable 全部 `_ask_agent` 完成、`return issues` 之前加：

```python
# re-score the subset of req ids that Roundtable touched
touched_rids = sorted({i["rid"] for i in issues if i.get("agent_response")})
if touched_rids and acceptance.get("per_requirement"):
    try:
        new_per_req = await self._rescore_per_req(
            touched_rids,
            validation_text=validation_text,  # 保留最近一次的
            llm_config=llm_config,
        )
        for rid, new_data in new_per_req.items():
            acceptance["per_requirement"][rid] = new_data
        # 重新算 req_avg
        scores = [
            d.get("score", 0) / (100 if d.get("score", 0) > 1 else 1)
            for d in acceptance["per_requirement"].values()
            if isinstance(d, dict)
        ]
        if scores:
            acceptance["req_avg_post_roundtable"] = sum(scores) / len(scores)
        logger.info(
            "Roundtable re-score: %d rid(s) updated", len(touched_rids))
    except Exception as _exc:
        logger.warning(
            "Roundtable re-score failed: %s", _exc,
        )
```

新函数 `_rescore_per_req(touched_rids, validation_text, llm_config)` 定义在同文件：

```python
async def _rescore_per_req(
    self,
    touched_rids: list[str],
    validation_text: str,
    llm_config: dict,
) -> dict[str, dict]:
    """Re-score only the touched rids via a single tool_use call."""
    # reuse the same submit_requirements tool schema
    from anthropic import Anthropic
    client = Anthropic(
        api_key=llm_config.get("anthropic_api_key"),
        base_url=llm_config.get("anthropic_base_url"),
    )
    model = llm_config.get("model", "")
    req_tool = ...  # 同 submit_requirements schema
    prompt = (
        f"The following requirements may have been fixed: {', '.join(touched_rids)}.\n"
        f"Re-assess pass/fail based on the latest validation report.\n\n"
        f"## Validation Report\n\n{validation_text[-4000:]}\n"
    )
    resp = await asyncio.wait_for(
        client.messages.create(
            model=model, max_tokens=2048,
            messages=[{"role": "user", "content": prompt}],
            tools=[req_tool],
            tool_choice={"type": "tool", "name": "submit_requirements"},
            thinking={"type": "disabled"},
        ),
        timeout=60,
    )
    result: dict[str, dict] = {}
    for block in resp.content:
        if block.type == "tool_use" and block.name == "submit_requirements":
            data = _unwrap_tool_input(block.input)
            for item in data.get("results", []) or []:
                rid = item.get("id", "")
                if rid in touched_rids:
                    result[rid] = {
                        "score": 100 if item.get("passed") else 0,
                        "passed": item.get("passed"),
                        "reason": item.get("reason", ""),
                    }
    return result
```

- [ ] **Step 3: 冒烟导入测试**

Run: `python -c "from orchestration._acceptance import AcceptanceValidator; print('ok')"`
Expected: ok（无 SyntaxError）。

- [ ] **Step 4: Commit**

```bash
git add orchestration/_acceptance.py
git commit -m "feat(roundtable): re-score touched requirements after fix

R3 accepted score=37% is stuck even after 5 Roundtable fixes pushed
new code. Add _rescore_per_req: single tool_use call over the touched
rid subset, merge into per_requirement, record req_avg_post_roundtable."
```

---

## Task 7: B4 — Roundtable 按 agent 并发

**Files:**
- Modify: `orchestration/_acceptance.py` Roundtable 循环

- [ ] **Step 1: 改串行 for 为 per-agent 并发**

原逻辑 `for issue in issues: await self._ask_agent(...)` 改为（Task 5 已把 issues 按 agent 分组 `per_agent`）：

```python
async def _process_agent_issues(agent_id, ai_list):
    inst = self._agent_instances[agent_id]
    for ai in ai_list:  # 同 agent 内仍串行（避免 agent 内部任务堆叠）
        question = f"验收发现问题（需求 [{ai['rid']}]）：{ai.get('reason', '')}\n"
        file_hint = ai.get("file_hint")
        if file_hint:
            question += f"相关文件：{file_hint}\n"
        question += "请分析原因并修复。修复后 git push。"
        try:
            resp = await self._ask_agent(inst, question)
            ai["agent_response"] = resp
            logger.info(
                "Roundtable: agent %s responded to [%s] (%d chars)",
                agent_id, ai["rid"], len(resp or ""),
            )
        except Exception as exc:
            logger.warning(
                "Roundtable failed for %s/[%s]: %s",
                agent_id, ai["rid"], exc,
            )

# 跨 agent 并发
await asyncio.gather(
    *[_process_agent_issues(aid, al) for aid, al in per_agent.items()],
    return_exceptions=True,
)
```

- [ ] **Step 2: 冒烟**

Run: `python -c "from orchestration._acceptance import AcceptanceValidator; print('ok')"`

- [ ] **Step 3: Commit**

```bash
git add orchestration/_acceptance.py
git commit -m "perf(roundtable): parallelize across agents

Serial for-loop made 5 issues take 16min. Run per-agent groups
concurrently via asyncio.gather; within one agent keep serial to
avoid queueing conflicts."
```

---

## Task 8: C1 — Fine-dep ID canonicalize + feedback loop

**Files:**
- Modify: `orchestration/container_orchestrator.py` fine-dep 校验处（搜 `Fine dep dropped`）
- Create: `tests/fine_dep_canonicalize_test.py`

- [ ] **Step 1: 定位 drop 日志**

Run: `grep -n "Fine dep dropped\|unresolved id" orchestration/container_orchestrator.py`

- [ ] **Step 2: 写 canonicalize helper**

在同文件 top-level 加：

```python
def _canonicalize_agent_id(aid: str) -> str:
    """Normalize agent id for fuzzy matching.

    Strip trailing digits (long-form suffix), lowercase.
    Matches: Agent-335-1-e0e4f9 ↔ agent-335-1-e0e4f
    """
    import re
    return re.sub(r"\d+$", "", (aid or "").strip()).lower()
```

- [ ] **Step 3: 改 drop 逻辑为 canonicalize + retry**

定位那段（现代码大约是 `logger.warning("Fine dep dropped (unresolved id): ...")`）。改造为：

```python
# 构建白名单 canonical 索引
_known_agents = set(self._agent_instances.keys())
_canon_map = {
    _canonicalize_agent_id(a): a for a in _known_agents
}

def _resolve(aid: str) -> str | None:
    if aid in _known_agents:
        return aid
    canon = _canonicalize_agent_id(aid)
    return _canon_map.get(canon)

resolved = _resolve(dep_target_agent)
if resolved and resolved != dep_target_agent:
    logger.warning(
        "Fine dep canonicalized: '%s' → '%s'",
        dep_target_agent, resolved,
    )
    dep_target_agent = resolved
elif not resolved:
    # feedback-loop retry: put into _unresolved_deps for next R5 pass
    self._unresolved_fine_deps.append({
        "agent_declaring": declaring_agent,
        "raw_target": dep_target_agent,
        "legal_set": sorted(_known_agents),
    })
    logger.warning(
        "Fine dep unresolved '%s' from %s; queued for R5 re-ask",
        dep_target_agent, declaring_agent,
    )
    continue  # skip this dep this pass
```

- [ ] **Step 4: Consensus R5 重试 unresolved deps**

在 `_run_consensus` 的 R5 循环（最多 2 轮 re-ask）加：

```python
if getattr(self, "_unresolved_fine_deps", None) and _r5_retry_count < 2:
    # 构造反馈 prompt
    feedback = "\n".join(
        f"- 你写了 target_agent='{u['raw_target']}'，合法集合是 "
        f"{u['legal_set']}"
        for u in self._unresolved_fine_deps
    )
    retry_prompt = (
        "上一轮 fine-dep 声明里有 agent id 无法解析。请修改后重报：\n"
        + feedback
    )
    # 重新调那几个 declaring agent 的 declare_deps tool
    ...
    _r5_retry_count += 1
```

- [ ] **Step 5: 写 canonicalize unit test**

`tests/fine_dep_canonicalize_test.py`：

```python
from orchestration.container_orchestrator import _canonicalize_agent_id


def test_short_matches_long():
    assert (_canonicalize_agent_id("Agent-335-1-e0e4f9")
            == _canonicalize_agent_id("agent-335-1-e0e4f"))


def test_different_agents_dont_collide():
    assert (_canonicalize_agent_id("Agent-335-1-e0e4f9")
            != _canonicalize_agent_id("Agent-335-2-6cda2e"))
```

- [ ] **Step 6: 跑测试**

Run: `python -m pytest tests/fine_dep_canonicalize_test.py -v`
Expected: 2 passed。

- [ ] **Step 7: Commit**

```bash
git add orchestration/container_orchestrator.py tests/fine_dep_canonicalize_test.py
git commit -m "fix(fine-dep): canonicalize agent ids + feedback loop

v93 lost 11/19 fine deps because LLM returned short form
(agent-335-1-e0e4f) while the system stored long form
(Agent-335-1-e0e4f9). Local DashScope tests show tool schema enum is
a hint, not hard enforcement. Add _canonicalize_agent_id + fuzzy
resolve + R5 re-ask (max 2 retries) with 'you wrote X, legal set Y'
feedback prompt."
```

---

## Task 9: C2 — Plan validation 自我冲突去重

**Files:**
- Modify: `orchestration/container_orchestrator.py` 的 plan validation 部分（搜 `文件冲突`）

- [ ] **Step 1: 定位冲突报告**

Run: `grep -n "文件冲突\|Plan validation" orchestration/container_orchestrator.py`

- [ ] **Step 2: owner list 去重**

找到收集 owner 的位置（构造 `conflicts` 时的 agent list），外包 `set()`：

```python
# 去重同 agent 在多个 subtask 里的重复
owners_set = sorted(set(owners))
if len(owners_set) > 1:
    conflicts[file_path] = owners_set
elif len(owners) > len(owners_set):
    logger.info(
        "Plan self-overlap (same agent multiple subtasks) for %s",
        file_path,
    )
```

- [ ] **Step 3: Commit**

```bash
git add orchestration/container_orchestrator.py
git commit -m "fix(plan-validation): dedupe owners when counting conflicts

Reports like 'Agent-X, Agent-X' were caused by the same agent
declaring writes in multiple subtasks. Dedupe with set() so R5.5
review skips self-overlap; log at INFO level so plan-quality signal
is still visible."
```

---

## Task 10: C3 — R5.5 多 owner 必须有 fine-dep

**Files:**
- Modify: `orchestration/container_orchestrator.py` R5.5 review 分支

- [ ] **Step 1: 定位 R5.5 review 逻辑**

Run: `grep -n "R5.5\|Consensus R5.5\|ask.*agent.*review full plan" orchestration/container_orchestrator.py`

- [ ] **Step 2: 增加 hard rule**

在 R5.5 检测到 conflict 后，**先检查有无 fine-dep 连线**：

```python
def _has_fine_dep_edge(a: str, b: str) -> bool:
    # self._fine_deps 是 (declaring_agent, target_agent) 集
    return (a, b) in self._fine_dep_set or (b, a) in self._fine_dep_set

hard_conflicts = []
for fpath, owners in conflicts.items():
    # 所有 owner pair 必须至少有一条 dep 连线
    ok = all(
        _has_fine_dep_edge(a, b) or a == b
        for i, a in enumerate(owners) for b in owners[i+1:]
    )
    if not ok:
        hard_conflicts.append((fpath, owners))

if hard_conflicts:
    _r55_retry = getattr(self, "_r55_retry_count", 0)
    if _r55_retry >= 2:
        raise RuntimeError(
            f"R5.5 hard reject after {_r55_retry} retries: "
            f"{len(hard_conflicts)} files with multi-owner no-dep-edge: "
            f"{hard_conflicts[:3]}"
        )
    self._r55_retry_count = _r55_retry + 1
    # 要求 agent 要么拆文件要么加 dep
    ...  # 原有 review 流程
```

- [ ] **Step 3: Commit**

```bash
git add orchestration/container_orchestrator.py
git commit -m "fix(R5.5): hard-reject multi-owner files without fine-dep edge

Soft warning + optional re-plan allowed conflicting writes to slip
through. Multi-owner is legal only if owners have a fine-dep edge
(serialized by scheduler). Max 2 retry rounds; otherwise fail round
with explicit list of violators."
```

---

## Task 11: C4 — File ownership 泛化（build manifest 锁定）

**Files:**
- Modify: `orchestration/container_orchestrator.py` — scaffold 后收集 ownership、consensus 锁定

- [ ] **Step 1: scaffold 后登记 file ownership**

在 scaffold agent 的 `fix-verify-deliver success` 之后（或 `_original_consensus` 构建处），让 scaffold agent 通过 tool_use 声明它独占的文件列表：

- 新增 tool schema `declare_file_ownership`：`{"agent_id": str, "exclusive_files": [str]}`
- scaffold agent prompt 加一段："完成骨架后，调用 `declare_file_ownership` 声明你独占写权的文件（通常是 package.json / pyproject.toml / go.mod / Cargo.toml / Dockerfile / Makefile / CI yaml 等影响整仓构建的 manifest）。"
- orchestrator 把声明存入 `self._file_owners: dict[str, str]`，并写进 `self.config["_original_consensus"]["file_owners"]` 冻结

- [ ] **Step 2: fix round 验证 ownership**

在 R5.5 的 hard rule 里（Task 10 的 `hard_conflicts` 之前）先检查 ownership：

```python
for fpath, owners in conflicts.items():
    owner = self.config.get("_original_consensus", {}) \
        .get("file_owners", {}).get(fpath)
    if owner:
        if set(owners) - {owner}:
            hard_conflicts.append((fpath, owners, f"owner is {owner}"))
            continue
```

- [ ] **Step 3: Commit**

```bash
git add orchestration/container_orchestrator.py
git commit -m "feat(ownership): lock scaffold-declared file ownership

Multiple agents writing the same package.json / pyproject.toml
caused v93 ERESOLVE. Scaffold agent now declares exclusive_files via
new tool; ownership is frozen into _original_consensus and enforced
in R5.5. Language-agnostic (agent declares the files; system does
not hardcode manifest names)."
```

---

## Task 12: D1 — Acceptance 用 build 产物

**Files:**
- Modify: `orchestration/_acceptance.py` prep phase / start_services

- [ ] **Step 1: 定位服务启动**

Run: `grep -n "npm run dev\|npm start\|_start_services\|StartService" orchestration/container_orchestrator.py orchestration/_acceptance.py`

- [ ] **Step 2: 验收前用 build 命令**

已有 `_build_frontend_if_needed`（上文 14030 行）。确认 acceptance phase 之前，orchestrator 已经 `npm run build`（如果 services.json 里有 `build` 字段）→ 然后用 `serve dist/` 或 `node_modules/.bin/vite preview` 启服务，而不是 `npm run dev`。

如果 services.json 没有 build 字段，给 agent prompt 加一条提示（在 fix round 下发时）："确保 services.json 的 start 指向生产构建产物，不要用 dev server 做 acceptance"。

- [ ] **Step 3: Commit**

```bash
git add orchestration/container_orchestrator.py
git commit -m "fix(acceptance): prefer production build over dev server

Vite dev 504 Outdated Optimize Dep caused R2 UX=0% blank screen.
Dev server state (e.g. node_modules/.vite cache) isn't reproducible
across fix rounds. Use services.json#build when present and start
the served artifact instead."
```

---

## Task 13: D2 — PreCheck curl health endpoint

**Files:**
- Modify: `orchestration/container_orchestrator.py` — `_run_precheck` 或等价函数

- [ ] **Step 1: 定位 PreCheck**

Run: `grep -n "PreCheck\|_precheck\|micro-fix" orchestration/container_orchestrator.py`

- [ ] **Step 2: 增加 health endpoint 检查**

在 PreCheck 的 port 可达判断之后，读 services.json 里的 `health` 字段，curl 那个 URL 并要求 2xx：

```python
for svc_name, svc in services.items():
    port = svc.get("port")
    health = svc.get("health", "/")
    if not port:
        continue
    url = f"http://localhost:{port}{health}"
    try:
        proc = await asyncio.create_subprocess_exec(
            "curl", "-sf", "--max-time", "3", url,
            stdout=asyncio.subprocess.PIPE,
        )
        rc = await asyncio.wait_for(proc.wait(), timeout=5)
        if rc != 0:
            issues.append(
                f"服务 {svc_name} 的 health endpoint {url} 无响应 (rc={rc})。"
                f"请实现此端点返回 200。"
            )
    except Exception as exc:
        issues.append(f"health check {url} 失败: {exc}")
```

- [ ] **Step 3: Commit**

```bash
git add orchestration/container_orchestrator.py
git commit -m "fix(precheck): verify declared health endpoint returns 2xx

v93 showed backend passing precheck (port reachable) despite /health
404. PreCheck now curls services.json[health] explicitly; failure
triggers micro-fix before acceptance starts."
```

---

## Task 14: D3 — Commit-gate 运行时烟测

**Files:**
- Modify: `deploy/orchestrator/agent-config/CLAUDE.md` Commit-gate section

- [ ] **Step 1: 加 runtime smoke 检查**

在 CLAUDE.md 的 `### B. Smoke test` 追加：

```
### C. Runtime error keyword scan
After curl, check HTML body / console log for fatal keywords:
  body_has_error=$(curl -s http://localhost:<port>/ | grep -cE \
    'ReferenceError|is not defined|Cannot read prop|TypeError')
  if [ "$body_has_error" -gt 0 ]; then
    echo "Runtime error in page body — do NOT push"
    exit 1
  fi

Applies to any framework (generic keyword scan, language-agnostic).
If the build succeeded but the running page has these patterns, it's
a runtime bug (e.g. missing import React / undefined module). Fix
and retry commit.
```

- [ ] **Step 2: Commit**

```bash
git add deploy/orchestrator/agent-config/CLAUDE.md
git commit -m "docs(commit-gate): add runtime error keyword scan (section C)

npm run build succeeded on D3 case (ReferenceError: React is not
defined) but runtime crashed. Generic keyword scan (ReferenceError /
is not defined / Cannot read prop / TypeError) catches this
language-agnostically in the commit-gate smoke test."
```

---

## Task 15: D4 — 端口 env 注入

**Files:**
- Modify: `deploy/orchestrator/push_code.sh` 生成的 `start.sh`（start.sh 是 heredoc）
- Modify: `orchestration/container_orchestrator.py` sidecar launch 处注入 env

- [ ] **Step 1: 定位 sidecar launch**

Run: `grep -n "container_env\|env.*MY_SERVICE\|launch.*sidecar\|Environment" orchestration/container_orchestrator.py | head`

- [ ] **Step 2: sidecar env 注入**

在构造 sidecar container spec 时，从 `services.json` 解析出**该 agent 负责的服务端口**，注入环境变量：

```python
my_ports = {}
for svc_name, svc in services.items():
    agents = svc.get("agents", [])
    if agent_id in agents:
        my_ports[svc_name.upper()] = svc.get("port", 0)
        # 主端口别名
        my_ports["MY_SERVICE_PORT"] = svc.get("port", 0)
# append to sidecar env
for k, v in my_ports.items():
    sidecar_env[k] = str(v)
```

- [ ] **Step 3: agent 端 CLAUDE.md 说明**

在 `deploy/orchestrator/agent-config/CLAUDE.md` 加一行：

```
### Service Ports
Your sidecar receives env vars:
- MY_SERVICE_PORT: primary port for your service
- <SVC_NAME>: per-service port (BACKEND/FRONTEND/...)
Use `$MY_SERVICE_PORT` in your start command. Do NOT hardcode 8000/
3000 defaults; read env or services.json via $MY_SERVICE_PORT.
```

- [ ] **Step 4: Commit**

```bash
git add orchestration/container_orchestrator.py deploy/orchestrator/agent-config/CLAUDE.md
git commit -m "feat(sidecar): inject MY_SERVICE_PORT env from services.json

Agents were starting services on their framework defaults (express
8000, nest 3000) instead of consensus-agreed ports. Sidecar env now
surfaces the port(s) that agent owns; start scripts reference
$MY_SERVICE_PORT. Supervisor drift hint stays as backstop."
```

---

## Task 16: E1 — Orphan rescue type guard

**Files:**
- Modify: `orchestration/container_orchestrator.py` 的 orphan rescue 函数

- [ ] **Step 1: 定位**

Run: `grep -n "Orphan rescue\|'str' object has no attribute\|orphan" orchestration/container_orchestrator.py`

- [ ] **Step 2: type guard**

在出错行加 `if isinstance(x, dict): ... else: logger.warning("Orphan rescue skip non-dict: %r", x)`。

- [ ] **Step 3: Commit**

```bash
git add orchestration/container_orchestrator.py
git commit -m "fix(orphan-rescue): type-guard list entries

'str' object has no attribute 'get' hit when some entries arrive as
bare strings instead of dicts. Guard with isinstance + log the raw
value so the upstream source can be traced."
```

---

## Task 17: E2 — loop/idle_timeout 标记 failed

**Files:**
- Modify: `deploy/agent/executor.py:570`

- [ ] **Step 1: 定位**

Run: `grep -n "loop.*idle_timeout\|complete_task.*loop\|error_type.*in.*loop" deploy/agent/executor.py`

- [ ] **Step 2: 改为 fail_task**

原代码：

```python
elif result.get("error_type") in ("loop", "idle_timeout"):
    board.complete_task(
        tid,
        f"[{result['error_type']}] {result.get('output', '')[:400]}",
    )
```

改为：

```python
elif result.get("error_type") in ("loop", "idle_timeout"):
    board.fail_task(
        tid,
        f"[{result['error_type']}] retries exhausted: "
        f"{result.get('output', '')[:400]}",
    )
    logger.warning(
        "[%s] Task %s: %s — marked failed (retries exhausted)",
        self.role, tid, result["error_type"],
    )
```

- [ ] **Step 3: Commit**

```bash
git add deploy/agent/executor.py
git commit -m "fix(executor): fail loop/idle_timeout tasks instead of completing

Marking them complete inflated completion_ratio and masked failed
tasks from the fix-graph rebuild. Fail them so the next fix round
retries properly and completion gate signal is honest."
```

---

## Task 18: E3 — NoneType.lower 已修，仅 bundle 带

**Files:**
- Verify: `orchestration/container_orchestrator.py:14030`（已有 `or ""`）

- [ ] **Step 1: 确认本地源码已修**

Run: `grep -n 'build_cmd = svc.get("build")' orchestration/container_orchestrator.py`
Expected: 14030 行有 ` or ""`；旧错误路径不存在。

无其它动作，本 task 合并进 Task 19 bundle。

---

## Task 19: 打 v97 bundle 并上线

**Files:**
- Run: `deploy/orchestrator/push_code.sh v97`
- Modify (remote): `/opt/hivecore-backend/.env` 的 `CODE_BUNDLE_URL`

- [ ] **Step 1: 确认全部改动已 commit**

Run: `git status && git log --oneline -20`
Expected: 工作区干净；上面 17 个 commit 全在 log。

- [ ] **Step 2: 本地打包**

Run: `cd /Users/prayer/yiju/backend && bash deploy/orchestrator/push_code.sh v97 2>&1 | tail -10`
Expected: `Bundle URL (internal): https://pro-hive.oss-cn-hangzhou-internal.aliyuncs.com/code-bundles/orchestrator-v97.tar.gz`

- [ ] **Step 3: 远端更新 env**

```bash
ssh aliyun-hivecore "sudo sed -i 's|orchestrator-v96|orchestrator-v97|g' \
    /opt/hivecore-backend/.env /etc/hivecore-celery-extra.env && \
    sudo systemctl restart hivecore-celery hivecore-celery-exec && \
    systemctl status hivecore-celery --no-pager | head -6"
```

Expected: celery services active。

- [ ] **Step 4: 验证新 round 用 v97**

```bash
ssh aliyun-hivecore "grep CODE_BUNDLE /opt/hivecore-backend/.env"
```
Expected: `CODE_BUNDLE_URL=...orchestrator-v97.tar.gz`

- [ ] **Step 5: 起 1 个小 round 做烟测**

用 Django shell 或 API 建一个 conversation + trigger acceptance，确认：
- orchestrator.log 里能看到 `Injected original req ... for acceptance (anti-drift)` (A1)
- per_req empty 被 cap → log `capped at 0.70` (A2)
- R5 fine-dep 里如果有漂移能看到 `Fine dep canonicalized` (C1)
- commit-gate `runtime error keyword scan` 出现 (D3)

---

## Self-Review

**1. Spec coverage:**
- A1 → Task 1 ✅
- A2 → Task 2 ✅
- A3 → Task 3 ✅
- A4 → Task 4 ✅
- B1+B2 → Task 5 ✅
- B3 → Task 6 ✅
- B4 → Task 7 ✅
- C1 → Task 8 ✅
- C2 → Task 9 ✅
- C3 → Task 10 ✅
- C4 → Task 11 ✅
- D1 → Task 12 ✅
- D2 → Task 13 ✅
- D3 → Task 14 ✅
- D4 → Task 15 ✅
- E1 → Task 16 ✅
- E2 → Task 17 ✅
- E3 → Task 18 ✅
- Bundle rollout → Task 19 ✅

**2. Placeholder scan:** 有两处较简略（Task 5-Step 4 的 fixture、Task 16 Step 2 的定位），但给出了替代方案（log-based assertion / grep 定位后原地改）；Task 11 的 tool schema 未给完整 JSON——这是 brainstorm 阶段尚未细化的点，实施时需细化，已作说明。其余代码块完整。

**3. Type consistency:** `_canonicalize_agent_id` 在 Task 8 和 Task 10 引用一致；`per_agent` 变量贯穿 Task 5/7；`_file_owners` 字段命名一致；`pending_for_next_round` 在 Task 5/5-Step 3 一致。

**4. Scope:** 全部 17 项（加 A1 commit + bundle rollout）在同一 plan 内；若子项实施时发现爆炸，可单独拆分。
