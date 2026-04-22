# HiveCore v117 Root-Cause Fixes Design

**Date**: 2026-04-22
**Status**: Draft → Under review
**Predecessors**: v114 / v115 / v116 (3 smoke rounds on project 335, 3 distinct silent-hang deaths)

## Goal

根治 v114/v115/v116 三轮 smoke 暴露的 3 个深层根因（不是补丁、不是 watchdog）：
1. Acceptance 阶段 event loop 被同步 I/O 阻塞 → 2h+ silent hang
2. Agent sidecar OOM restart 后 in-memory `AgentTaskBoard` 状态丢失 → orchestrator reconnect 成功但拿到空 board → Claude Code 空转 24min
3. `per_req=0` 三版连败 — 非 sub-id 根治未覆盖 passed items + synthesize 被覆盖

**非目标**：
- ❌ Event-loop watchdog / 外部 SIGTERM 机制（补丁而非根治，用户明确拒绝）
- ❌ A2A SDK 替换 `InMemoryTaskStore`（架构重构，1-2 周，本 spec 只做应用层落盘）
- ❌ Acceptance 重构为事件驱动状态机（2+ 周）

## Scope

### Group A: Acceptance 阻塞根治 (3 项)

#### A1. `_make_workspace_readonly` 同步 I/O 改异步

**问题机制**:
- `orchestration/_acceptance.py:1272` `_make_workspace_readonly` 是同步 `os.walk + os.chmod`
- 直接跑在 asyncio 主 loop 上；若 agent 误把 `/workspace` 根路径 chmod 导致 walk 蔓延，会吞 event loop 几十分钟
- heartbeat watchdog 的 `asyncio.sleep(30)` 无法调度 → log 完全静默

**v115 R3 证据**:
- last log `Acceptance prep: reusing cached summary` (`:2282`)
- 下一行本该是 `Workspace set to read-only` (`:1325`) 但没打印出来
- 2h20m 完全静默

**修复**:
- 包 `await asyncio.to_thread(self._make_workspace_readonly, ...)`
- 加日志 `logger.info("Workspace readonly start: root=%s", root)` 进入前打印；完成后已有 `:1325` 日志
- 外层 `_run_prep_phase` 不需改

**测试**:
- unit test: 给 `_make_workspace_readonly` 传临时目录，断言其走 `asyncio.to_thread`（用 mock）
- regression test: 给一个大目录 (1000+ 文件)，断言 event loop 未被阻塞（`asyncio.sleep(0.01)` 在 walk 期间能调度）

#### A2. ClaudeRunner stderr PIPE 加 drain task

**问题机制**:
- `deploy/agent/claude_runner.py:551` subprocess stderr=PIPE 但**从未 read**
- 若 Claude CLI 往 stderr 写够 64KB，内核 pipe buffer 满 → CLI `write()` 阻塞
- CLI 永久卡死不再往 stdout 写 → orchestrator 看到的只是 "subprocess alive but silent"

**修复**:
- 在 `_run_claude_subprocess` 创建 subprocess 后，紧跟 `create_subprocess_exec` 后加:
  ```python
  stderr_task = asyncio.create_task(self._drain_stderr(proc.stderr))
  ```
- 实现 `_drain_stderr`: 读 stderr chunk 并 `logger.debug("claude-stderr: %s", line)`（降级到 debug 避免 log 洪流）
- 子进程结束后 `await stderr_task` 让它自然退出

**测试**:
- unit test: mock subprocess stderr 写 100KB，断言 `_drain_stderr` 消费掉
- 断言 heartbeat 仍按 120s 输出（证明 event loop 未被 pipe 阻塞）

#### A3. `_run_validation_phase` 硬 wall-clock 20min

**问题机制**:
- Acceptance LLM 调用（`_score_via_tool_call`）本身有 `asyncio.wait_for(timeout=60s)`
- 但外层 `_run_validation_phase` (`_acceptance.py:1556`) 调 3 个 ClaudeRunner subprocess (code/api/ux validation) **并行**，没有 wall-clock 封顶
- 若 A1/A2 修不干净，某个 validation subprocess 又卡死，orch 仍会等

