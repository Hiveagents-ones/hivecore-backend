# 前后端 Round 进度对账走查 Spec

**Goal**: 一次性手工走查,排查前端展示与后端框架进度是否一致、前端是否丢消息。产出一份对账报告 + bug 清单。

**Scope**: 整个 HiveCore round 流程(从用户提交需求到 round 完成),13 个取证节点。覆盖阶段切换、高频事件中段、用户操作干扰、异常路径四类风险场景。

**Non-goals**:
- 不写自动化脚本(YAGNI,一次性走查)
- 不修复发现的不一致问题(本 spec 只输出 bug 清单,修复另立计划)
- 不补足办公室缺失的阶段指示器(已在另一处讨论,延后)

---

## 走查方式

跑两个 round:

1. **常规 round** — 简单需求(如"写一个 todo 列表"),预计第一轮验收通过。覆盖节点 A1-A6 + B1-B3 + C1-C3。
2. **复杂 round** — 故意提交难度偏高的需求(如"做一个支持多用户、协作编辑、实时同步的看板"),预计第一轮验收不通过,触发 inner_round 2。覆盖节点 D1。

两个 round 在 staging 环境(`bittest.yisuitec.com`)执行。

## 取证产物

每个节点产出一份目录:

```
recon-{round-id-short}/
└── {nodeId}/                    # 如 A1, A2 ...
    ├── frontend-{location}.png  # 1 张或多张截图,location = home / round / workspace
    ├── backend-state.json       # 后端 dump(Redis history slice + DB snapshot)
    └── notes.md                 # 对账结论:一致 / 差异:XXX
```

完整走查输出:`recon-{round-id-short}/REPORT.md` — 汇总 13 个节点的对账结论 + bug 清单(差异条目 → 复现步骤 → 严重程度)。

## 判定标准

**一致**:每个后端 event(或状态)在前端都有对应 UI 反映,且时序、计数、字段值均吻合。

**差异**:
- **丢失**:后端发出但前端未渲染(SSE 没收到 / reducer 漏处理 / UI 没更新)
- **错乱**:前端渲染但顺序、数量、字段错(并发吞消息 / 状态回跳)
- **滞后**:前端最终渲染正确但延迟超过 5 秒(用户体感卡顿)
- **重复**:同一事件被前端渲染多次(重连后 backfill + 实时双发)

每条差异在 `notes.md` 标记严重程度:
- **P0**: 影响 round 是否能完成(状态机错乱、阻塞 UI)
- **P1**: 用户感知缺失(关键信息丢失但 round 仍跑完)
- **P2**: 不影响功能但体验差(轻微滞后、计数偏差)

---

## 节点矩阵

### A 组 · 阶段切换(6 个)

#### A1. 用户点"确认开始" → 跳转 `/round/:roundId`

**触发时机**:HomeV2 的 CouplingModule 点击"确认开始",`useLaunchSequence` 跑完 `startExecution` → `navigate('/round/{roundId}')`。

**前端截图**:
- 点击前:HomeV2 主页面
- 跳转后立即:会议室首屏(`/round/:roundId`)

**后端 dump**:
```bash
# 数据库:本轮 round 状态
ssh aliyun-staging "sudo -u postgres psql hivecore_staging -c \
  \"SELECT id, status, created_at, manager_agent_id FROM execution_round WHERE id='{round_id}';\""

# Redis:本轮 stream history 首 10 条
ssh aliyun-staging "redis-cli -n 1 LRANGE stream_events:{round_id} 0 9"
```

**对账重点**:
- 跳转期间的 SSE event(如 `execution_started`)是否被前端订阅到?Centrifugo history 能否回填?
- 会议室首屏渲染时,圆桌座位是否就位(Manager + 团队成员)
- 数据库 `status=running` 与前端"已启动"提示是否一致

---

#### A2. R5 各自规划结束 → executing 开始(任务实际派发)

**触发时机**:Manager 在 R5 阶段产出每个 Agent 的子任务清单,sidecar 开始执行第一个 tool_call。

**前端截图**:
- 会议室:R5 决策面板(任务清单出现)
- 立即切到办公室:任务列表 + 甘特图第一根 bar

**后端 dump**:
```bash
# AgentTaskItem 首次入库时刻
ssh aliyun-staging "sudo -u postgres psql hivecore_staging -c \
  \"SELECT id, agent_id, status, created_at FROM agent_task_item \
   WHERE round_id='{round_id}' ORDER BY created_at LIMIT 20;\""

# Redis history 中 task_started / tool_called 首条
ssh aliyun-staging "redis-cli -n 1 LRANGE stream_events:{round_id} 0 50 | grep -E 'task_started|tool_called'"
```

**对账重点**:
- 圆桌→办公室切换时,R5 产出的任务清单是否在办公室同步显示
- 第一个 `tool_called` 与甘特图首根 bar 出现时间差(应 < 2s)

---

#### A3. 所有 Agent 任务 done → `merging` 阶段开始

**触发时机**:全部 `AgentTaskItem.status=completed`,后端进入 merge PR 阶段。

