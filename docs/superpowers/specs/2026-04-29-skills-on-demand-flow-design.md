# Skills 按需申请流程设计 — 现状梳理 + 新设计提案

**日期**: 2026-04-29
**状态**: 提案（待对齐）
**前置文档**: [2026-04-28-skills-first-class-migration-design.md](./2026-04-28-skills-first-class-migration-design.md)

---

## 1. 背景

### 当前架构演进方向
HiveCore 正从「Agent 是一等公民」迁移到「Skills 是一等公民、Agent 是模板 + 个性化资料」。`docs/superpowers/specs/2026-04-28-skills-first-class-migration-design.md` 已经定义了 6 阶段切片（Phase 0-5），目前 Phase 0-2（旁路 Composer + 等价校验）已上线。

### 当前提案的关键设计调整
经过实际运行观察，进一步明确：
- **Agent 已降级为模板**（4 类硬编码 template + LLM 在 suggest-agents 阶段生成 Metaso spec）
- **subtask 拆分发生在圆桌（consensus）**，不发生在团队组建
- **skills 装载时机错位**：现状是"启动时一次性装"，agent 还不知道自己具体要做什么 subtask
- **「团队组建」页面在多 container 模式下信息冗余**：用户实际能调整的就是替换 slot 角色，没有真正的"编排"

由此提出："**skills 申请后移到圆桌末轮 → 用户在 skills 维度审批 → 装完再启动 agent 线程**"。

---

## 2. 现状端到端流程

```
                                    ┌──────────────────────────────────┐
                                    │  用户在 HomePage 输入需求         │
                                    │  POST /chat-stream                │
                                    └──────────────┬───────────────────┘
                                                   │ 自动创建 Project
                                                   │ SSE: requirement_start/requirement/end
                                                   ▼
                                    ┌──────────────────────────────────┐
                                    │  用户点"需求确认"                 │
                                    │  POST /requirements/confirm/      │
                                    └──────────────┬───────────────────┘
                                                   │ 跳转 /teamFormTree
                                                   ▼
   ┌────────────────────────────────────────────────────────────────────┐
   │ 【团队组建画板】TeamFormTree.tsx (~2300 行)                       │
   │                                                                    │
   │  1. 调 GET /projects/{id}/suggest-agents                          │
   │     → LLM 生成 metaso_agent[] (含 system_prompt / tags /          │
   │       skill_ids[] / skills_search_queries[])                       │
   │                                                                    │
   │  2. 用户拖拽 SlotCard 替换/调整 agent                             │
   │                                                                    │
   │  3. 点击「启动」→ useLaunchSequence.ts                            │
   │     ├─ Phase A: POST /projects/{id}/confirm-team                  │
   │     │     api/views.py:367 confirm_team()                          │
   │     │     → 创建 Agent + TeamMember 记录                          │
   │     │     → template = _infer_template_from_name(name)            │
   │     │     → profile_json 含 skill_ids / skills_search_queries      │
   │     │                                                              │
   │     └─ Phase B: POST /projects/{id}/start-execution               │
   │           → Celery task execute_project_a2a (orchestration/tasks  │
   │             .py)                                                   │
   └────────────────────────────────────┬───────────────────────────────┘
                                        │
                                        ▼
   ┌────────────────────────────────────────────────────────────────────┐
   │ 【ContainerOrchestrator.run()】 container_orchestrator.py          │
   │                                                                    │
   │  Step 1: ECI 容器组创建（multi-container 模式）                  │
   │     orchestration/multi_container.py:45 build_multi_container_   │
   │     group()                                                        │
   │     ─ orchestrator 容器                                            │
   │     ─ N 个 agent sidecar 容器（pre-allocated, 不可中途追加）       │
   │     ECI 启动后所有 sidecar 同时拉起，进入 health-check 等待        │
   │                                                                    │
   │  Step 2: _start_sidecar_agents() container_orchestrator.py:5011   │
   │     → 仅 health check, 不真正 spawn (sidecar 已在跑)              │
   │                                                                    │
   │  Step 3: Phase A-1 _build_agent_skills()                          │
   │     container_orchestrator.py:5484                                  │
   │     ├─ _enrich_agent_context  ← LLM 提升 system_prompt + 生成     │
   │     │                            search_query                       │
   │     ├─ provider.batch_search(agents)  ← Metaso/AI search           │
   │     ├─ provider.batch_read(results)                                │
   │     ├─ _format_skill_md(...) 或 _composer_skill_md_for_agent(...)  │
   │     │   (旁路 Composer flag 命中时)                                │
   │     ├─ 写入 /workspace/_agent-homes/{aid}/skills/{aid}/SKILL.md   │
   │     ├─ _install_builtin_skills() ← cp builtin 到每个 agent home   │
   │     └─ _install_external_skills() ← npx skills find/add            │
   │                                                                    │
   │     ⚠️ 此时 agent 容器在跑但 Claude Code worker 还没接 task        │
   │     ⚠️ skills 是「猜」出来的，agent 还不知道具体 subtask           │
   │                                                                    │
   │  Step 4: round_num = 1..max_rounds 循环                            │
   │                                                                    │
   │      Phase B.2  _run_consensus()                                   │
   │      container_orchestrator.py:11514                                │
   │      ─ Round 1: 开放讨论（架构 + task outline）                    │
   │      ─ Round 2: Manager 综合（resolve 冲突 → project_spec）        │
   │      ─ Round 3: Conflict resolution（条件触发）                    │
   │      ─ Round 4: 各 agent planning（详细 subtask + files）          │
   │      ─ Round 5: 本地校验（file conflict / 覆盖度）                 │
   │      ⚠️ 圆桌运行在 orchestrator 主进程内的 Anthropic SDK 调用，    │
   │         **不依赖** sidecar 中的 Claude Code worker                 │
   │                                                                    │
   │      Phase C  _execute_task_graph()                                │
   │      → 此时才真正给每个 sidecar 推 task → Claude Code 启动并执行  │
   │                                                                    │
   │      Phase D  合并交付仓库                                          │
   │      Phase E  acceptance（验收）                                    │
   └────────────────────────────────────────────────────────────────────┘
```

