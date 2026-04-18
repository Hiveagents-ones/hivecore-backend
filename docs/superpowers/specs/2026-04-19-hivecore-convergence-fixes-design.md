# HiveCore Convergence Fixes (v97 Bundle)

**Date**: 2026-04-19
**Scope**: 17 未修问题的根因 + 修复方案，全部进 v97 bundle
**触发案例**: round `5915128b`（v96 bundle）+ 历史 round `v93`、`8ee5f094` 的复盘

## 背景

R1/R2/R3 验收分数看似正面（R1=8% → R2=70% → R3=37%），但跨轮次分数不可比：
- **A1 Requirement Drift**：验收把 fix round 的 subtask 当 requirement 验，不是原始用户需求 `req-1553`~`req-1570`
- **A2 per_req=0 不 cap**：验收第二次 LLM 调用被限流 silent 降级 → LLM 主观分直通
- 配合一系列次生问题，导致"真实交付质量"与"验收分数"偏离

共识出本 session 的 17 项修复全部纳入 v97 bundle。本 spec 按组组织，每项一条。

---

## A 组 · 验收信号不准（4 项）

### A1 · Requirement Drift

**根因**：`_acceptance.py:418` 从 `self.task_board.global_tasks` 读 req；fix round 清空重填 subtask → drift。历史修复 `e29a3d20` 依赖 `_prev_acceptance_per_req`，被 R1 429 打穿。

**方案**：本 session 已改本地源码——
- `container_orchestrator.py:13840` 附近注入 `self._requirements_data` 到 task_board，并将原始 id 集合写入 `cfg["_original_req_ids"]`
- `_acceptance.py:418` 验收时若 `config["_original_req_ids"]` 非空则白名单过滤

**需要 bundle 打包**。A1 + A2 必须配套，缺一不可：
- 只 A1 无 A2：白名单过滤掉垃圾 id → per_req 空 → LLM 分直通
- 只 A2 无 A1：per_req 满但全是 subtask id → cap 不触发 → 假 passed

### A2 · per_req=0 时不 cap

**根因**：`_recalculate_score` 入口要求 per_req 非空才算 `req_avg`；空则 return 原分 → LLM 主观分未经校准直接作 overall。

**方案**：入口补一条
```
if not per_req:
    overall = min(overall, 0.70)
    status = "partial"
    record("无 per_req 信息，封顶 0.70")
```

**说明**：per_req 空有 4 条路径（调用异常 / results=[] / id 缺失 / id 全是垃圾）。A2 cap 覆盖前 3 条；第 4 条"id 全垃圾"由 A1 白名单过滤后自动塌缩为"空 per_req" → cap 生效。

### A3 · 两次 LLM 调用里 tool_call 那次被限流

**根因**：两次调用设计分工合理（自然语言 overall + tool_call per_req）——不是冗余。真正问题：两次紧随发出 → tool_call 那次命中限流节流窗口。

**方案**：
1. 两次调用之间 `asyncio.sleep(0.3)`（几乎无感的节流让位）
2. tool_call 独立 backoff：base=5s，retry=5 次（当前默认 3 次不够）

### A4 · Circuit breaker 误杀 api-validation

**根因**：`claude_runner.py` 的 loop 检测用截断后的命令 prefix 判重；agent 做 CRUD 测试时 `curl POST /api/... -d '{body...}'` prefix 一致、body 不同 → 4x 即 kill（log 样本：R3 api-validation 在 turn 36 被 kill，rc=-9）。

**方案**：loop 检测比较**完整命令**（不截断），截断仅用于日志展示。这也顺便解决 v42.74 目标里"不再误杀 git push"的问题。

---

## B 组 · Roundtable 反馈环不完整（4 项）

Roundtable = acceptance 内置的 peer-query：分数出来后对 top N issue 逐个发 A2A "请修复并 push"。

### B1 · 硬限 5 条 issue

**根因**：`_acceptance.py:779` `if len(issues) >= 5: break`。R3 29 条 action items 只处理 5 条，24 条丢弃。

**方案**：按 agent 分组，每个 agent 最多 K 条（K 默认 5，按 severity 排序），避免单 agent 过载同时覆盖更多 issue。

### B2 · 只给单 agent 发（跨角色无效）