**修复**:
- 包 `await asyncio.wait_for(self._run_validation_phase(...), timeout=1200)`
- TimeoutError 处理: 记录 `logger.warning("[v117-A3] Validation phase timeout 20min, marking partial")`
- fallback: 用已完成的 validation 结果继续 acceptance，缺失的 sub-phase 标记为 `skipped` 传入 scoring_prompt（让 LLM 知道 "UX 验证超时，仅基于代码/API 打分"）

**不与 feedback_no_llm_timeout 冲突**: 那条规则针对 consensus/plan/R5.5（短调用，fallback 破坏结构）；acceptance validation 20min 超时只是一轮重试，不破坏 round 语义。

**测试**:
- unit test: mock `_run_validation_phase` 里其中一个 subprocess `await asyncio.sleep(1300)`，断言 20min timeout 触发
- 断言 timeout 后 acceptance_report 仍生成（含 `partial_validation` 标记）

### Group B: Sidecar 状态持久化 (3 项)

#### B1. AgentTaskBoard 磁盘落盘

**问题机制**:
- `deploy/agent/agent_server/main.py:195` `AgentTaskBoard()` 是进程内存状态
- sidecar OOM (exit=137) 被 OnFailure 策略 restart → 新进程 board 空
- orchestrator reconnect 拿到空 agent-card 但以为订阅还在

**v116 R2 证据**:
- 02:49:52 后端 Streaming disconnected (×2: "1 results so far" "0 results so far")
- 02:50:02 reconnect GET agent-card 200 OK
- 之后 0 log 24min

**修复**:
- `AgentTaskBoard` 每次 task 变动时 `_persist()` 写 `/workspace/shared/agent_boards/<role>.json`（atomic rename）
- `AgentTaskBoard.__init__` 检测 `<role>.json` 存在则加载恢复
- `role` 从环境变量 `AGENT_ROLE` 读取（已有 convention）
- 路径 `/workspace/shared/` 是 orchestrator+sidecar 共挂卷，已 bind mount

**替代方案考虑**:
- SQLite: overkill，board 规模 <100 tasks
- Redis: 引入额外依赖，ECI 里没有
- JSON: 选定，atomic rename 保证一致性

**测试**:
- unit test: 创建 board → 加 5 tasks → _persist → 新 board 从 json 恢复 → 断言 5 tasks 全在
- e2e test: 启动 sidecar → push tasks → kill -9 sidecar → systemd restart → 新进程 tasks 恢复

#### B2. Orchestrator reconnect 重推 pending tasks

**问题机制**:
- 即便 B1 保留了 board state，仍有竞态: sidecar crash 时正在写磁盘不完整
- orchestrator 持有 pending task 列表（它 push 过但没收到 success event），reconnect 后应幂等重推

**修复**:
- `orchestration/container_orchestrator.py:2377` 的 reconnect 恢复逻辑扩展:
  ```python
  # v117-B2: reconnect after streaming disconnect
  pending = self._get_pending_tasks_for_agent(agent_role)
  if pending:
      self.push_tasks_to_agent(agent_url, pending)  # 幂等（task_id 相同则 upsert）
      logger.info("[v117-B2] reconnect: re-pushed %d pending tasks to %s", len(pending), agent_role)
  ```
- `push_tasks_to_agent` 原语已是 upsert 语义（board.add_task 检测 task_id 重复就 update）
- `_get_pending_tasks_for_agent`: 从 orchestrator 的 `_task_dispatch_cache` (v115-2a 已建) + board.tasks diff 算出

**测试**:
- unit test: orchestrator push 10 tasks → 模拟 sidecar restart (清 board) → reconnect → 断言 10 tasks 重新 push
- 断言 task_id 相同时不重复（upsert）

#### B3. A2A messageId 稳定化

**问题机制**:
- `container_orchestrator.py:2355` `messageId=str(uuid.uuid4())` — 每次 reconnect 都换 messageId
- A2A SDK server 端可能以 messageId 作为 subscription key；换了 id 相当于新订阅，旧 stream buffer 的消息永远拿不到

**修复**:
- `messageId = f"{execution_round_id}:{agent_role}"` (稳定)
- 服务端语义: 同一 round × 同一 agent = 同一订阅
- 与 B1/B2 配合: B1 保证 server state 持久，B2 保证 orch 重推，B3 保证 server 识别同一订阅