### 现状关键观察

| # | 观察 | 来源 |
|---|------|------|
| 1 | sidecar 容器在 ECI 创建时一次性全启,**不能分阶段拉** | multi_container.py:45 / container_orchestrator.py:5184 注释 |
| 2 | consensus 是 orchestrator 主进程的 LLM 调用,sidecar 在那段时间空跑 | container_orchestrator.py:11593 `client = anthropic.AsyncAnthropic` |
| 3 | skills 在 ECI 启动后立即装,**agent 还不知道 subtask** | container_orchestrator.py:6153 `_build_agent_skills` 在 round 循环外 |
| 4 | 给 agent 推 task 的真正时机在 `_execute_task_graph` 里 | container_orchestrator.py:6213 `_execute_single_round` |
| 5 | Claude Code 是 filesystem watch 发现 SKILL.md,无需 reload | 之前 r5 测试已验证 mkdir + cat > SKILL.md 立即可见 |
| 6 | `npx skills add` 的命令路径在 `_install_external_skills` 已经具备 | container_orchestrator.py:5719 |

---

## 3. 用户提议的新流程

```
   ┌──────────────────────────────────────────────────────────────────┐
   │ 【需求确认 + 自动组队】                                           │
   │                                                                   │
   │  用户输入需求 → /chat-stream                                     │
   │  确认需求 → 后端立即调 suggest-agents,**自动**生成默认 team      │
   │             (用户无需进入团队组建画板)                            │
   │                                                                   │
   │  生成结果直接写入 Project + Agent + TeamMember                   │
   │  (相当于 confirm_team 的逻辑前移到需求确认阶段)                  │
   │                                                                   │
   │  ⚠️ skill_ids / skills_search_queries 此阶段**不预设**            │
   │     (后移到圆桌末轮)                                              │
   └────────────────────────┬─────────────────────────────────────────┘
                            │
                            │ 用户点"启动"(可在需求确认页直接出现按钮)
                            ▼
   ┌──────────────────────────────────────────────────────────────────┐
   │ 【ContainerOrchestrator】                                         │
   │                                                                   │
   │  Step 1: ECI 容器组创建 (multi-container)                        │
   │     ─ orchestrator 容器                                           │
   │     ─ N 个 agent sidecar 容器                                     │
   │                                                                   │
   │  Step 2: 仅写入【基线 baseline skill】                            │
   │     ─ persona (角色身份):必须                                     │
   │     ─ workflow (协作流程 / git 流程):必须                         │
   │     ─ ⚠️ 不跑 LLM enrich                                          │
   │     ─ ⚠️ 不跑 AI search                                           │
   │     ─ ⚠️ 不跑 npx skills find/add                                 │
   │                                                                   │
   │  Step 3: _run_consensus() — 圆桌讨论                              │
   │     ─ Round 1: 开放讨论                                           │
   │     ─ Round 2: Manager 综合 → project_spec                        │
   │     ─ Round 3: Conflict resolution                                │
   │     ─ Round 4: 各 agent planning(详细 subtask + files)            │
   │     ─ ★ Round 5(新): Skill 申请                                  │
   │           每个 agent 基于「自己的 subtask + 角色 + 文件范围」    │
   │           填写 skill_request[] 项:                               │
   │             - keywords: ["nextjs app router", "tailwind v4"]      │
   │             - capability: 想要什么能力 / 解决什么问题            │
   │             - reason: 为什么需要 (引用具体 subtask)              │
   │             - priority: must-have / nice-to-have                  │
   │           Manager LLM 汇总 → 去重 → 输出 skill_request_table     │
   │                                                                   │
   │  Step 4: 暂停执行 — emit SSE event ✨                            │
   │     event: skill_request_review                                   │
   │     payload: { skill_request_table, per_agent_breakdown }         │
   │     orchestrator 进入 await user-decision 状态                    │
   │                                                                   │
   └────────────────────────┬─────────────────────────────────────────┘
                            │
                            ▼
   ┌──────────────────────────────────────────────────────────────────┐
   │ 【前端 — Skill 审批面板】(MonitoringPage 新 modal,或 Work 子页面)  │
   │                                                                   │
   │  展示 skill_request_table:                                        │
   │   ┌────────────────────────────────────────────────────┐         │
   │   │ Skill: nextjs-app-router                            │         │
   │   │ 申请人: agent-frontend (req-2,req-5)                │         │
   │   │ 理由: "需要 server components 渲染 SSR 页面"        │         │
   │   │ Priority: must-have                                 │         │
   │   │ 候选: claude-code/nextjs-app-router@1.2.0 (官方)   │         │
   │   │ 操作: [预览] [替换为...] [✓ 同意] [✗ 拒绝]          │         │
   │   └────────────────────────────────────────────────────┘         │
   │                                                                   │
   │  用户操作:                                                        │
   │   ─ 预览: 拉 SKILL.md 内容                                       │
   │   ─ 替换: 在 Skills 市场搜其他 skill                             │
   │   ─ 同意/拒绝                                                     │
   │   ─ 全部决定后 → POST /executions/{round_id}/skill-approval      │
   │     payload: { decisions: [{request_id, action, replace_with}] } │
   └────────────────────────┬─────────────────────────────────────────┘
                            │
                            ▼
   ┌──────────────────────────────────────────────────────────────────┐
   │ 【ContainerOrchestrator 恢复执行】                                │
   │                                                                   │
   │  Step 5: 安装审批通过的 skills                                    │
   │     for agent_id, skill_ids in approved_per_agent.items():       │
   │         for sid in skill_ids:                                    │
   │             a) 命中 SkillRegistry → cp 已有 skill 到 agent home  │
   │             b) 未命中 → Skill Creator 现场生成 SKILL.md          │
   │                + 异步上传到 Skills 市场 / SkillRegistry           │
   │             c) 写入 /workspace/_agent-homes/{aid}/skills/{sid}/  │
   │                                                                   │
   │     Claude Code filesystem watch 自动发现新 skill,无需 reload    │
   │                                                                   │
   │  Step 6: _execute_task_graph()                                    │
   │     → 给 sidecar 推 task → Claude Code 启动并执行                │
   │     (等价于现状 Phase C 起点)                                     │
   │                                                                   │
   │  ↩ 后续 Phase D 合并 + Phase E acceptance + fix round 不变        │
   └──────────────────────────────────────────────────────────────────┘
```

