# Skills-on-Demand: User-Consent Batched Loop — Design Notes

> **状态:** 设计讨论,**尚无 plan**。本文档记录把 P-G.4 从"Manager 自选 skill"修正为"用户审批批量化"的架构对齐过程。
> **关联:** `2026-04-28-skills-first-class-migration-design.md`(原 spec)、`2026-05-14-skills-on-demand-pg2-pg3-rollout.md`(P-G.2/P-G.3 实施 plan)
> **写作日期:** 2026-05-14
> **作者来源:** Claude Code session,基于已部署的 P-G.2/P-G.3 反思 + 用户对话修正

---

## 1. 核心约束(2026-05-14 对话才暴露)

**Skill 安装涉及计费 + 用户同意**:
- 每个 skill 安装对用户有真实成本(LLM 上下文 token、author 分账、或两者)
- 用户必须同意才能装一个不在已购列表的 skill
- 不能"边干边拉"(无界计费)

**项目周期长,不能每装一个 skill 弹一次 modal**:
- HiveCore 项目典型耗时 30 分钟到数小时
- 用户不会一直盯着前端
- 因此 **每一轮聚合所有 agent 的 skill 申请,一次性提交给用户审批**

**结论:Skills 系统是 user-consent batching gate,不是 Manager 自治装配机制**。

---

## 2. 已部署的 P-G 当前状态(2026-05-14)

| 组件 | 状态 | 备注 |
|---|---|---|
| P-G.1: baked skills baseline 注入(`agent_home_preparer`) | ✅ 部署且 staging 验证 | 30 个基线 skill 镜像随 ECI 容器到位 |
| P-G.2: SkillRelease 表 + OSS 注册/上传/下载 | ✅ 部署且 staging 验证 | `django-orm-basics` bootstrap,OSS 对象存在,install_skill_bundle 通 |
| P-G.3: Manager `consensus.repos[].skills` → install | ✅ 部署 | **但方向错** — 见 §3 |
| P-G.4: 用户审批 + agent 申请通道 | ❌ 未开始 | 本文档讨论范围 |

---

## 3. P-G.3 实施的方向错误

当前 B.6 实施让 Manager 在 R2 `submit_consensus` 时自己填 `consensus.repos[].skills` —— 隐含 Manager 自治装配语义。

**正确语义**:
- Manager 不"选" skills
- Manager **聚合 agent 的申请**(R4 LLM agents 表达 / sidecar agents 写文件)+ **构造提案给用户**
- User 是最终决策者
- B.6 加的 schema 字段(`repos[].skills`)作为 install 端载体保留正确,但 R2 prompt 不该 fill 它

---

## 4. HiveCore Round 运行时框架(来自 2026-05-14 代码 explore)

详细参 explore agent 报告。此处只摘关键事实:

### 4.1 `_run_consensus` 是 5-stage LLM 管线,不是 single-shot

| 阶段 | 内容 | 注意 |
|---|---|---|
| R1 | 各"员工" LLM 并行 discussion | 此时全是 orchestrator 侧 LLM 调用,**无 sidecar**,**无法写文件** |
| R2 | Manager LLM `submit_consensus` tool 汇总 | 输出含 `repos[]/api_contracts[]/required_flows[]` |
| R3 | 冲突解决(条件) | only `has_conflicts=true` 触发 |
| R4 | 各 agents LLM 并行 `submit_plan` | 输出 subtasks 详细计划 |
| R4.5a | Plan review 3-iter fast-reject loop | bounded retry pattern |

### 4.2 Sidecar agents 何时启动

- **`_run_consensus` 全程**:无 sidecar 进程,所有"员工"是 orchestrator 内 LLM 调用模拟
- Phase B.2-skills install(line 9332)
- **Sidecar agents 启动**(line 9595):此后 agents 才能读 task / 写 `/workspace/...`

**所以"第一轮无法写文件,只有上下文 loop"完全正确** —— R1-R4 全是 LLM in-memory,不存在物理 agent 文件写入。

### 4.3 Fix round 不重跑 `_run_consensus`

`_execute_fix_round` 锁定 `self.config["_original_consensus"]`,不再协商 repos/contracts。但 sidecar agents 是活的(第一轮以来一直在跑)—— 可以读 task / 写文件。