**测试**:
- unit test: reconnect 前后的 messageId 相同
- e2e: 断开重连后能收到之前未传递的事件

### Group C: per_req=0 根治 (3 项)

#### C1. sub-id 白名单过滤 + synthesize guard

**问题机制**:
- `_acceptance.py:4563-4589` 的 `if results:` block 无条件用原始 LLM sub-id results 重建 per_requirement → 覆盖已 synthesize 好的结果
- v115-3a `_missing_required_req_fields` 只校验未 passed items (`:645 if passed: continue`) → passed 的 sub-id 漏网

**main req_id 格式（实测 OSS report 确认）**:
- `req-<数字>.<字母>`，如 `req-1553.a` / `req-1554.b`（1 个 dot）
- Sub-id 可能形态（v112-7 checkpoint feature 引入，需 plan 阶段实测）:
  - `req-1553.a.1`（2 个 dots）
  - `req-1553.a-sub1`（dash 分隔）

**修复** (`_acceptance.py:4568-4589`):
```python
# v117-C1: 白名单过滤 + synthesize guard
if results and not data.get("per_requirement_synthesized"):
    req_ids_set = set(req_ids)
    filtered_results = []
    dropped = []
    for item in results:
        rid = item.get("id", "")
        if rid in req_ids_set:
            filtered_results.append(item)
            continue
        # 尝试 canonicalize sub-id 到 main req_id
        # 具体规则由 plan 实现层根据实测 sub-id 格式定义
        # (e.g. 去除 "-sub<N>" 后缀；或去除 ".<N>" 第二级数字尾)
        main_rid = self._canonicalize_req_id(rid, req_ids_set)
        if main_rid:
            item["id"] = main_rid
            filtered_results.append(item)
        else:
            dropped.append(rid)
    if dropped:
        logger.warning("[v117-C1] Dropped %d invalid req_ids: %s", len(dropped), dropped[:5])
    # 用 filtered_results 重建 per_req
    ...
else:
    logger.info("[v117-C1] Skip rebuild: synthesize already ran")
```

**`_canonicalize_req_id` 新增 helper**:
- plan 阶段先从 log 拿几个实际 sub-id 样本（搜 `[v114-1A] per_requirement_empty_dump` 或直接加诊断 log 一次）
- 按实测格式写规则；若无法 canonicalize 返回 `None` → item 被 drop

**`_missing_required_req_fields` 改动** (`:648-654`):
- 去掉 `if passed: continue`
- 即使 passed 也校验 id 在 req_ids_set

**测试**:
- unit test: LLM 返回 mix (3 合法 req-1553.a + 2 sub-id req-1569.a-sub1) → 断言 sub-id 被过滤
- 断言 `per_requirement_synthesized=True` 时 rebuild 被跳过

#### C2. Scoring schema 加 enum 硬约束

**问题机制**:
- v115-3c prompt 禁止 sub-id 是软约束，LLM 不遵守依赖 retry
- DashScope anthropic endpoint 支持 JSON Schema `enum` 约束，可从**输出 schema 层**禁用 sub-id

**修复**:
- `orchestration/_acceptance.py` 的 `scoring_prompt` 里 `submit_requirements` tool 定义:
  ```python
  "per_requirement": {
      "type": "array",
      "items": {
          "type": "object",
          "properties": {
              "id": {
                  "type": "string",
                  "enum": req_ids,  # 硬约束：只能是 main req_id
                  "description": "Main requirement ID; sub-ids not allowed"
              },
              ...
          }
      }
  }
  ```
- DashScope 会在响应时强制 LLM 只用 enum 里的 id，从源头杜绝 sub-id

**验证 DashScope 支持**:
- DashScope anthropic endpoint 是 Claude API 兼容，tool schema 用 JSON Schema Draft 7+
- `enum` 是 JSON Schema 核心 keyword，应该支持
- 若实测不支持则 fallback 到 strong prompt constraint + C1 的 server-side 过滤作为兜底

**测试**:
- unit test: 构造 scoring_prompt，断言 tool schema 里 `enum` 字段正确填充 req_ids
- integration test: 真实 DashScope 调用，断言 LLM 返回的所有 id 都在 enum 里

