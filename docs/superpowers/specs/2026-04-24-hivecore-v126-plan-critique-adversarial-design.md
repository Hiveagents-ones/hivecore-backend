# HiveCore v126 — Plan-Critique Adversarial Design

**Date:** 2026-04-24
**Scope:** R2+ (fix round) subtask-level plan adversarial critique
**Goal:** Prevent fix rounds from breaking already-passed requirements by inserting a red-team / blue-team adversarial loop between subtask dispatch and agent execution.

---

## 1. Problem Statement

### Evidence

Project 478 (小需求协作平台, 2 team, 12 reqs) under v125:
- R1 best=65% → R2=65 → R3=60 → R4=55 → R5=59 → R6=43 → R7=36
- Score 随 fix round 持续下滑，passed reqs 被"重构"砍掉
- 典型破坏：Gantt.jsx 依赖 FullCalendar → agent 换成 dnd-kit 导致 passed req 的 drag interaction 失效
- TipTap 编辑器被替换为 plain textarea；dnd-kit 被改为 react-beautiful-dnd

Project 335 (贷款超市 APK, 3 team, 79 reqs) under v125 round 144:
- R1=18 → R2=27 → R3=41 → R4=40 → R5 exec 中（14h+）
- 后端 turn 数失控（单 subtask 超 200 turn）
- 跨仓库误写（前端 agent 写 /workspace/backend/，UI 改 /workspace/shared/）
- 框架震荡（v125 已锁，但 library 层仍无保护）

### 根因分析

现有 consensus / plan 阶段粒度在 **requirement → agent 分配** 级别，无法捕获 **单 subtask 是否会破坏 passed reqs**。Agent 拿到 subtask 后自由发挥，边 debug 边改，fix round 的"激进重构"行为无 checkpoint。

现有保护（v125 framework lock, v124 template fix, peer-comm shared/ guard）解决了 **框架震荡 / 仓库越界**，但未解决 **plan 本身的破坏性**。

### v126 的独立贡献

在 subtask **开始前** 加入红蓝队对抗，**让 critic 主动找 counterexample 证明 plan 会破坏 passed reqs**，planner 必须加 mitigation 闭合攻击。对抗本质是 iterative attack → defense，不是单次评分。

---

## 2. Scope

### In scope
- R2+（`_incremental_round=True`）subtask dispatch 前插入对抗 loop
- 红队 = 同 workspace 新起的 ClaudeCode session（独立 context, 只读 tool）
- 蓝队 = subtask agent（复用现有 A2A sidecar）
- Counterexample-driven iterative 攻防，cap=5 轮
- Root cause report 落盘 OSS（force-pass 时）

### Out of scope
- R1（从零开始，无 passed reqs 可破坏）
- Consensus / plan 阶段（仍按原流程走）
- Runtime validation（v126 纯文本对抗，不跑 smoke；依赖 post-acceptance 捕获）
- 新 agent 角色（critic 是 ClaudeRunner session，不是 sidecar agent）
- Cross-subtask 协调（每 subtask 独立对抗）

### 明确 YAGNI
- 全量 passed reqs runtime replay（不做，贵）
- Change budget / file whitelist（同文件 API 好坏共存，粒度不合适）
- Peer-agent debate（critic 是独立 session，不是同 team agent）

---

## 3. Architecture

### 触发
R2+ 每个 subtask 派发给 agent **之前**，orchestrator 在 subtask dispatch 前插入 `plan-critique` 阶段。

### 参与者
- **Planner (蓝队)** = subtask agent（`A2A sidecar` 复用）
  - 生成 plan + 主动声明 mitigations
- **Critic (红队)** = workspace ClaudeCode session
  - cwd = `/workspace/{agent_repo}`
  - 独立 context，只读工具（grep, git blame, npm ls, cat, find）
  - 不可 edit/write/bash-write
- **Arbiter** = orchestrator Python module
  - 纯规则，无 LLM 调用
  - 决定 pass / loop / force_pass

### Pipeline

```
iter i:
  Planner → {brainstorm, spec, plan, mitigations, self_score}
  Critic  → {counterexamples[], critic_score, verdict}
  Arbiter:
    ce=0 AND |score_diff|≤阈值    → pass
    ce=0 AND |score_diff|>阈值    → 认知分歧, loop 一次后 pass
    ce>0                         → loop (planner 吸收 CE 修 plan)
    iter ≥ 5                     → force_pass + root_cause
```

### 关键设计点
- Critic 在 **agent 自己的 workspace** 起，不经 A2A
- 复用 /verify skill bundle commands/ 分发机制，保持 critic prompt 和 agent 侧一致
- R1 skip（subtask 直接走原流程）
- Consensus 阶段不动

---

## 4. Adversarial Components