**所以"增量轮才是 agent (写文件)"也正确** —— fix round 期间 sidecar 才有"申请通道"。

### 4.4 关键代码地标

| 符号 | 文件 / 行 | 作用 |
|---|---|---|
| `ContainerOrchestrator.run()` | container_orchestrator.py:6205 | 全 round 入口 |
| `_run_consensus` | :11755 | 5-stage LLM 管线 |
| `_consensus_tool` | :11939 | Manager submit_consensus tool schema(B.6 改) |
| `_execute_task_graph` | :9129 | 单 round 主流程,含 Phase B.2-skills |
| `Phase B.2-skills` 调用点 | :9332 | `prepare_agent_home(dynamic_skills=...)` 二次 install(B.7 实施) |
| `_execute_single_round` | :7164 | 首轮 |
| `_execute_fix_round` | :7507 | 修复轮(不重 consensus) |
| `_build_skill_install_report` | :8272 | B.7b round 结果聚合 |

### 4.5 已有的共享文件协议

`/workspace/shared/` 是 orchestrator ↔ sidecar 通信的核心:
- `contracts/api_spec.json` — API 契约
- `services.json` — 端口/URL
- `project_spec.json` — 架构 consensus
- `messages/` — 异步 inter-agent 消息
- `startup_{agent_id}.json` — agent 申报启动状态

**不存在 `_agent-requests/`** —— 需要新建。命名应延续 `startup_{agent_id}.json` 风格。

---

## 5. P-G.4 真实数据流

```
Round 启动
  ↓
[R1 R2 R3? R4 R4.5a]  ← 不变,纯 LLM consensus
  ↓
🆕 Manager 整合 R4 agents.submit_plan.suggested_skills (第一轮)
                + _agent-requests/*.json(增量轮才有)
              → Skill Proposal { skills, cost, by_agent }
  ↓
[orchestrator 调 POST /api/v1/rounds/<id>/skill-proposals]
  ↓
[Backend 状态: awaiting_approval]
  ↓
[SSE → 前端 弹审批 UI]
  ↓
[orchestrator pause-and-wait gate] ← 关键暂停点
  - 还没启动 sidecar = 不烧 agent LLM 钱
  - orchestrator 本身仍占 ECI minutes(可优化)
  ↓
User 点 approve / reject
  ↓
Phase B.2-skills install(approved 列表)
  ↓
Sidecar agents 启动 → 主体执行(此后才大额 LLM 计费)
  ↓
Agents 中途发现新需求 → 写 /workspace/_agent-requests/<aid>.json
  ↓
[Round 失败 / 进 fix round]
  ↓
🆕 Orchestrator 收集 _agent-requests/* → POST backend → 新一轮 proposal
  ↓
循环回到审批 gate
```

---

## 6. 需要的新组件

### 6.1 数据模型(新 migration 0021)

```python
class SkillProposal(models.Model):
    round = ForeignKey('execution.ExecutionRound')
    status = CharField(choices=['pending', 'approved', 'rejected', 'auto_approved', 'auto_rejected', 'timeout'])
    skills = JSONField()  # [{name, est_cost_cny, requested_by_agent_id, reasoning?}]
    requested_at = DateTimeField(auto_now_add=True)
    decided_at = DateTimeField(null=True)
    decided_by_user = ForeignKey('authentication.User', null=True)
```

### 6.2 SkillRelease schema 扩充(可选,但建议)

```python
est_cost_cny = DecimalField(max_digits=10, decimal_places=4, default=0)
# 后续可加:
# - when_to_use / when_not_to_use 字段
# - prerequisites: list[skill_name]
# - incompatible_with: list[skill_name]
```

### 6.3 API endpoints

| 路径 | 方法 | 用途 |
|---|---|---|
| `/api/v1/skills/` | GET | catalog,含 cost + description,tenant ACL |
| `/api/v1/rounds/<id>/skill-proposals/` | GET | 列 round 的 proposal 历史 |
| `/api/v1/rounds/<id>/skill-proposals/` | POST | orchestrator 提交新 proposal |
| `/api/v1/rounds/<id>/skill-proposals/<id>/approve/` | POST | User 同意 |
| `/api/v1/rounds/<id>/skill-proposals/<id>/reject/` | POST | User 拒绝 |

