# HiveCore v103 — 检查器一致性 + 精准回归 + 跨轮栈锁 Brainstorm Design

**日期**：2026-04-19
**状态**：Approved (2026-04-19) — 待转 implementation plan
**范围**：v102 bundle 之后的 5 项结构性收敛问题
**起点证据**：v97/v98/v101 running ECI log 审计发现 7 项 v102 未覆盖的结构病；从中选出 5 项高 ROI + 低实施成本的打包 v103。余下 2 项（#1 Roundtable 路由失效、#7 UX/API 天花板）留 v104。

---

## 范围取舍

**v103（本 spec，5 项）**：直接拉分 + 检查器一致性 + 简单高危 bug
- 目标：让 v101/v98 这类"连 acceptance 都进不去"或"tech stack flip-flop"的 round 能正常推进，并让 v97 的精准 revert 能真正工作
- 每项均有 clear 根因 + 可验证的修法

**v104（未来 spec）**：Roundtable 路由重设 + UX/API 天花板深探
**v105+（未来）**：bug 清扫（P1.5 / P2.9 / P4.12 / P4.13 / P5.14 / P5.15）

**v103 显式不覆盖**：
- **"Agent 对 services.json 失聪"**（v98/v101 live log 反复出现）—— 这是"agent prompt 约束力"问题，和 #2 tech stack lock 是不同层级。留 v104 或单独 spec。
- **Fullstack issue 永久 defer**（v97 R4 10 个、v98 R1 20 个）—— 架构改动，留 v104。

---

## 问题 #3 · PreCheck ↔ CollectURLs 检测矛盾

### 根因（已在代码中验证）
- **PreCheck**（`orchestration/container_orchestrator.py:14009-14100`）iterate `consensus.get("repos")` 的 **consensus-declared 端口**，curl `http://localhost:{consensus_port}/`。
- **CollectURLs**（`:13032+`）读 `/workspace/shared/*.json` manifests + port scan，返回**实际 alive 的 service URL**。
- 当 agent 偏离 consensus port（约定 8000 实际启到 3014）：
  - CollectURLs 报 "alive at 3014" ✓
  - PreCheck curl :8000 失败 → `port_unreachable` ✓
  - 两者各自正确，但 log 里并排出现制造"矛盾"感

### 候选修法
- A. PreCheck 改读 CollectURLs 实际端口（放弃 drift 检测）
- **B. Drift-aware PreCheck**：`port_unreachable` 前先查 CollectURLs，若该 service 在 X 端口 alive → 改报 `port_drifted from 8000 to X`（非致命，signal agent migrate）；仅当 CollectURLs 也 empty 才报真 `port_unreachable`
- C. 合并 PreCheck + CollectURLs 为单一 `_service_health_check`（大重构）

### 推荐：**B**
- 保留 consensus 锁定意图（drift 本身是个 bug，不自愈）
- 错误消息更 actionable：agent 知道服务在 X 端口，能 `fuser -k X && 迁到 8000`
- 实施小：`_pre_acceptance_check` 里失败分支多调一次 `_collect_agent_service_urls` 即可

### Trade-off
- 多一次 CollectURLs 开销（sub-second，可忽略）
- Agent 仍可能不遵守 migrate 建议（属于 v104 "agent 对 services.json 失聪" 范围）

---

## 问题 #4 · Regression hint extraction 精准 revert 失效

### 根因
`_revert_regressed_files`（`:5728-5824`）用两个 regex 抽 hint：
- URL 路径 `/[\w\-]+(?:/[\w\-]+)+` 抓 `/api/v1/foo`
- 文件后缀 `.py/.ts/.tsx/.js/.jsx/.vue/.mjs/.cjs`

当 prev `per_req[rid].reason` 是泛化文本（"requirement did not meet standards", "approach inconsistent"）— 两个 regex 都抓不到 → `No endpoint/file hints extractable from 9 regressed reqs` → `skipping per-file revert`，只能整仓 revert。

### 候选修法
- A. 扩大 regex（类名、类/函数名、中文术语、配置键）
- B. 从 `per_req[rid].subtasks` 字段反查 file ownership
- **C. 从 `action_items` 继承 `affected_files` 字段**：action_items 生成时已有 agent owner / affected file 映射，直接用

### 推荐：**C**
- `action_items` 是 acceptance 阶段既有产物，字段齐全
- 比扩 regex 更精准（regex 是字符串匹配，action_items 是结构化）
- 实施：`_revert_regressed_files` 输入增加 `action_items` 参数，优先从 items.affected_files 取，regex 降为 fallback

### Trade-off
- 依赖 `action_items` 字段完整性（现状：v97 R4 10 个 fullstack action 可能无 affected_files）
- Fullstack/no-owner action 仍然抓不到 → 这部分仍旧 regex fallback

---

## 问题 #2 · Tech stack 跨轮 lock

### 历史脉络（已 git archaeology）
- `f9299704 (2026-02-24)` 加 `_infer_tech_constraints()` 在 `execution/hivecore_runner.py:286` — LLM 从 requirement 推断技术栈 → 注入 task graph，**仅 initial round 一次**
- `project_memory.tech_stack` 字段存在（`_spec.py:123`、`_debug.py:430`），但**从未被 Consensus 读取**（MEMORY.md 记录 blueprint_enhancer "存在但未使用"）
- 每轮 Consensus `auto_partitioned` 时**重新选栈**，不参照 prev round
- 结果：v98 R1 Node/Express → R2 Java/SpringBoot；v101 R1 react → R2 vue3 → R3 react

