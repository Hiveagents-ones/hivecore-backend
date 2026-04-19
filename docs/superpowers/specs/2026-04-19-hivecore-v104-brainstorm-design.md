# HiveCore v104 — Roundtable 路由重整 + UX/API 分数天花板 Brainstorm Design

**日期**：2026-04-19
**状态**：Draft — 待用户 review
**范围**：v103 未覆盖的 2 项架构级收敛问题，来自 v97/v98/v101 running log 审计

---

## 为什么是 v104 而非 v103

v103 聚焦"快速拉分 + 检查器一致性"（5 项 localized 修法）。v104 两项都是**架构级 refactor**：
- #1 涉及 consensus/roundtable/fix_round 三个 phase 的数据流改造
- #7 涉及 acceptance scoring weight / UX ceiling 的根因分析（需要多 round 数据支撑）

单独立 spec 有助于：(1) 评估大改动风险；(2) 与 v103 隔离回滚能力；(3) 给 user review 足够的时间。

---

## 问题 #1 · Fullstack/no-single-owner issue 永久 defer

### 实证
- v97 R4 一次 defer 10 个 fullstack action
- v98 R1 一次 defer 20 个
- 每轮 defer 都累积到下一轮 consensus，agents 看到一堆"没有归属"的问题无所适从
- 最终结果：`action_items: 5 total (backend=0 frontend=0 contract=0 fullstack=5)` — **所有 item 归类到 fullstack**，每个 agent 都以为不归自己管

### 根因（已在代码中验证）
**两条 defer 路径**：

1. **`_run_roundtable` 路径** (`_acceptance.py:770-909`)：
   - 遍历 `per_req` 里 failed 的 requirement
   - 通过 `rdata.get("file")` + `git blame` 找 `agent_id`
   - 找不到 owner → `deferred.append(issue)`
   - 每 agent 截 5 个（`K_PER_AGENT = 5`），超出也进 deferred

2. **`_build_action_items` 路径** (`_acceptance.py:3715-3855`)：
   - `per_req[rid]` 失败 + 无明确 owner → 默认 `owner: "fullstack"`
   - 全都进 `by_owner["fullstack"]` → fix round consensus 收到一堆孤儿

**共同病根**：
- LLM 的 per_req JSON 往往缺 `file` 字段（只给 `reason` 文字）
- git blame 失败率高（agent clone 未推送时 blame 到 root commit）
- `_find_agent_for_requirement(rid)` fallback 只查静态 team_selections，不看最近实际修改

### 候选修法
- **A. File ownership map from consensus.repos** — consensus 已经知道 `repos[].agents` 哪个 agent 负责哪个 repo，导入为 `{file_pattern → agent_id}` 映射，file_hint 匹配即可 route
- **B. Require LLM 输出 owner 字段** — acceptance prompt 强制 `per_req[rid].owner: "backend"|"frontend"|"design"` 枚举
- **C. "fullstack" split** — 规定 fullstack issue 必须至少拆成 (contract 层 + 后端 owner + 前端 owner) 3 子 item

### 推荐：**A + B 组合**
- A：编程逻辑，准确但依赖 repos[].agents 完整性（T5 lock 后更可靠）
- B：prompt 层强制，LLM cheap to add
- C 非优：破坏 fullstack 语义（有些真的是跨栈协议决定，应该 defer）

**影响面**：`_acceptance.py` 三处 (prompt / _run_roundtable / _build_action_items)，中等风险

---

## 问题 #7 · UX/API 分数独立天花板

### 实证
v97 三轮：
- R1: UX=40%, API=60%
- R2: UX=65%, API=60%  ← best
- R4: UX=40%, API=43%  ← 回归

**独立于** v101 P0.2 (stack override) / v101 P0.3 (UX network cap) — 从未破 70%。

v98 R4: score=0.71, ux + api weight unknown but scoring 形成稳定 plateau。

### 根因假设（需要更多实证）

**假设 A · LLM 评分保守偏差**：
- `ux_score` 由 LLM 根据 validation report 文本判断
- LLM 看到任一 playwright 超时 / 404 → 打低分（保守策略）
- 有些 UX 实际可接受但报告带噪音 → 分数下探

**假设 B · UX validator 覆盖度不足**：
- playwright 脚本只测 happy path
- 负面场景 / 边缘页面不测 → UX 得分无法客观 calibrate
- `ux_score` 在 LLM 眼里 = "我测了的那些页面"/全部页面

**假设 C · API weight 偏低**：
- 从 line 2781 看 `ux_score weighs 30%` → 推测总分 = 0.3×UX + 0.7×rest
- 如果 UX=40, 其他=100，总分 = 82%；但实际 total=45-71% → 其他项（api/per_req）本身也有 ceiling

### 候选修法
- **A. UX LLM 评分 rubric 细化** — prompt 里加"每类指标给 0/50/100" 二值化，减少 LLM 主观打分方差
- **B. 增加 UX coverage 信号** — playwright 脚本 auto-generate 负面 case，UX 得分 = passed/(passed+failed)
- **C. 分数公式调整** — 看是否 API/UX 被其他项拖累，调整 weight
- **D. 打分 log 深度审计** — v104 先不动公式，先 instrument：记录每轮 UX/API 原始指标 → 分析 plateau 原因

### 推荐：**D 先做**（数据驱动）
- 在 `_recalculate_score` / scoring prompt 里 `logger.info` 每个子分数 + 理由
- 跑 3-5 轮收集数据
- 基于数据决定 v105 做 A/B/C

**不推荐直接上 A/B/C**：根因不明就改公式，容易左右为难；D 是 cheap precursor，加几行 log 即可。

---

## 实施顺序（推荐）

1. #7 D 方案（UX/API 打分 instrumentation）— 1-2 小时，纯加 log
2. #1 A 方案（file ownership map 导入）— 半天，改 _run_roundtable 的 owner resolution
3. #1 B 方案（prompt 强制 owner 字段）— 几行 prompt 改动 + per_req 验证
4. v104 打 bundle，收集 UX/API 数据
5. v105 根据数据再决定 #7 A/B/C

---

## 非目标 / 延期

- Agent 对 services.json 失聪 → v105（需要 agent prompt 约束力实验）
- v101 "感觉 PreCheck 和 CollectURLs 矛盾"的 UX 版本 → 待观察 v103 fix 效果

---

## 自审

- Placeholder 扫描：无 TBD
- 内部一致性：#1 和 #7 独立，互不冲突
- Scope check：#1 + #7 各一个独立 subsystem，单 spec 合理
- 歧义：#7 推荐 D（instrumentation）明确不是"最终修复"——是 v104 阶段性目标，v105 根据数据决定真正修法

---

**请 review 这份 spec，OK 我就进 v104 plan。如有调整告知。**