### 6.4 R4 `submit_plan` tool 加 `suggested_skills`

```python
"subtasks": [
    {
        "id": "st-1",
        "description": "...",
        "files": [...],
        "suggested_skills": ["django-orm-basics", "fastapi-async"],  # 新增,可选
    }
]
```

### 6.5 Orchestrator 暂停 + 轮询 / SSE 监听

在 `_execute_task_graph` 中,Phase B.2-skills 之前插入:
1. 构造 proposal,POST 到 backend
2. SSE 事件通知前端
3. 循环 GET proposal status,直到 approved / rejected / timeout
4. 处理结果:approved → install;rejected → skip;timeout → 降级(策略待定)

### 6.6 Agent 端 `svc-apply-skill` wrapper(Phase B 才需要)

仅 sidecar 内使用,写 `/workspace/_agent-requests/<my_agent_id>.json`。
- 需 verify sidecar env 中 agent_id 怎么取(`AGENT_ID`?`AGENT_SIDECAR_MAP` 的反查?)

---

## 7. 开放决策(写 plan 前必须答)

| # | 问题 | 已锁定 (2026-05-14) |
|---|---|---|
| **P1** | Skill cost model | SkillRelease 加 `author_user`(FK→User,nullable) + `royalty_percent`(Decimal default=0) + `est_cost_cny`(Decimal nullable) + `description_short`(CharField 500);计费模型晚定。**已实施:Task 1,migration 0021** |
| **P2** | 用户超时不响应 | 24h auto-reject;orchestrator hang polling(方案 A — 简单实现,接受 ECI minutes 成本)。**已实施:Task 7 `_wait_for_skill_approval`** |
| **P3** | 预授权 | platform skills(`author_user_id=None AND created_by_tenant_id=None`,封装为 `SkillRelease.is_platform` property)免审批,自动 install。**已实施:Task 7 `build_proposal` 的 auto_install 分支** |
| **P4** | 用户离线通知 | SSE(Centrifugo)+ 浏览器 Web Push(VAPID/pywebpush)+ 腾讯云短信(stub,真实接入推迟)。**已实施:Task 6 `observability/notifications.py`** |
| **P5** | 多次 proposal | `SkillProposal` 表独立行 + `round_seq` 字段 + 时间线呈现(前端 UX 决定)。**已实施:Task 2,model + unique_together** |
| **P6** | 跨 round skill 复用 | 同 project 内 `ProjectSkillGrant` 表自动 pre-approve,新 project 重批。**已实施:Task 2 + Task 4 decide endpoint 写 grant** |
| **P7** | Reject 后 round 怎么走 | 三态合一以 `final_skills` 为准 — 空数组 = reject 软 fail + `rejected_skills` 写 round_result;非空 = install;catalog 全集自由选(用户可替换为提案外的 skill)。**已实施:Task 4 decide endpoint + Task 7 gate decision matrix** |

---

## 8. Phase 拆分

### Phase A — MVP(用户负责 backend + deploy,前端不在范围)

1. SkillRelease.est_cost_cny 字段 + migration
2. SkillProposal model + migration 0021
3. Catalog API `GET /api/v1/skills/` 含 cost + tenant ACL
4. SkillProposal API 4 个 endpoint(列 / 提 / 同意 / 拒绝)
5. R4 `submit_plan` tool 加 `subtasks[].suggested_skills`
6. Manager 提案构造逻辑(orchestrator 侧)
7. orchestrator pause-and-wait gate + SSE 事件
8. 默认策略(超时 1h auto-reject,platform skill 跳审批)
9. Bundle 重新 build + staging 验证

**估计 400-500 行 + 2 migrations + 1 bundle push。**

### Phase B — Sidecar 申请通道 + Fix round delta

1. `_agent-requests/<aid>.json` 文件协议(schema 定义,docs)
2. Sidecar `svc-apply-skill` wrapper(bashrc-extra.sh + helper script)
3. agent prompt 加说明(CLAUDE.md)
4. `_execute_fix_round` 入口收集 + 二次 proposal
5. Phase B.2-skills delta install(rmtree 已支持 idempotent)

**估计另 300 行。**