### 候选修法
- A. 扩展 `services.json` 增加 `stack` 字段（已有 port / service 名）
- **B. 独立 `/workspace/shared/tech_stack.lock` 文件**：R1 Consensus 决定栈后写入，R2+ Consensus prompt **硬约束**"previously decided: X, DO NOT change without explicit human override"
- C. DB `ExecutionRound.tech_stack` 或 `Project.locked_tech_stack`（需 migration）

### 推荐：**B**
- 零 migration、零 services.json schema 改动
- Lock 文件和 Consensus prompt 是单一责任，易于打开/关闭此特性
- 若后续发现 agent 有合理理由 override，删除 lock 文件即可（测试场景有用）

### Trade-off
- Lock 文件只在 round 间 persist，新 round 启动时如果 workspace 被清空会丢失（需确认 shared_dir 生命周期）
- Agent 仍可能在 plan 里写不匹配的栈（但 R4.5a stack override 会 catch）

---

## 问题 #5 · Orphan rescue 按字符迭代 bug

### 根因（已定位）
`container_orchestrator.py:10809`：
```python
new_sts = plan_data.get("subtasks", [])
```
当 LLM 返回 `subtasks` 为字符串（偶发格式异常）而非 list：
- `new_sts` 是 str
- `for st in new_sts:`（line 10815）按 **char** 迭代
- 每 char 进 `isinstance(dict)` 守卫（line 10820）→ log warning
- v98 log 出现 1953 行 `skip non-dict subtask entry: 'X'` = 字符串长度

### 修法
一行：line 10809 后加
```python
if not isinstance(new_sts, list):
    logger.warning("Orphan rescue: plan_data.subtasks is %s, skip",
                   type(new_sts).__name__)
    continue
```
短路整段循环，不再按 char 迭代。

### Trade-off
- 极低风险
- 丢失该 agent 的 orphan rescue 数据，但原本也只是日志污染 → 实质无功能

---

## 问题 #6 · Java 包路径中文字符 sanitization

### 根因
v98 spec 含"loan 超市"，Consensus 把 project_name 原样拼接到 Java package path：`com.loan 超市.BackendApplication`。
- Java package spec 不允许中文字符 + 空格
- `mvn compile` 必死
- Consensus 阶段无 ASCII-safe 转换

### 候选修法
- A. Consensus 检测到 Java repo 时对 project_name 做 pinyin 转换（需引入 `pypinyin` 依赖）
- **B. ASCII fallback slug**：非 ASCII 字符 → `_` 或 md5 短 hash，`loan 超市` → `loan_xxx` 或 `loan_cs`
- C. Consensus prompt 里硬编码"Java/Kotlin repo 的 project_name 必须是 ASCII"

### 推荐：**B + C 组合**
- B 是代码层 sanitize，Consensus 生成 Java repo 时自动处理
- C 是 prompt 层 hint，让 LLM 主动避免
- 双保险

### Trade-off
- pinyin 更可读但加依赖（Aliyun mirror 可能慢）
- slug 更简单但可读性差（`loan_cs` 不如 `loan_supermarket`）
- 考虑：v103 选 slug；v104 若需要可升级 pinyin

---

## 实施顺序（推荐）

1. **#5 Orphan rescue str guard** — 1 行，先做，作为 warm-up
2. **#6 Java pkg sanitization** — 小函数，consensus 接入
3. **#4 Regression hint extraction** — 重写 `_revert_regressed_files`，加测试
4. **#3 PreCheck drift-aware** — 改 `_pre_acceptance_check`，加测试
5. **#2 Tech stack lock** — 最复杂，涉及 Consensus prompt + 文件 IO + Round 间状态

分 5 个独立 commit。Backend repo 为主，deploy repo 不涉及。

---

## 测试策略

| 项 | 测试类型 |
|---|---|
| #5 | unit: `_orphan_rescue_merge_subtasks` str vs list vs dict |
| #6 | unit: `_sanitize_java_pkg("loan 超市")` → valid Java pkg |
| #4 | unit: `_revert_regressed_files(action_items=...)` 抽 affected_files |
| #3 | unit: `_pre_acceptance_check` mock CollectURLs → drift detection branch |
| #2 | unit: Consensus prompt 含 tech_stack.lock 内容；integration: 两轮 Consensus 不 flip |

---

## 非目标 / 延期

- Agent 对 services.json 失聪（v98/v101 反复出现 Supervisor 端口漂移警告但 agent 不改）→ 独立 v104 item
- Fullstack no-owner issue 永久 defer → v104 Roundtable 路由重设
- UX/API 独立天花板 → v104 UX/API 深探（需要 log 数据驱动）

---

## 自审（spec self-review）

- **Placeholder 扫描**：无 TBD / TODO
- **内部一致性**：各项独立实施，不交叉修改同一函数
- **Scope check**：5 项共涉 ~400-600 行代码改动，单一 bundle 可承载
- **歧义检查**：每项明确"推荐方案 + trade-off"，无多解读空间
- **关联**：v102 P0.2 stack override 是 R4.5a 的 fallback；v103 #2 stack lock 是 R1 的 input（互补，不重复）
