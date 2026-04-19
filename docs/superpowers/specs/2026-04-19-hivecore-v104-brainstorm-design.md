# HiveCore v104 — Roundtable 路由重整 + 接口对齐强制 Brainstorm Design

**日期**：2026-04-19
**状态**：Draft v2（根因修正后重写）— 待用户 review
**范围**：v103 未覆盖的 2 项架构级收敛问题，来自 v97/v98/v101 running log 审计

---

## 修正说明（v1 → v2）

原 v1 把 **#7 "UX/API 分数天花板"** 列为根因不明的独立问题。重新读 `_acceptance.py:_recalculate_score` 后确认——**天花板不是 bug，是 scoring 的正确 clamp 规则**：

- `ux_score ≤ 0.40` 硬 clamp，由 `_ux_has_blocking_issues` 关键字匹配触发（空白页/编译错误/页面崩溃/无法访问/功能缺失/Console 错误）
- `api_score ≤ 0.30` 硬 clamp，由 `api_report` 里 ≥6 个 4xx/5xx 响应触发
- `overall ≤ 0.70` cap 当 `completion_ratio < 0.95`
- UX gate: `ux_score < 0.80` 则 status 不能 `passed`
- 权重公式：`0.5×ux + 0.3×api + 0.2×req`（prompt 里写 30% 是误导，代码实际 50%）

**这些 clamp 反映真实质量**——agent 的 admin 页面真的超时、真的有 4xx。**scoring 没问题，问题在上游**：agent **没修好**这些。

**真瓶颈是"接口对不齐"**（user 洞察确认）——frontend 调的路径 backend 没实现，payload shape mismatch。`_build_action_items` 已分类 `shared_contract` owner 但这些 item 被 defer 到 fullstack bucket（详见 #1），下轮 agent 看不到对应 fix 指令。

所以 v104 scope 调整：
- **#1 Roundtable 路由重整**（保留，但扩大范围涵盖 shared_contract routing）
- **#7 替换为 Contract drift 检测 + 强制对齐**（新）

---

## 问题 #1 · Fullstack/shared_contract 动作失效

### 实证
- v97 R4 defer 10 fullstack action
- v98 R5 defer 10 个，R6 再重复
- `action_items: 5 total (backend=0 frontend=0 contract=0 fullstack=5)` — 每轮都这样

### 根因
**两条 defer 路径**：

1. **`_run_roundtable`** (`_acceptance.py:770-909`)：
   - `per_req` 失败 → 尝试 `rdata.get("file")` + `git blame` 找 agent_id
   - 找不到 → `deferred.append(issue)`
   - 每 agent 截 5（`K_PER_AGENT = 5`），超出也 defer

2. **`_build_action_items`** (`_acceptance.py:3715-3855`)：
   - 先扫 `api_report` 里的 `404/POST /api/xxx` 提取 `backend add_route` items
   - 扫 `INVALID_PARAMS / 缺少必填字段` 提取 `shared_contract` items
   - 最后扫 `per_req` 失败未被前两步覆盖的，`owner: "fullstack"`
   - 整个文件只有前两步能生成非 fullstack owner — **per_req 失败几乎总落 fullstack**

**共同病根**：
- LLM 的 per_req JSON 几乎不给 `file` 字段（只给 reason 文字）
- git blame 失败率高（agent clone 未推送时 blame 到 root commit）
- `_build_action_items` 对 `per_req` 失败没有 owner resolution 逻辑，全部扔给 fullstack
- 下轮 fix round 拿到一堆 fullstack item，每 agent 都以为"不归我"

### 候选修法
- **A. File ownership map from consensus.repos** — consensus 已有 `repos[].agents`，构造 `{file_pattern → agent_id}` 映射，file_hint 匹配即 route（v103 tech_stack.lock 已让 repos 信息更稳定）
- **B. acceptance prompt 强制 per_req.owner 枚举** — 要求 LLM 输出 `owner: "backend"|"frontend"|"design"|"shared_contract"|"fullstack"` 必填
- **C. shared_contract 专用处理** — `_build_action_items` 生成的 `shared_contract` item 不再和 fullstack 同 bucket，直接 push 给**双方 owner**（frontend+backend），prompt 说"这是双方都要改的契约项"

### 推荐：**A + B + C 组合**
- A：确定性，依赖 consensus 数据（v103 栈锁后可靠）
- B：prompt 层强制，与 A 独立互补
- C：把最常见的 contract drift 问题从 "no-single-owner defer" 转为 "dual-owner execute"

