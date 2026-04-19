# HiveCore v108 — Contract Drift Death-Loop & Action-Items Routing Fix

**日期**：2026-04-20
**状态**：Draft v1 — 待用户 review
**范围**：根治 v107.0 暴露的 2 个结构性 bug

---

## 背景：v107.0/v107.1 smoke 暴露的两个根因

### B1 · Contract drift 死循环（v107.0 R1/R2 实证）

```
R1 (57 min exec): PreCheck: 7 undeclared URL(s) → micro-fix 7→7 (no progress)
                  → env_failed early exit → Round 1 scored 0%
R2 (72 min exec): PreCheck: 6 undeclared URL(s) → micro-fix 6→6 (no progress)
                  → env_failed early exit → Round 2 scored 0%
R3 刚启动
```

**根因**：
1. Consensus 阶段 Manager 写的 `api_contracts.json` 只列需求显式 endpoint，agent 实现时必然发现需要新 endpoint（admin/error-report/public-key 等辅助 URL）
2. Agent 专注写 `fetch('/api/xxx')` 代码，不主动维护 `api_contracts.json`
3. `_pre_acceptance_check` micro-fix 尝试 LLM 补齐但**0 效果**（prompt 或 权限/路径 bug）
4. 凡 drift 不为 0 就 `env_failed` → skip LLM acceptance → 从未拿到真实评分

**结果**：
- R1/R2 2h+ 没产出任何 acceptance 分数
- v104 T1 file-ownership-map 在 multi-agent 场景**完全无数据验证**
- Round 可能要跑 7+ 轮才能手动修完 contract drift（agent 每轮修 1 个）

### B2 · Action items "fullstack" bucket 吞万物（v107.1 实证）

```
v107.1 R1 acceptance:
  Action items generated: 14 total (backend=0 frontend=1 contract=0 fullstack=13)
  Roundtable: 13 issue(s) deferred to next round (fullstack / no single owner)
```

**根因**：
1. Acceptance LLM 的 `submit_requirements` tool 的 `owner` 字段是 optional —— LLM 偷懒给 "fullstack"
2. Owner resolution chain 里 "fullstack" 是 default fallback，不是 last resort
3. `file_path` 字段缺失 → file-ownership-map 无法匹配具体 agent

**结果**：
- Single-agent (491) 92.9% fullstack — 无害（唯一 agent 承担）
- Multi-agent 场景 (v107.0) 可能同样严重，file-ownership 形同虚设

两个 bug **强相关**：B1 让 acceptance 跑不通 → B2 数据都没有。

---

## 设计：6 项改动

### T1 · Code agent plan 强制注入 integration verify subtask

**What**：在每个 `code-frontend` / `code-backend` agent 的 plan 最后一步追加：
```
svc-start <role> $MY_SERVICE_PORT /workspace/<repo> <cmd> --port $MY_SERVICE_PORT

for p in $(jq -r '.paths[].path' /workspace/shared/contracts/api_spec.json); do
  rc=$(curl -s -o /dev/null -w '%{http_code}' http://localhost:$MY_SERVICE_PORT$p)
  [ "$rc" = "404" ] && echo "ROUTE 404: $p"
done

# 前端 agent：额外 curl 对方 service 的 health path
# 后端 agent：省略（自身就是被 curl 的一方）
```

**Where**：`_run_consensus` plan 生成后 + `_expand_graph_with_subtasks` 前。module-level helper `_inject_integration_verify_subtask(plans)`。

**Why**：contract drift 发现点从 "R1 end PreCheck"（~1h 后）提前到 "subtask fail"（实时）。

### T2 · CLAUDE.md 新 BLOCKING 规则

在 `deploy/orchestrator/agent-config/CLAUDE.md` BLOCKING RULES 第 6 条：

> **6. 写任何 `fetch('/api/xxx')` / `axios.get('/api/xxx')` 前，必须已经在 `/workspace/shared/contracts/api_spec.json` 的 `paths` 列表里声明该路径。** 未声明就 fetch = 违反合同 → PreCheck scanner 会 flag 进下轮 feedback。要加新 endpoint: 先 edit api_spec.json → 再写代码。

配合 v107.1 task-description recap 尾部重复此条。

### T3 · PreCheck contract drift 降级为 feedback

**改动**：`_pre_acceptance_check` 里，contract drift 即便 `micro-fix 修不好` 也**不 env_failed**：