**根因**：`_find_agent_for_requirement` 返回单一责任 agent；fullstack=26 类跨前后端的 issue 匹配到单 agent 也白搭。

**方案**：issue 按 action item 的 owner 分类标记；`fullstack` / `cross-service` 类**绕过 Roundtable**，直接写进 R+1 的 `acceptance_feedback`（走完整 consensus + planning 处理），不强求 Roundtable 修。

### B3 · 修完不重跑 acceptance → 分数定格

**根因**：Roundtable 发完 A2A 就返回，acceptance 不再二次打分。R3 分数定格在修前状态。

**方案**：Roundtable 完成后，对**修过的 req 子集**重跑一次 tool_call per_req（不跑 validation phase），更新 `per_requirement[rid].score` 并 overall 重算。完整 validation 不跑（成本太高）。

### B4 · 串行调用

**根因**：5 条 issue for 循环 await，每条 2-6 min → 总 16 min。

**方案**：按 agent 分组并发 —— 同 agent 的 issue 串行（避免 agent 内部任务堆叠），跨 agent 并发。

**B 组整体**：B1-B4 共同构成 "Roundtable 2.0"——按 agent 并发快修单责任问题 + 修完 re-score + 跨 agent 问题走 R+1。

---

## C 组 · 规划/并发一致性（4 项，含 P0）

### C1 · Fine-dep ID 解析漂移（P0 最致命）

**根因**：LLM 在 R5 声明 dep 时返回 short agent id（`agent-335-1-e0e4f`），系统要 long id（`Agent-335-1-e0e4f9`）；校验用字符串相等 → v93 中 11/19 dep 全 DROP → watchdog 63 min 停滞 + 多 agent 无序共写 → 代码产物崩坏。

**本地 DashScope 实测结论**：tool schema `enum` 是 hint 不是硬约束；诱导 prompt 下 LLM 仍会返回 enum 外值。

**方案**（三层）：
1. 声明端 tool schema 加 `enum`（hint，提高命中率）
2. 校验层为事实真相：收到 `target_agent` 后 `canonicalize(x)` 查白名单集合
   - 直接命中：accept
   - canonical 后命中：auto-fix + log warn（漂移健康度指标）
   - 未命中：feedback prompt "你写了 X，合法集合是 [...]" 让 agent 最多重试 2 次
3. 禁止 silent drop

### C2 · Plan validation 报 agent 跟自己冲突

**根因**：同一 agent 在自己不同 subtask 里声明写同文件，validator 没去重 → "Agent-X, Agent-X" 假冲突 → R5.5 无谓协商一轮。

**方案**：owner list `set()` 去重；保留警告输出（信号：agent 内部 plan 混乱，需合并 subtask）。

### C3 · 无 fine-dep 的多 agent 共写

**根因**：R5.5 检测到多 owner 只发 soft warning；协商后仍可能无序并发。

**方案**：R5.5 升级 hard rule——多 owner 之间必须存在 fine-dep 连线（A→B 或 B→A），否则 reject plan；循环上限 2 轮，仍无解 fail round。

**注**：依赖 C1 修好后 "有 dep 连线" 判定可靠。

### C4 · consensus 只锁 API contract 不锁 build manifest

**根因**：contract lock 14 entries 都是 method+path+field，不含 `package.json` / `pyproject.toml` / `go.mod` 等；多 agent 可各自改 build deps → 版本冲突（v93 ERESOLVE）。

**方案**：File ownership 泛化——scaffold agent 在 R1 自动声明"我独占写权的文件列表"（根据它创建的文件），orchestrator 把 ownership 纳入 `_original_consensus` 冻结；fix round 里要改这些文件必须走 R5.5 变更 owner（通常 reject）。语言无关，不特化任何文件名。

**C 组整体**：把 schema 约束 + ownership 语义 + dep 拓扑从 soft 约束升级为 hard 约束。

---

## D 组 · 运行环境一致性（4 项）

### D1 · Vite dev 504 缓存

**根因**：fix round 改 dep 后未清框架缓存（`node_modules/.vite` / `.next` / ...），dev server 用过期 pre-bundled 产物。