---

## 问题 #7 · Contract drift 检测 + 强制对齐（重写）

### 实证
- v97 R4 API=43% ← ≥6 个 4xx/5xx 触发 `api_score ≤ 0.30` cap
- v97 backend agent 09:45 修 `/api/v1/policy` INTERNAL_ERROR，但 frontend 可能调的是 `/api/policy`（不带 v1 前缀）
- v98 action_items 每轮 `contract=0`，但实际有大量 `shared_contract` 问题被吞到 fullstack
- v102 smoke 前端调 `/api/share/track` 但 backend 实现 `/api/shares/track`（单复数 drift）

### 根因
**现在的机制**：
- `_build_action_items` 扫 `api_report` 找 `404 METHOD /api/xxx` → `backend add_route`
- `shared_contract` 来源：`INVALID_PARAMS / 缺少必填字段` 文字

**缺的机制**：
- **无人扫描** frontend 代码里 `fetch('/api/xxx')` / `axios.get('/api/xxx')` vs consensus 声明的 api_contracts
- **无人扫描** backend 代码里 `app.get('/api/xxx', ...)` vs consensus 声明的 api_contracts
- 导致 contract drift 只能靠 api-validation curl 失败后被动发现，不能主动拒绝不对齐的 plan

### 候选修法
- **A. Contract compliance scanner**：在 `_pre_acceptance_check` 里新增一步，grep frontend `fetch|axios\.(get|post|put|delete|patch)` 提取 URL → 和 consensus `api_contracts` 对比 → 未匹配的直接 emit `contract_drift` issue（非致命但强引导修复）
- **B. Agent plan 里强制声明 contract conformance**：plan 的 subtask 如果涉及 API，必须写 `implements_contract: "<contract_id>"` 字段
- **C. Contract 文档驱动 codegen**：由 consensus 生成 TypeScript types / Python pydantic models，agent 必须从生成文件 import（强约束）

### 推荐：**A 一期 + B 二期（v105）**
- A 立刻可做：grep 是 cheap 操作，`api_contracts` 已有结构化数据
- B 需要改 plan schema，兼容性风险大，延期
- C 是真正的根治但工程量 1 人周+，不适合 v104

**实施形态**：
```python
def _check_contract_drift(
    repos_dir: str,
    api_contracts: list[dict],
) -> list[dict]:
    """
    Scan frontend source for HTTP calls; verify every URL is
    present in declared api_contracts.  Return drift issues.
    """
    declared_paths = {c["path"] for c in api_contracts if c.get("path")}
    frontend_calls = []  # regex find: fetch('/api/...') etc.
    drift = []
    for url in frontend_calls:
        if url not in declared_paths:
            drift.append({
                "type": "contract_drift",
                "detail": f"frontend calls {url} but not in contracts",
                "owner": "shared_contract",
            })
    return drift
```

集成点：`_pre_acceptance_check` 返回 `issues` list，contract_drift 作为新 issue type，Supervisor 消息同步告知 agent。

---

## 实施顺序

1. **#1 A** — file ownership map（半天）
2. **#1 C** — shared_contract dual-owner routing（半天）
3. **#1 B** — acceptance prompt owner 枚举（prompt + test）
4. **#7 A** — contract drift scanner（1 天）
5. 打 v104 bundle，观察 3-5 轮分数变化

---

## 非目标 / 延期

- `#7 B`（plan 强制 contract conformance 字段）→ v105
- `#7 C`（contract codegen）→ v106+
- Agent 对 services.json 失聪 → v105（独立于 contract）
- UX blocker scoring 公式调整 → **明确不做**（scoring clamp 本身反映真实质量，不是 bug）

---

## 验证指标

- v97 后续轮次 `action_items: contract=X frontend=Y backend=Z fullstack=W`，W 应 < 5（原来 10）
- `contract_drift` issue type 首次出现在 PreCheck issues list
- R4.5a stack override / R5.5 file conflict 不再伴随 contract 相关 fullstack defer

---

## 自审

- 根因修正后，#7 从"天花板"变为"接口对不齐"，与 user 洞察一致
- #1 + #7 互补：#1 fix 已有 action_items 的 routing，#7 让更多隐藏 contract 问题浮出
- Scope：2 个问题 + 总共 6-7 个 sub-task，单 spec 可承载
- 歧义：明确列 non-goals（UX clamp 不动 / codegen 延期）

---

**请 review 这份 v2 spec。OK 我就进 writing-plans 生成 v104 implementation plan。**
