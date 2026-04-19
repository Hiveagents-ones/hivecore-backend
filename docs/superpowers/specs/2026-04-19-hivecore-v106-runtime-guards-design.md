# HiveCore v106 — Runtime Guards & Observability Design

**日期**: 2026-04-19
**主题**: 让约束在 runtime 兜底 — plan 层指令被 agent 绕过时，仍能 fail-fast

## v105 smoke 实证（证据）

| 证据 | 影响 | v105 是否已覆盖 |
|-----|------|-----------------|
| 前端直接 `nohup npx vite` 绕过 `svc-start` | v105 T1 `[svc] FAIL` 0 次触发 | ❌ helper 层约束失效 |
| Vite `strictPort=false` → 5173 占用自动漂到 5186 | services.json 合同失信 | ❌ 未覆盖 |
| 后端 `task-backend-006` circuit breaker 救场但失败 | agent 盲重复无诊断 | 部分（只 1 次 retry） |
| Supervisor hint 为 fire-and-forget | agent 忽略端口告警 | ❌ 非阻塞 |
| UX `tool_error` 与 `real_blocker` 未区分 | Playwright 崩溃也 clamp 0.40 | ❌ 未区分 |
| action_items 跨轮次变化无可视化 | 诊断全靠 grep log | ❌ 无 dashboard |

## Scope

### T1 · Service-start 合规性全链路（P0）

**问题**：agent 绕过 svc-start 直接 bash 启动长驻服务，v105 T1 无效。

**三层兜底**：
- **1a**. Claude Code `PreToolUse` hook 拦截 `nohup/npx vite/uvicorn/spring-boot:run/node server` 等模式，未用 svc-start 则拒绝
- **1b**. agent scaffold 模板中硬编码 `strictPort: true`（Vite），`server.port fallback=false`（Express/FastAPI）
- **1c**. Supervisor hint 从 fire-and-forget 升级为 **task queue 前置注入**：端口缺失 >2 min → 在 agent 下一个 task 前插入"把服务迁回 $MY_SERVICE_PORT" task

**工作点**：
- `deploy/orchestrator/agent-config/hooks/pretool-service-guard.sh`（新）
- `deploy/orchestrator/agent-config/CLAUDE.md`（更新 strictPort 硬性要求）
- `backend/orchestration/container_orchestrator.py`（Supervisor `_push` → task inject）

### T2 · Circuit breaker 反思引导升级（P1）

**问题**：循环熔断触发后 agent 重试仍盲目，因为 prompt 只说"别循环"，没引导"先读服务日志"。

**修法**：检测 `repeated Nx: curl/http ...` 模式时，反思 prompt 注入"先执行 `svc-logs <name> stderr 50` 读服务最新错误再决定下一步"。

**工作点**：`backend/orchestration/container_orchestrator.py` circuit breaker reflective prompt 构造点。

### T3 · API payload-shape 运行时校验（P1）

**问题**：agent 写的 handler 常无 schema validate，PreCheck 拿到的是 500 而非 field-level 错误 → action_items 路由不准（fall back to fullstack）。

**修法**：scaffold prompt + example 要求每个 handler 入参用 pydantic/zod validate，fail 返回 400 with field list。

**工作点**：`deploy/orchestrator/agent-config/CLAUDE.md` + backend/frontend scaffold 模板 snippet。

### T4 · Validator reliability（P2）

**问题**：UX 分数 clamp 机制不区分"工具失败"和"真实阻塞"。Playwright chromium 崩溃 → `UX=0%` 但其实是验证器失灵。

**三子项**：
- **4a**. `_acceptance.py:_ux_has_blocking_issues` 增加 `tool_error` 标签分支，不 clamp 0.40
- **4b**. Chromium 容器启动时预热（warm up headless instance）
- **4c**. MCP PostToolUse hook 改为结构化 JSON 输出（不靠 regex）

### T5 · Observability dashboard MVP（P2）

**问题**：每轮诊断全靠翻 ECI log + grep。并发 3+ round 时信号爆炸。

**MVP scope**：
- 前端页面 `/admin/rounds/:id/metrics`
- 两个图：
  - **Score 组件拆解**（ux/api/req + overall + cap 标记）
  - **Action items 分类走势**（fullstack vs backend/frontend/contract 随轮次）
- 后端 API 复用现有 round + acceptance detail

## 非目标 / 延期

- A2 业务知识（RAG）→ v107+
- A3 Contract codegen → v107+
- T4 全部做完可能需 2 轮 — 本轮做 4a（最关键），4b/4c v107

## 验证指标

- v106 smoke 观察：
  - `[svc] FAIL` ≥1 次（T1a 起作用）
  - `circuit breaker + svc-logs hint` 出现（T2）
  - `tool_error clamped? no` 日志出现 UX 不再硬 0.40（T4a）
  - 前端 `/admin/rounds/:id/metrics` 可访问（T5）