### 4.1 红蓝队角色定位
- **Planner (蓝队)**: 出 plan + mitigations（主动声明保护 passed reqs）
- **Critic (红队)**: 任务是 **攻破 plan**，找 counterexamples 证明破坏

### 4.2 Planner 每轮输出

```json
{
  "subtask_id": "task-478-3-005",
  "brainstorm": "业务理解、依赖的 passed reqs",
  "spec": "当前 subtask 边界",
  "plan": [
    {"file": "src/Gantt.jsx", "action": "edit", "lines": "120-145", "intent": "add drag to task bars"}
  ],
  "mitigations": {
    "req-478-005": "保留 FullCalendar v6 API 兼容，不移除 dragHandler 函数",
    "req-478-012": "保留 TipTap editor, 只在容器外加 wrapper"
  },
  "self_score": {"completeness": 8, "break_risk": 2, "complexity": 5, "test_coverage": 7}
}
```

### 4.3 Critic 每轮输出

```json
{
  "counterexamples": [
    {
      "target_req": "req-478-005",
      "attack_dim": "break_risk",
      "evidence": "Gantt.jsx:142 的 dragHandler 依赖 FullCalendar eventDrop 事件。plan 第 2 步 'rewrite drag using dnd-kit' 会移除 eventDrop，导致 req-478-005 acceptance 时 '拖拽任务排期' 验证失败",
      "severity": "high"
    }
  ],
  "critic_score": {"completeness": 6, "break_risk": 8, "complexity": 6, "test_coverage": 4},
  "verdict": "breaks 2 passed reqs"
}
```

### 4.4 Critic 战斗力来源（降文本盲区）
1. **只读 Bash 子集**：grep imports, git blame, npm ls, ls 依赖树, cat, find
2. **Passed reqs 验证线索**：acceptance 报告的 selectors / curl / 关键文件路径注入 prompt
3. **Regression playbook**：postmortem 归档的破坏 pattern 短清单（≤10 条）

### 4.5 对抗本质
- Critic **主动攻击**，不是被动打分
- Planner **被迫防守**，mitigation 必须 specific to counterexample，不是辩解
- 每轮 plan **吸收上轮攻击** → 持续硬化
- Critic **找不到新攻击面**才通过

评分机制**降为次要信号**——force-pass 时用来量化"对抗残留"，不作为 pass 条件。

### 4.6 迭代示例

```
iter 1:
  Planner: plan="换 Gantt 到 dnd-kit", mitigations={} (未声明)
  Critic: CE=[CE1: req-478-005 drag 会破]
  → loop

iter 2:
  Planner: plan 同上 + mitigation={"req-478-005": "保留 eventDrop 兼容层"}
  Critic: CE=[CE2: 兼容层没覆盖 resize 事件, req-478-007 也会破]
  → loop

iter 3:
  Planner: plan 改 + mitigation={"req-478-005", "req-478-007"}（含 resize）
  Critic: CE=[] clean
  → pass
```

---

## 5. Data Flow

### 5.1 前置 context 组装

Orchestrator 在 subtask dispatch 前收集：
- `subtask` = {id, description, req_id, acceptance_criteria}
- `passed_reqs_snapshot` = 上轮 acceptance 成功的 req 列表 + 验证线索
- `regression_playbook` = postmortem 破坏 pattern 库
- `git_head` = 当前 workspace HEAD hash

### 5.2 Planner I/O（每轮）
- In: subtask + passed_reqs_snapshot + 上轮 critic CE（如有）
- Out: planner JSON（见 4.2）
- 落盘: `deliveries/{tenant}/{project}/{round}/plan-critique/{subtask_id}/r{i}_planner.json`

### 5.3 Critic I/O（每轮）
- 启动: `ClaudeRunner(cwd=/workspace/{agent_repo}, phase=plan-critique, toolset=readonly_bash+read/grep/glob)`
- In prompt: subtask + planner output + passed_reqs_snapshot + regression_playbook
- Out: critic JSON（见 4.3）
- 落盘: `.../plan-critique/{subtask_id}/r{i}_critic.json`

### 5.4 Arbiter I/O
- In: planner + critic
- Out: `{decision: pass|loop|force_pass, iter, reason}`
- 累积 append: `.../plan-critique/{subtask_id}/arbiter.jsonl`

### 5.5 Force-pass root cause（iter=5 用尽）

```json
{
  "final_diff": {"completeness": 2, "break_risk": 6, "complexity": 1, "test_coverage": 3},
  "unresolved_counterexamples": [
    {"target_req": "req-478-005", "evidence": "...", "planner_mitigation": "...", "critic_objection": "..."}
  ],
  "divergence_summary": "Planner 认为 X mitigation 足够, Critic 认为 mitigation 未覆盖 Y 场景, 无法消解因为 Z"
}
```