### 新流程关键观察

| # | 观察 | 与现状对比 |
|---|------|-----------|
| 1 | 团队组建页面**整体下线**,需求确认即组队 | TeamFormTree.tsx (~2300 行)可删除/降级为只读视图 |
| 2 | skills 装载从「启动时一次性」变成「圆桌末轮申请 + 用户审批 + 按需装」 | _build_agent_skills 大幅简化 → 只装 baseline |
| 3 | `_run_consensus` 增加 Round 5(skill 申请),**返回多一个 skill_request_table** | 不破坏现有 4 轮契约,只新增产物 |
| 4 | orchestrator 在 consensus 后暂停等用户审批 | 新增 SSE event + REST 接口对 |
| 5 | Skill Creator 现场生成 + 异步上传市场 | 复用 `_enrich_agent_context + AI search` 引擎,加上传逻辑 |
| 6 | 「agent 线程」启动 = 给 sidecar 推第一个 task,本来就在 consensus 之后 | 时序对得上,审批阶段插在 consensus 与 execute 之间天然合理 |

---

## 4. 关键改动点清单

### 4.1 前端

| 位置 | 改动 |
|------|------|
| `pages/HomePage` 或需求确认面板 | 需求确认成功后,自动调 suggest-agents 并展示一个简化「自动组队预览」(可一键确认) |
| `components/TeamFormTree/TeamFormTree.tsx` | **整体下线 / 降级为只读快照**(可作为后续审计 / 回看用) |
| `hooks/useLaunchSequence.ts` | Phase A confirmTeam 移到需求确认接口里;此 hook 简化为只跑 startExecution + SSE |
| `pages/MonitoringPage` (或 Work) | 新增 SkillReviewModal,监听 SSE `skill_request_review` event,展示审批表 |
| `api/skill.ts` (新增) | `getSkillRequestTable(roundId)` / `submitSkillApproval(roundId, decisions)` / `previewSkill(skillId)` / `searchSkillsMarket(query)` |
| `api/realtime.ts` (扩展) | 增加 `skill_request_review` channel |