**方案**：acceptance 始终用**生产 build 产物**验收（`npm run build` 产出 dist，`cargo build --release`，对应语言的生产打包）；不再用 dev server 的状态做验收。agent 侧 CLAUDE.md 保留"改 dep 清缓存"的通用指引作为辅助。

### D2 · `/health` 404

**根因**：consensus 约定了 health endpoint 但 agent 没实装；PreCheck 过是因为没针对性 curl 它。

**方案**：PreCheck 升级——必须 curl `<services.json>.<svc>.health`，非 2xx → env_failed 触发 micro-fix。

### D3 · `ReferenceError: React is not defined`

**根因**：LLM 漏 `import React`，commit-gate 的 `npm run build` 通过（某些 Vite/TS 配置下 build 不 fail，运行时才炸）。

**方案**：commit-gate 加运行时烟测——启动服务 + curl 首页，响应含 `ReferenceError` / `is not defined` / `Cannot read property` 关键词即 fail。语言无关。

### D4 · 端口漂移

**根因**：agent 启动脚本用默认端口（express 8000、nest 3000），未读 services.json 约定的端口。

**方案**：orchestrator 在 agent sidecar 启动时注入环境变量 `MY_SERVICE_PORT=8080`（按 agent 职责解析 services.json）；agent 启动脚本用 `$MY_SERVICE_PORT`，不需自己解析 JSON。跟现有 Supervisor hint（事后纠正）配合构成"源头 + 兜底"两道防线。

---

## E 组 · 错误处理鲁棒性（3 项）

### E1 · Orphan rescue `'str' object has no attribute 'get'`

**根因**：某处 iterate 期望 list[dict] 的结构，实际出现 str 元素。

**方案**：type guard `if isinstance(x, dict)`；非 dict 记 warning 并跳过，同时记录 str 内容便于后续找真正上游（如需要再升级为 normalize 层）。

### E2 · loop/idle_timeout 被 `complete_task` 而非 `fail_task`

**根因**：`executor.py:570` 在 loop/idle_timeout 后标记 complete，避免 fix graph 再激活 → 副作用 completion_ratio 幻觉。

**方案**：改为 `fail_task`。loop/idle_timeout 代表"agent 明确无法完成"，fail 才是真相；fix graph 激活它本就是期望行为。

### E3 · `_build_frontend_if_needed` NoneType.lower

**根因**：`build_cmd = svc.get("build")` 无兜底，`.lower()` 炸。

**状态**：本地源码 14030 行已有 `or ""`，**仅需 v97 bundle 带上**。

---

## Rollout 计划

- **单次 bundle 打包（v97）**：17 项全部进同一个 bundle，避免部分修复造成的半吊子状态
- **Bundle 上线后验证**：
  1. 新建一个 round，观察 R1 验收 per_req 是否有 `req-*` 前缀（A1 生效）
  2. R1 429 人工注入测试：确认 deterministic recalc cap 到 0.70（A2）
  3. R2 fix round：确认 fine-dep 声明漂移时有 canonicalize feedback 日志（C1）
  4. R3 Roundtable：确认按 agent 分组并发 + fullstack 进 R+1（B1/B2）
  5. 观察 completion_ratio 不再虚高（E2）
- **回滚策略**：v96 bundle 保留作 fallback；v97 发生 orchestrator 连续 fail 时可手动切回

## 已知风险

1. **A3 sleep + retry 增加 LLM 调用总耗时**：单次 retry 最多 +25s，整体验收慢 ~30s。可接受。
2. **C3 hard reject 可能造成 R5.5 循环**：已加 2 轮上限兜底。
3. **B2 fullstack 绕道 R+1**：R+1 的 consensus 必须处理它们，否则循环丢。R+1 的 `acceptance_feedback` 会带这些 issue 的完整描述。

## Out of Scope（本次不做）

- Fine-dep 改为"agent 写角色而非物理 id"（C1-D 候选）—— 概念最干净但需重写 schema，不在本轮范围
- 验收合并为单次 tool_use—— 牺牲 overall 自然语言分析的可读性，已否
- 引入第三状态 `incomplete`（E2-B 候选）—— 改动扩散太广，A 方案足够

## 后续

本 spec 保存后，用户 review → 若批准 → 调 writing-plans skill 生成实施 plan。