**前端截图**:
- 办公室:Agent 列表(全部应 done)+ 甘特图(全部 bar 应收尾)+ 任务图

**后端 dump**:
```bash
# phase=merging 事件
ssh aliyun-staging "redis-cli -n 1 LRANGE stream_events:{round_id} 0 -1 | grep -E '\"phase\":\"merging\"'"

# 此时数据库状态
ssh aliyun-staging "sudo -u postgres psql hivecore_staging -c \
  \"SELECT status, COUNT(*) FROM agent_task_item WHERE round_id='{round_id}' GROUP BY status;\""
```

**对账重点**:
- **确认 memory `roundtable_scope` 中提到的"merging 静默"问题** — 办公室在 merging 阶段是否真的什么 UI 都不显示
- 后端发出 `merging` event 期间办公室停留多久;用户是否会以为 round 卡死

---

#### A4. `merging` 完成 → `acceptance_prep` 开始(验收启动)

**触发时机**:merge 完成,AcceptanceValidator 启动第一幕。

**前端截图**:
- 同一时刻截两张:
  - 会议室:AcceptanceDrawer 应弹出,ActPrep 进入 deploying
  - 办公室:Agent 列表仍 done,但**无任何验收提示**(已知缺口)

**后端 dump**:
```bash
# accept-main 系列事件起点
ssh aliyun-staging "redis-cli -n 1 LRANGE stream_events:{round_id} 0 -1 | grep -E 'accept-main|acceptance_prep'"
```

**对账重点**:
- AcceptanceDrawer 弹出时机与 `acceptance_prep` event 发出时机差 < 2s
- 用户停在办公室时验收开始有无任何视觉提示(预期答案:**没有**,这是已知 P1)

---

#### A5. `acceptance_scoring` → `acceptance_done`

**触发时机**:LLM 评分完成,5 幕走到末尾。

**前端截图**:
- ActScoring 进入 → ActReport 显示分数

**后端 dump**:
```bash
# AcceptanceResult 入库
ssh aliyun-staging "sudo -u postgres psql hivecore_staging -c \
  \"SELECT round_id, inner_round_number, passed, score, per_req FROM acceptance_result \
   WHERE round_id='{round_id}' ORDER BY created_at DESC;\""
```

**对账重点**:
- per_req JSON 包含的需求数 vs 前端 ActReport 显示的需求条数
- 后端 `score` 字段 vs 前端 Scoreboard 显示分数
- `passed` 标志位 vs ActReport "通过/不通过"显示

---

#### A6. `acceptance_done` → `uploading` → `completed`

**触发时机**:验收通过后,deliverable 上传 S3,round 标记完成。

**前端截图**:
- ActReport 完成态
- 三个 tab 依次:会议室 / 办公室 / 办公桌(disabled)

**后端 dump**:
```bash
# round 终态
ssh aliyun-staging "sudo -u postgres psql hivecore_staging -c \
  \"SELECT id, status, deliverable_url, completed_at FROM execution_round WHERE id='{round_id}';\""

# 最末 SSE events
ssh aliyun-staging "redis-cli -n 1 LRANGE stream_events:{round_id} -10 -1"
```

**对账重点**:
- `deliverable_url` 是否在前端可见(哪个 tab 展示?)
- 办公桌仍 disabled,这是预期还是漏了(memory 显示是预期)
- round_completed event 与 UI 切换时机

---

### B 组 · 高频事件中段(3 个)

#### B1. R3 综合期间(Manager 高频 thinking_delta)

**触发时机**:R3 阶段 Manager 在生成"综合 brief",每秒数十条 thinking_delta + collaboration_message。

**前端截图**:
- 会议室聊天流(Manager 发言区域)— 至少录制 30s 时间段截 3 张

**后端 dump**:
```bash
# 时间窗内 agent_thinking 事件计数
ssh aliyun-staging "redis-cli -n 1 LRANGE stream_events:{round_id} 0 -1 | grep -c 'agent_thinking'"

# ProjectDecision 入库时刻
ssh aliyun-staging "sudo -u postgres psql hivecore_staging -c \
  \"SELECT round_id, stage, created_at, LENGTH(content) FROM project_decision WHERE round_id='{round_id}';\""
```

**对账重点**:
- 后端 thinking_delta 总条数 vs 前端实际渲染的 token 流长度(允许 token 合并,但不应丢字)
- 高频 delta 期间 UI 是否卡顿或跳行

---

#### B2. parallel coding 中段(2-3 Agent 并发 tool_call)

**触发时机**:executing 阶段进入 parallel coding,2-3 个 Agent 同时跑 tool。

**前端截图**:
- 办公室甘特图(应有多根 bar 并行)
- Agent 列表(多个 Agent working)

**后端 dump**:
```bash
# 并发时段的 tool_called 时序
ssh aliyun-staging "redis-cli -n 1 LRANGE stream_events:{round_id} 0 -1 | \
  grep 'tool_called' | head -50"
```

**对账重点**:
- Agent 状态切换序列是否单调(waiting → working → done,不应回跳)
- 并发 bar 数 vs 后端同时 running 的 AgentTaskItem 数

---