```python
# before:
if issues and micro_fix_failed:
    return env_failed, skip_acceptance

# after:
if contract_drift_issues:
    log.warning(f"contract drift: {len(...)} — deferred to acceptance feedback")
    feedback_items.extend(contract_drift_issues)
    # continue to LLM acceptance
```

只有"真正阻塞"的问题（service 不可达、编译完全失败）才 env_failed。

**收益**：R1 直接跑 acceptance 拿真分数 + real action items。**代价**：LLM 可能给虚高分数（但有 UX/API cap 兜底）。

### T4 · Micro-fix debug + 真修 api_spec.json

**改动**：
1. 先在本地 log 级别调查当前 micro-fix 为什么 0 进展
   - 是 LLM 没调成功？
   - 是 LLM 输出但没 apply 到文件？
   - 是 file path 错？
2. 如果 prompt 问题：明确让 LLM **输出 file patch** 并由代码 `json.loads` 后 merge 写回
3. 如果权限问题：修 /workspace/shared/ 文件写入权限
4. 如果路径问题：print debug log 看实际文件

**Acceptance**：R1 之后 run PreCheck 看 micro-fix 是否能从 7→≤3 个 drift（至少修掉 50%）。

### T5 · Acceptance submit_requirements tool 强制 owner + affected_files（**去掉 fullstack**）

```python
"input_schema": {
    "type": "object",
    "properties": {
        ...,
        "per_requirement": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    ...,
                    "owner": {
                        "type": "string",
                        "enum": ["backend", "frontend", "ui", "contract"],
                        "description": "必须给具体角色。'跨角色' 不是有效选项：如果真跨角色，拆分成多个 per_requirement 条目。",
                    },
                    "affected_files": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "相对 workspace 的受影响文件路径列表（至少 1 个）",
                        "minItems": 1,
                    },
                },
                "required": ["requirement_id", "owner", "affected_files", ...],
            },
        },
    },
}
```

**关键变化**:
- `owner` enum **去掉 `"fullstack"`** — 强制 LLM 选一个具体角色
- `file_path` → `affected_files` 数组 — 允许多文件，为 T7 split 做基础
- LLM 不填 / 不合法 → retry 最多 3 次；仍不行 → fail acceptance 让下轮重试

**原因**：让 LLM 偷懒写 "fullstack" 的路径堵死，强制它至少猜一个具体角色。猜错了后续 T6 `affected_files` 验证能纠正。

### T6 · Owner resolution chain（**消灭 fullstack 路径**）

```python
def _resolve_owner(rdata, ownership_map, active_agents):
    llm_owner = rdata.get("owner")              # enum: backend/frontend/ui/contract
    files = rdata.get("affected_files") or []

    # Path 1: 按 affected_files 映射到具体 agent(s)
    agents_from_files = set()
    for f in files:
        aid = ownership_map.get(f) or _match_by_pattern(f, ownership_map)
        if aid: agents_from_files.add(aid)
    if agents_from_files:
        return list(agents_from_files)          # 可能 1 个或多个 → T7 split

    # Path 2: 按 LLM owner role 映射到 agent
    if llm_owner in ("backend", "frontend", "ui", "contract"):
        return _role_to_agent(llm_owner, active_agents)

    # Path 3: last resort —— round-robin across active agents
    # **不**走 fullstack bucket：那等于"没给任何人"
    return [_next_round_robin(active_agents)]
```

**核心差异**:
- **没有 fullstack return 路径** — 任何 item 都会映射到 ≥1 个具体 agent
- Path 3 是真正的 last resort：按 active agents 轮流分发，保证没有 agent "空置"

### T7 · Cross-agent 协作打标 + Manager-driven 分解（**不硬拆，交给 R2 Manager**）

**Why not 硬拆**：真跨 agent 的 item（前后端 schema 不匹配、跨 file 重构）不能简单"每 agent 做一部分"——会陷入"half-done states"：前端先改完后发现后端没跟上，或者多 agent 同时改 contract 造成冲突。**需要 leader/follower 协作 + dependency 排序**。

**Why T7 v2 work**：复用已有的 consensus + fine_dep 机制，不造新轮子。