### 4.2 后端 — 业务接口层

| 位置 | 改动 |
|------|------|
| `api/views.py:367` `confirm_team` | **保留但语义改为内部接口**:由"需求确认"接口在用户确认需求后自动调用,无需用户进 team-form 画板;profile 不再写 skill_ids / skills_search_queries(后移到 consensus) |
| `api/views.py` 需求确认接口(/requirements/confirm/) | 在原逻辑后追加:调 suggest-agents → 调 confirm_team(internal) → 一并返回 team_preview |
| `execution/views.py` 新增视图 | `GET /executions/{round_id}/skill-requests` / `POST /executions/{round_id}/skill-approval` |
| `api/serializers.py` | SkillRequest / SkillApprovalDecision serializer |

### 4.3 后端 — Orchestrator 层

| 位置 | 改动 |
|------|------|
| `orchestration/container_orchestrator.py:5484` `_build_agent_skills` | **大幅简化**:只装 baseline(persona + workflow);删 LLM enrich、AI search、npx find;builtin / external 装载延后到审批阶段 |
| `orchestration/container_orchestrator.py:11514` `_run_consensus` | 在现 Round 4 (agent planning) 之后追加 Round 5 (skill 申请),返回 `(project_spec, plans, skill_requests)` 三元组 |
| `orchestration/container_orchestrator.py` 新增 `_collect_skill_requests` | 给每个 agent 一个 prompt 模板,基于 subtask + role 申请 skills,Manager 汇总 |
| `orchestration/container_orchestrator.py` 新增 `_await_skill_approval` | emit SSE event,await DB 记录 skill_approval_status="approved";超时(默认 5 min)→ fallback 到 must-have 全装 |
| `orchestration/container_orchestrator.py` 新增 `_install_approved_skills` | 接受 `approved_per_agent`,对每个 sid:SkillRegistry 命中→cp;未命中→ Skill Creator 现场生成 + 异步上传 |
| `orchestration/sse_bridge.py` | 新增 `on_skill_request_review(table)` |