### 明确不做(本文档不覆盖)

- 前端审批 modal UI(用户**当前**不负责前端)
- Per-tenant 审批策略 / 预授权阈值
- Skill 多版本 A/B test
- usage_count / success_rate 反向数据回写(单独 quick win,不绑本 plan)
- Skill 评审 / CI / 撤回机制
- 跨 tenant skill 共享 economics

---

## 9. 还需要 verify 的(写 plan 前)

1. **Claude Code 自动加载 `~/.claude/skills/` 的实际行为**:全部注入每个 prompt?懒加载?决定能装多少 skill 不爆 context
2. **Sidecar agent 自己的 `agent_id` 怎么取**:env 变量?反查 `AGENT_SIDECAR_MAP`?(Phase B 必查)
3. **`SkillRelease.usage_count / success_rate` 字段**:目前全代码 0 处 write,要不要在 P-G.4 顺手补?(quick win,5-10 行)

---

## 10. 与原 §4 spec 阶段的关系

原 spec(`2026-04-28-skills-first-class-migration-design.md`)§4 阶段 0-5 主要关注**底层装配迁移**(template + skills 一等公民),没覆盖 **agent 申请 / 用户审批** 这条线。本文档可视为对原 spec **阶段 2-3 之间**的 P-G 子系列扩展规范:

| 原 spec 阶段 | 本文档关系 |
|---|---|
| 阶段 0-1 | 已完成(2026-04-28 plan 落地) |
| **阶段 2** | 已完成 + 本文档覆盖**用户决策路径** |
| 阶段 3 | 独立工作(TeamSelector → Preset 映射)|
| 阶段 4-5 | 远期 |

---

**文档结束**

下一步:用户回答 P1-P7(至少 P1/P2/P3/P7)后,可调用 `superpowers:writing-plans` 写 Phase A 实施计划。

---

## 实施记录

- **Phase A plan**: [`2026-05-14-skills-on-demand-pg4-phase-a-consent-loop.md`](../plans/2026-05-14-skills-on-demand-pg4-phase-a-consent-loop.md)
- **Phase A 实施周期**: 2026-05-14 至 2026-05-15
- **Phase A 落地状态(截至 2026-05-15)**:
  - ✅ 代码: 9 个 implementation commits (Task 1-7) + 1 个 e2e script commit (Task 8) + 1 个 deploy artifact (Task 9 bundle `vBeta-18022b73`)
  - ✅ 数据库: migrations `execution.0021_skillrelease_author_cost` + `execution.0022_skillproposal_projectgrant` 已在 staging RDS apply
  - ✅ Unit tests: 45/45 通过(builder 3 + pause-gate 5 + notifications 6 + proposal-api 11 + catalog-api 3 + proposal-model 7 + release-model 10 + schema 2)
  - ✅ Bundle: `orchestrator-vBeta-18022b73.tar.gz` 已 promote 为 staging current(`tier=beta`, `is_current=True`, BundleRelease id=82)
  - ⏳ E2E: 自动化 e2e 脚本反复阻塞于 staging 历史 quirk(Project 选错 + 预先存在的 MCP agent silent-None bug,非 Phase A 引入)。**手动验证由用户在前端 + 后端日志 + OSS 落盘检查 verify**。
- **Phase B(sidecar 申请通道 + fix round delta install)**: 未开始,等 Phase A 手动验证稳定后再立项

## 已知 staging followups(不属于 Phase A)

- `staging-services.sh deploy` 脚本里 `source $CONDA_ENV/bin/activate` 失败(uv venv 无 activate)。Workaround:手动 ssh + python 直调。Fix:删 source activate 行。
- Staging 上仍存在 `tier='production', is_current=True` 的 BundleRelease(`v659plus1-163e5045`),未 pin `bundle_version` 的 round 会跑 production-tier 老 bundle。设计 `bundle_resolver.py:81-90` 是这样回退的,但 staging 不应该有 production tier current。
- E2E 脚本选 Project 策略需改成创建 fresh project + conversation + requirements,而非 piggy-back on `Project.order_by("-id").first()`。
- MCP agent startup 偶尔 silent-fail(health=200 但 orchestrator 看到 None)。预先存在的产品 bug,与 Phase A 无关,需单独 debug。