```python
def _route_action_item(rdata, ownership_map, active_agents, manager_feedback):
    owners = set()
    for f in rdata.get("affected_files", []):
        aid = ownership_map.get(f) or _match_by_pattern(f, ownership_map)
        if aid: owners.add(aid)

    # Path 1: 单 owner —— 直接 push
    if len(owners) == 1:
        _push_to_agent_board(rdata, list(owners)[0])
        return

    # Path 2: 跨 agent —— 打标 + 交 Manager R2
    if len(owners) > 1:
        rdata["collaborative"] = True
        rdata["involved_agents"] = sorted(owners)
        manager_feedback.append(rdata)
        return

    # Path 3: 无 file 归属 —— 按 LLM owner role 映射
    role = rdata.get("owner")
    if role:
        _push_to_agent_board(rdata, _role_to_agent(role, active_agents))
        return

    # Path 4: last resort —— round-robin
    _push_to_agent_board(rdata, _next_round_robin(active_agents))
```

**Manager R2 prompt 新增指令**：
```
收到的 action_items 里，标 `collaborative: true` 的条目涉及多个 agent 协作。
对每一条这类 item，你必须在 per-agent plan 里：
1. 选一个 **leader agent**（通常是 contract owner / change 源头），由它先改
2. 为其他 involved_agents 产出 **follower 子任务**，描述要基于 leader 的改动做什么
3. 在 R5 fine_dep 阶段声明 follower → leader 的依赖，确保 follower 等 leader 完成后才启动
4. leader 完成后 `ask_peer` 通知 followers
```

**举例**：action item "用户登录 payload 前后端不一致"
```
affected_files: [
  "frontend/src/api/auth.ts",
  "backend/routes/auth.ts",
  "shared/contracts/api_spec.json"
]
→ _resolve_owner returns {frontend_agent, backend_agent}
→ collaborative=True, involved_agents=[frontend, backend]
→ Manager R2 输出:
    backend agent  subtask: 更新 auth route schema + edit api_spec.json
    frontend agent subtask: 等 backend done → 重写 fetch payload（fine_dep → backend）
```

**效果**：
- 跨 agent item 不会"落空"也不会"混乱执行"
- 利用已有 Manager consensus + fine_dep，不新增机制
- fine_dep 保证 leader 先 done，follower 等待

**失败模式**：Manager 分错 leader （例如把 frontend 当 leader 让它先改 contract） — **用 R4.5a reject 机制兜底**：reviewer 发现不合理可 reject plan 让 Manager 重分。

---

## 非目标 / 延期

- **TeamSelector LLM-driven routing** → v109（独立大工程，替代启发式 duty tag）
- **Contract codegen**（consensus 生成 TS types/OpenAPI）→ v110
- **Dashboard 前端部署** → 独立小 task 不占 v108 槽
- **Agent prompt 遵循度实时指标** → v109

---

## 验证指标

- **T1**: code agent plan 里最后一个 subtask 叫 `integration-verify-*`；若 contract 不全则 subtask fail
- **T3**: v108 smoke 的 R1 **能看到 `Acceptance result`** log（不是 `env_failed skip`）
- **T4**: micro-fix 至少修掉 50% 的 drift（7→≤3 或 6→≤3）
- **T5**: acceptance 打分日志里每条 `per_requirement` 有 `owner` ∈ enum + `affected_files` ≥1 条
- **T6**: `Action items generated` log 里 **fullstack=0**（enum 已禁）
- **T7**: `collaborative=true` action item 占比 ≥ 10%（真跨 agent 被识别），每个 collaborative item 在 fine_dep 中有 leader → follower 链，且没有 agent 独自承担 >60% action items

---

## 实施顺序

1. **T3**（半天）— 立刻救 v107.0 类似死循环
2. **T5 + T6 + T7**（1-1.5 天）— owner routing 重写（enum 去 fullstack + split cross-agent）
3. **T1**（1 天）— integration verify subtask 注入
4. **T2**（0.5 天）— CLAUDE.md 硬约束
5. **T4**（1-2 天，工期不定）— micro-fix debug

总计 ~4-6 天工期。

---

## 自审

- 核心 B1+B2 两 bug 都有对应改动 ✅
- T3 是最关键的"撒手锏"，没它 B1 一直卡死
- T1 是你提出的方向，放在最后一步（不是倒数第二）
- "谁先写听谁"问题通过 T2 明确：**先 edit contract 的人定**，不是先 fetch 的人
- scope 合理（单 spec，5 天可 ship）
- 非目标清晰（TeamSelector / Contract codegen 延期）

---

**请 review 这份 spec。OK 我进 writing-plans 生成 v108 implementation plan。**