### 4.4 数据模型

| 表 | 改动 |
|----|------|
| `BundleRelease` 类似的 `SkillApprovalRound`(新建) | round_id, skill_requests_json, decisions_json, status, created_at |
| `Agent.profile_json` | 不再预填 skill_ids / skills_search_queries(后移) |
| `SkillRegistry`(已存在,Phase 0-2 旁路 Composer 已建) | 命中查询 / 未命中插入 ephemeral=True |

### 4.5 Skill Creator(第一版)

复用现有的 `_enrich_agent_context + AI search` 引擎:
1. 输入:keywords + capability + reason
2. LLM 生成 SKILL.md frontmatter + body
3. 异步 task 上传到 SkillRegistry(ephemeral=False) + Skills 市场

---

## 5. 风险与未决问题

### 5.1 R1: ECI 容器已起,sidecar 闲置等审批
**问题**:从 ECI 启动到用户审批完成,sidecar 容器一直闲置,有费用。
**评估**:
- 圆桌耗时 ~5-10 min
- 用户审批假设 ~1-3 min
- 总计 ~10 min 闲置,可接受(现状 ECI 平均 30+ min)
**缓解**:超时 fallback(默认 5 min) → 自动 must-have 全装;用户可在前端手动设置默认超时。

### 5.2 R2: Skill 申请太多,审批表过长
**问题**:每个 agent 申请 3-5 个 skill,8 个 agent 就有 24-40 项审批。
**评估**:
- Manager 汇总时去重(同一 skill_id 多 agent 申请合并为一项)
- 实际预估去重后 ~5-15 项
**缓解**:UI 提供「全部同意 must-have / 全部拒绝 nice-to-have」一键操作。

### 5.3 R3: 现有圆桌 Round 5(本地校验)已存在,与新增 Round 5 冲突
**问题**:`_run_consensus` 文档说 Round 5 是「本地校验」。
**评估**:实际看代码,「本地校验」是在 Round 4 之后做的轻量产物校验,不是独立 LLM round。新增 Skill 申请放在 Round 4 之后、本地校验之后即可。
**澄清**:实际命名为 `Round 4.5: Skill Request` 或 `Round 5(skill request) + 本地校验`,代码注释明确化。

### 5.4 R4: 用户跑批量 / 自动化测试时无人审批
**问题**:e2e 测试 / 自动化场景下没人审批。
**缓解**:
- 接入 `SKILL_AUTO_APPROVAL` env(default false)
- ON 时:自动同意所有 must-have,拒绝所有 nice-to-have
- 在 staging / e2e 自动开启

### 5.5 R5: 与 Phase 0-2 旁路 Composer 的关系
**问题**:`2026-04-28-skills-first-class-migration-design.md` Phase 0-2 已上线 Composer.assemble(preset)。
**评估**:
- Composer 现在跑在 `_build_agent_skills` 内的 `_composer_skill_md_for_agent` 旁路
- 新流程下,Composer 改为「baseline 装载器」+「按申请装载器」两个职责
- skill_ids 从 agent_data 传入 Composer → 改为从 approved_per_agent 传入
**缓解**:Phase 0-2 等价校验 fixtures 需要重录(此次属于 spec 升级,不是隐性破坏)。