#### B3. ActUX 多页面 Playwright 期间

**触发时机**:验收 ActUX 在轮询 deliverable 多个页面,频繁 screenshot_captured。

**前端截图**:
- AcceptanceDrawer BigScreen 截图轮播 — 录屏 1 分钟覆盖完整 ActUX

**后端 dump**:
```bash
# screenshot_captured 事件数
ssh aliyun-staging "redis-cli -n 1 LRANGE stream_events:{round_id} 0 -1 | grep -c screenshot_captured"

# S3 中实际上传的截图数
aliyun oss ls oss://test-hives/acceptance-screenshots/{round_id}/ --endpoint oss-cn-hangzhou.aliyuncs.com
```

**对账重点**:
- 后端 screenshot_captured event 数 = S3 截图数 = BigScreen 轮播张数(三者必须一致)
- 截图 URL 是否能加载(no 403/404)

---

### C 组 · 用户操作干扰(3 个)

#### C1. F5 刷新(executing 中段)

**操作**:executing 中段(约 60% 进度),在办公室按 F5。

**前端截图**:
- 刷新前:办公室完整状态(Agent + 甘特图 + 任务图)
- 刷新后 ~ 3s:同位置截图

**后端 dump**:
```bash
# 刷新瞬间的数据库快照
ssh aliyun-staging "sudo -u postgres psql hivecore_staging -c \
  \"SELECT a.id, a.status, a.started_at, a.completed_at FROM agent_task_item a WHERE round_id='{round_id}';\""

# Redis history 当前总长度
ssh aliyun-staging "redis-cli -n 1 LLEN stream_events:{round_id}"
```

**对账重点**:
- 刷新前后甘特图是否完整重建(已 done 的 bar 不能丢)
- Agent 列表状态、任务图节点状态是否回到刷新前
- backfill 完成耗时(应 < 5s)

---

#### C2. 切 tab(办公室 ↔ 会议室)

**操作**:executing 中段,从办公室切到会议室,停留 30s,切回办公室。

**前端截图**:
- 切换前(办公室)
- 切换瞬间(会议室刚加载)
- 30s 后(会议室稳定态)
- 切回后(办公室)

**后端 dump**:
```bash
# 切换期间是否有 event 涌入
ssh aliyun-staging "redis-cli -n 1 LRANGE stream_events:{round_id} -20 -1"
```

**对账重点**:
- 切换瞬间是否丢消息(两个页面共享 channel,但订阅可能时机不同)
- 回切办公室后,期间发生的事件是否仍能在 UI 体现(甘特图新 bar、Agent 状态变化)

---

#### C3. F12 Network Offline → Online

**操作**:executing 中段,F12 切到 Network → 设置 Offline,等 15s,再恢复 Online。

**前端截图**:
- Offline 前
- Offline 中(应有断线提示 banner)
- 恢复 Online 后(应自动重连 + backfill)

**后端 dump**:
```bash
# 断开期间在后端发生的事件
ssh aliyun-staging "redis-cli -n 1 LRANGE stream_events:{round_id} -30 -1"
```

**对账重点**:
- 是否显示重连 banner(memory `roundtable_scope` 提到 G1 已加)
- 重连后 backfill 是否补齐期间事件
- 是否有重复事件(backfill + 实时双发)

---

### D 组 · 异常路径(1 个)

#### D1. 验收不通过 → 进入 inner_round 2

**触发时机**:复杂 round 第一轮验收 `passed=false`,自动重试。

**前端截图**:
- inner_round 1 的 ActReport(不通过显示)
- inner_round 2 启动瞬间(AcceptanceDrawer 应重置或显示新轮)
- inner_round 2 进行中的 BigScreen

**后端 dump**:
```bash
# AcceptanceResult 多条记录
ssh aliyun-staging "sudo -u postgres psql hivecore_staging -c \
  \"SELECT inner_round_number, passed, score, created_at FROM acceptance_result \
   WHERE round_id='{round_id}' ORDER BY inner_round_number;\""

# 切换时刻的 SSE events
ssh aliyun-staging "redis-cli -n 1 LRANGE stream_events:{round_id} 0 -1 | grep -E 'inner_round|acceptance_done'"
```

**对账重点**:
- 前端是否清掉 inner_round 1 的旧数据(Scoreboard / per_req / BigScreen 截图)
- BigScreen 截图是否串轮(显示了上一轮的截图)
- ProgressDots 是否回到 act 1

---

## Spec 自审

**Placeholder 扫描**:无 TBD。

**一致性**:13 个节点 = A 组 6 + B 组 3 + C 组 3 + D 组 1 ✓ 与开篇 Goal 一致。

**Scope**:不写自动化 / 不修 bug 已明确划入 non-goals。

**Ambiguity**:"差异"四类(丢失/错乱/滞后/重复)+ 严重程度 P0/P1/P2 已显式定义,判定标准无歧义。

---

## 后续

本 spec 即 deliverable —— **不进入 writing-plans 阶段**,因为产物是手工走查清单 + 对账报告,无需代码实现。

走查完成后,bug 清单会以另一份独立 spec 立项,逐条修复。