#### C3. 异常诊断 `%s` → `%r + type().__name__`

**问题机制**:
- `_acceptance.py:4596` 打印 `("Per-requirement scoring failed (%s)...", req_exc)`
- `str(asyncio.CancelledError())` = `""` → log 里只看到 `()` 空括号
- **这是诊断盲区**：三版连败都不知道到底是什么异常

**修复**:
```python
logger.warning(
    "[v117-C3] Per-requirement scoring failed (%s: %r), continuing with overall score only",
    type(req_exc).__name__,
    req_exc
)
```

**测试**:
- unit test: 故意 raise `asyncio.CancelledError()` 触发此 log，断言输出含 `"CancelledError"`

## 架构变更总结

**无架构变更**。所有改动都是现有模块内修复，不新增文件（除 B1 的 agent_boards/ JSON 目录）、不改接口、不变依赖。

## File Structure

**修改的文件** (5 个):
- `orchestration/_acceptance.py` — A1, A3, C1, C2, C3 (5 项)
- `deploy/agent/claude_runner.py` — A2 (1 项)
- `deploy/agent/agent_server/main.py` — B1 (1 项)
- `deploy/agent/agent_server/task_board.py` (或等价文件) — B1 持久化逻辑
- `orchestration/container_orchestrator.py` — B2, B3 (2 项)

**新增的文件** (1 个测试文件 per group):
- `tests/v117_acceptance_blocking_test.py` — A1/A2/A3 测试
- `tests/v117_board_persistence_test.py` — B1/B2/B3 测试
- `tests/v117_per_req_sub_id_test.py` — C1/C2/C3 测试

**新增的运行时目录**（sidecar 侧）:
- `/workspace/shared/agent_boards/<role>.json` — B1 持久化

## 部署

1. 代码改完 pytest 全绿
2. build v117.0 bundle (`push_code.sh`)
3. deploy 到 aliyun orchestrator + celery-extra env 更新 CODE_BUNDLE_URL
4. 启动 project 335 新 round
5. 5min cron 轮询；重点验证:
   - R1 ~30-40min 完成且 per_req 非 0（C1/C2 生效）
   - R1→R2→R3 rounds 无 2h+ silent hang（A1/A2/A3 生效）
   - 人工 kill 后端 sidecar 模拟 OOM → orchestrator 能重推 tasks 并拿到 success (B1/B2/B3 生效)

## 验收标准

smoke round (project 335):
- [ ] R1 per_req > 0（至少 5/79 req 有独立分数）
- [ ] R1 final score 不被 cap 到 0（v113-B diagnostic cap 不误伤 v117）
- [ ] 任何 round 连续静默 ≤ 5min（watchdog 不需要，但通过 A1/A2/A3 应自然达成）
- [ ] 如果手动 `docker kill -9` 后端 sidecar 后 orchestrator 能 reconnect 并重新派发 tasks（B 组）
- [ ] R3 前达成 60%+ best score（v115 best 58%，v117 应当超过）

## 风险与回退

- **A1 `asyncio.to_thread` 若 Python 版本不支持**: 回退到 `loop.run_in_executor`（3.9+ 有 to_thread，3.7+ 有 run_in_executor）
- **B1 JSON 落盘 I/O 慢**: 每个 task 变动写一次磁盘可能影响 taskboard 吞吐；若测到瓶颈改 debounce 200ms
- **C2 enum 若 DashScope 不支持**: C1 已做 server-side 过滤兜底，C2 只是加强
- 所有改动 v116 向后兼容: 老 bundle 里没有 agent_boards/ 目录也能跑（B1 detection 按文件存在）

## 超出 v117 scope 的候选 (留给 v118+)

- Orchestrator event-loop watchdog（架构重构，等 A 组确认根治后再评估）
- AgentScope A2A SDK 替换 `InMemoryTaskStore`（从 SDK 层持久化）
- Acceptance 事件驱动状态机（彻底告别 subprocess 长 prompt）
- Frontend Vite dev mode 白屏修复（迁移 AA consensus 强制 `npm run build && serve static`）
- services.json 与 v115-1a normalize port 同步写