### 5.6 R6: Skill Creator 现场生成质量
**问题**:LLM 即兴生成的 SKILL.md 质量不如人工 curated。
**缓解**:
- ephemeral=True 标记,不进入正式市场,只装入当前 round
- 异步上传走人工 review 队列(后续 phase)
- 申请频次高的 keyword 优先 promote 到正式 skill

### 5.7 待用户确认 Q
1. **Q1**:Skill 申请触发时机 — Round 4 之后 vs Round 4 内联(每个 agent planning 时同时申请)?
2. **Q2**:Baseline skill 内容 — 完全空 / persona+workflow / + 通用领域(git / shell / debug)?
3. **Q3**:Skill Creator 生成失败时降级 — 跳过 / 用纯 prompt 注入 / 阻断 round?
4. **Q4**:用户审批超时默认值 — 5 min / 10 min / 不超时直到用户回?
5. **Q5**:团队组建画板下线 — 完全删 / 降级为只读快照(供"重新选 agent"高级场景)?

---

## 6. 实施切片建议(待 plan)

| Phase | 内容 | 阻塞? |
|-------|------|-------|
| **P-A** | _build_agent_skills 简化为 baseline-only(LLM enrich / AI search / npx find 移到独立函数) | 不阻塞圆桌改动 |
| **P-B** | _run_consensus 追加 skill_requests 产物,默认 auto-approve(SKILL_AUTO_APPROVAL 默认 ON) | 阻塞 P-C |
| **P-C** | 后端审批接口 + SSE event,前端 SkillReviewModal | 阻塞 P-D |
| **P-D** | Skill Creator 现场生成 + 异步上传 | 不阻塞 P-E |
| **P-E** | 需求确认即组队(team-form 画板下线) | 不阻塞,与 P-A/B/C 解耦 |

每个 Phase 都需要 byte-equivalent 或 semantic-equivalent gate 校验,不破坏现有 e2e。

---

## 7. 后续步骤

1. 用户对 §5.7 的 5 个 Q 给出方向
2. 基于答复输出 implementation plan(Plan 2,接续 `2026-04-28-skills-first-migration-phase-0-2.md`)
3. 走 subagent-driven-development 执行 P-A → P-E
4. e2e 验证(test-e2e mediumcode)
5. 灰度 rollout(COMPOSER_BACKED_TEMPLATE_PROJECTS allowlist 先开 1-2 个项目)

---

## 附录:现状代码索引

| 模块 | 文件:行 | 备注 |
|------|---------|------|
| 需求确认 → suggest-agents | `api/views.py:367` confirm_team | 当前用户必须先点"团队组建画板"才走到这 |
| 团队组建画板 | `frontend/src/components/TeamFormTree/TeamFormTree.tsx` | ~2300 行,大量 ReactFlow 拖拽逻辑 |
| 启动序列 | `frontend/src/hooks/useLaunchSequence.ts` | confirmTeam → startExecution |
| Celery 任务入口 | `orchestration/tasks.py` execute_project_a2a | |
| ECI 容器组创建 | `orchestration/multi_container.py:45` build_multi_container_group | sidecar 全启 |
| Sidecar health check | `container_orchestrator.py:5011` _start_sidecar_agents | 不 spawn |
| Skills 装载(现状) | `container_orchestrator.py:5484` _build_agent_skills | LLM enrich + AI search + 写 SKILL.md + npx skills find/add |
| Builtin skill 装载 | `container_orchestrator.py:5660` _install_builtin_skills | cp `backend/skills/` → agent home |
| External skill 装载 | `container_orchestrator.py:5719` _install_external_skills | npx skills add |
| Composer 旁路写 | `container_orchestrator.py:3128` _composer_skill_md_for_agent | Phase 0-2 已上线 |
| 圆桌 consensus | `container_orchestrator.py:11514` _run_consensus | Round 1-4 + 本地校验 |
| 执行 round 主循环 | `container_orchestrator.py:6192` for round_num in range(...) | _execute_single_round vs _execute_fix_round |
| SSE 推送 | `orchestration/sse_bridge.py` | 现有 event 模板可参考 |