### 5.6 Observability
- Redis `execution:{round_id}` 实时事件：`{phase:"plan-critique", subtask_id, iter, verdict, ce_count}`
- 前端 TaskBoard 每 subtask 展示对抗轮数 / 最终 verdict
- OSS 全量数据支持 post-mortem 复盘

---

## 6. Error Handling

### 6.1 Critic session 异常

| 场景 | 处理 |
|---|---|
| Critic 启动失败（cwd 不存在、权限拒） | log error, arbiter 按"critic 空 CE + score_diff 判"放行当轮，记 warning |
| Critic hang（idle>5min 或 total>10min） | kill session, 视同本轮无 ce, arbiter 用剩余信号判 |
| Critic 输出 malformed JSON | 重试 1 次；再失败当轮视为 critic 空 CE + score=planner 一致 |
| Critic tools 越权（试 edit/write） | PreToolUse hook 拦截 + log, 不中断 session |

### 6.2 Planner 异常

| 场景 | 处理 |
|---|---|
| Planner malformed（缺 mitigations / self_score） | 重试 1 次；失败 → force_pass + root_cause=`planner_malformed_after_retry` |
| Planner 卡 > 10min | kill + force_pass, root_cause=`planner_hang` |
| Planner plan 通过但 edit 阶段越界 | 不在 v126 scope（workspace_manager hook 处理）|

### 6.3 流程异常

| 场景 | 处理 |
|---|---|
| Counterexamples 只增不减 | 5 轮后 cap 触发 force_pass |
| 评分严重不对齐（planner=9 vs critic=1 反复） | 计入 score_diff 历史, force_pass root_cause 记录 |
| OSS 落盘失败 | retry 3 次, 失败 log error 不阻塞 subtask |

### 6.4 降级策略
- 全 round 对抗 loop 失败率 > 50% → 自动回落到不做对抗 + 大 warning
- 前端显示"对抗系统降级"提示

### 6.5 不处理（明确 YAGNI）
- Critic + Planner 认知合谋（双方共同盲区）→ 依赖 post-acceptance 捕获
- Counterexample 幻觉（critic 说有 CE 但实际没） → 按"当 CE 存在"处理, 误伤统计进 root_cause
- 网络分区（OSS/Redis 不可达） → sidecar 层已处理, 不新增 logic

---

## 7. Testing Strategy

### 7.1 Unit tests (`tests/test_plan_critique_*.py`)

1. Arbiter decision matrix: 每个 pass/loop/force 分支独立 case
2. Counterexample parser: malformed / 缺字段 / 空 array 容错
3. Planner prompt composition: 上轮 CE 正确塞入下轮
4. Snapshot 组装: acceptance 输出 → snapshot 转换

### 7.2 Integration tests
5. Fake ClaudeRunner: malformed / hang / 5 轮 force 三场景
6. 真实 E2E（可选）: 固定 fixtures 跑完整 pipeline

### 7.3 回归测试
- R1 skip 开关：R1 触发 plan-critique 次数 = 0

### 7.4 观察指标（post-ship 验证）
- **对抗 subtask 比例**：R2+ 100%
- **平均对抗轮数**：目标 ≤ 2
- **Force-pass 比例**：目标 < 20%
- **478 回归场景**：R2 之后 passed 数不再下滑

### 7.5 Merge 前 smoke checklist
- [ ] Arbiter unit tests 全绿
- [ ] Fake ClaudeRunner integration 全绿
- [ ] Staging 跑 3-subtask 小 round（force `_incremental_round=True`）
- [ ] Redis 事件流前端可见
- [ ] 降级策略手动触发过

---

## 8. Open Questions / Follow-ups

### 进入 plan 阶段要回答
- Planner prompt 加到 `agent_templates/_base.py` 的 SECTION_PLAN_CRITIQUE 还是独立 section？
- Critic skill 放在 `deploy/skills/plan-critique/` 下，和 `/verify` 同级？
- 对抗 score_diff 阈值默认值（总分 ≤ 2 / break_risk ≤ 1）是否全 round 固定 or 随 round 调？
- Regression playbook 的初始 pattern 从哪些 postmortem 里抽？（478 的 Gantt/TipTap 事件、335 的跨仓库 mv）

### 后续版本
- v127: 可能将文本对抗扩展为"minimal smoke replay"（选 N 个 passed reqs 抽样跑 playwright/curl）—— 取决于 v126 force-pass 比例是否偏高（> 20% 说明文本对抗不够硬）
- v128: critic 的 regression_playbook 自动从 postmortem 更新，形成闭环学习

---

## 9. Compatibility

- 向后兼容：`_incremental_round=False` 时 plan-critique 完全 skip，与 v125 行为一致
- 老 bundle 无 `plan-critique` skill 目录也能跑（检测 skill 存在才启用）
- Force-pass 落盘路径独立，不影响 acceptance report 主路径
