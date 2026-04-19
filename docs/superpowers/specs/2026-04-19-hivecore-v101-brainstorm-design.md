# HiveCore v101+ Brainstorm Spec — Post-v100 Remaining 15 Issues

**Date**: 2026-04-19
**Scope**: 对 v100 bundle 之后仍未修的 15 项收敛问题逐一头脑风暴，给出根因 / 候选修法 / trade-off / 推荐项。划分 v101/v102/v103/v104 四个迭代。
**已做 baseline**：v97 17 项修复 + v98 stdbuf/全量 contract probe + v99 OSS log 废弃 + v100 svc-* supervisord helpers + 8 GiB sidecar

---

## 问题清单（15 项）按 v101→v104 分版本

### v101 — 验收分数真实（P0，三项）

#### P0.1 · PreCheck 失败后 fail-early

**根因**：PreCheck 全量扫 contract path 发现 N 个 404/502 → 加 `api_unreachable` issue → 走 micro-fix → 失败 → 仍进 acceptance → LLM 看 UX 漂亮（前端 Mock）给高 UX 分 → deterministic cap 产出虚假失败分。

**候选**：
- A. micro-fix 失败 → `result["status"]="env_failed"` 直接 return，不进 acceptance
- B. 保留进 acceptance，但 `api_unreachable_count ≥ 5` → hard cap overall ≤ 0.30
- C. PreCheck 所有 contract 必须 ≥80% 2xx 才启动 acceptance

**Trade-off**：A 最强 + 节省 5-8min LLM；B 保留部分信号；C 用比例阈值更宽容

**推荐**：**A**。micro-fix 失败 = 系统无法提供可验收环境，继续 acceptance 纯浪费

---

#### P0.2 · 技术栈冲突 priority-based override

**根因**：R4.5a reject 3 轮后 `proceed with warning`，agent 偏好不被系统纠正，技术栈错位下游蔓延。无权威裁决。

**候选**：
- A. orchestrator 语义级改写低优 agent 的 plan JSON（`.vue`→`.jsx`、`vue-router`→`react-router-dom`）
- B. 每次 reject 不让 agent 自由重规划，直接注入 "use React, no discussion" 强化 prompt
- C. scaffold 阶段预执行 `npm create vite@latest frontend -- --template react-ts` 固化技术栈

**Trade-off**：A 需维护 mapping 表可控；B 轻但仍可能偏；C 最硬最特化

**推荐**：**B + A 两层**
- 前 2 轮 R4.5a：B 强制 prompt
- 第 3 轮仍冲突：A orchestrator override plan JSON
- C 作为 v102+ 候选

**Agent 优先级体系**：
| role | 优先级 |
|------|------|
| `code-backend` / 业务核心 | P0 |
| `code-frontend` / 骨架 | P1 |
| `design` / UI | P2 |
| `qa` / 测试 | P3 |

---

#### P0.3 · UX validator 记录 network requests

**根因**：ux-validation 只看 DOM + console，前端 Mock 硬编码数据 validator 看到页面正常就给 UX 高分。无"交互触发的 HTTP 请求是否打到 consensus contract 端"的检查。

**候选**：
- A. playwright MCP 已有 `browser_network_requests` tool，ux-validation prompt 强制每次 click/type 后调用；acceptance 检查请求 URL 匹配 contract path
- B. 加独立 `network-validation` phase，专门做"交互→期望请求"配对
- C. CLAUDE.md 约束"禁止 hardcoded 假数据，所有 fetch 必须调 `/api/*`" + PreCheck contract probe

**Trade-off**：A 轻重用现有 MCP；B 最干净但引入新 phase；C 治本但靠 prompt 难强制

**推荐**：**A + C 组合**。运行时验证（A）+ 代码规范（C）互为验证

---

### v102 — 卡死根治 + 扫雷（P1 + P5.14，三项）

#### P1.4 · idle_watchdog 区分观察 vs 变更 tool

**根因**：`claude_runner.py:_idle_watchdog` 对任何 tool call 都 reset `_last_activity`，playwright `browser_snapshot/screenshot/console_messages` 让 watchdog 永远觉得"非 idle"，陷入无意义截屏循环不被杀。

**候选**：
- A. `_OBSERVATIONAL_TOOLS` 白名单（snapshot/screenshot/console_messages/get_html/evaluate 带 `no_side_effect` 标记），这类不 reset idle
- B. wall-clock hard timeout（每 phase 15min 就 kill）
- C. `_tool_diversity`：过去 10 次 tool call 都是同一个 → 判 idle

**Trade-off**：A 精确需维护；B 简单可能误杀；C 智能可能误判

**推荐**：**A + B 两层**。A 精细识别伪忙碌、B 兜底

---

#### P1.5 · LLM stream chunk-idle watchdog

**根因**：DashScope HTTP 200 后 stream 可能中间停，`asyncio.wait_for(timeout=60)` 只看总时长。

**候选**：
- A. stream 消费独立 timer，每 chunk reset；15s 无新 chunk → abort
- B. 整体 timeout 30s（宁可超时）
- C. 换 non-stream API

**Trade-off**：A 精确要改 SDK 调用层；B 对长回答误杀；C 兼容性未知

**推荐**：**A**

---

#### P5.14 · `proceed with warning` zero-tolerance 扫描

**根因**：系统多处"N 轮失败后 proceed"的 fallback（R4.5a / R5.5 / orphan rescue 至少 3 处），都是错误扩散源。

**候选**：
- A. 全仓 grep `rounds? failed, proceeding` / `continuing with warning` / `fallback to`，逐一用 P0.2 裁决器替换
- B. 一次替换所有为 fail round
- C. 留到出问题再补

**Trade-off**：A 一次性大但治本；B 代价太高；C 保留风险

**推荐**：**A**

---

### v103 — 闭环完整（P2 + P3.10，四项）

#### P2.6 · Roundtable 真 re-score（B3 full）

**根因**：v97 只做 lite 版（记 touched rids），R1 分数永远定格。

**候选**：
- A. Roundtable 完成调一次 `submit_requirements` tool_use 重评 touched_rids 子集
- B. Roundtable 修完整个 acceptance 重跑
- C. Roundtable 废弃，issue 全 defer 到 R+1

**推荐**：**A**

---

#### P2.7 · C1 fine-dep feedback loop

**根因**：canonicalize 解常见漂移，无效 id 仍 silent drop。

**候选**：
- A. 累积 `_unresolved_fine_deps` → R5.1 prompt 重报（2 轮上限）
- B. tool schema enum（hint 级，不硬）
- C. 转 orphan dep 后续 watchdog 扫

**推荐**：**A + B 组合**

---

#### P2.9 · A3 两次 LLM 调用合并为单 tool_use

**根因**：overall + per_req 分两次，第 2 次常限流；v97 加 sleep+backoff 没合并。

**候选**：
- A. 合并为单 `submit_acceptance`，schema 返回 overall + per_req 数组
- B. 第 1 次预留 slot 减负
- C. 第 2 次异步

**推荐**：**A**

---

#### P3.10 · 端口漂移源头 · svc-start 强制显式 --port

**根因**：`MY_SERVICE_PORT` env 注入，但 vite/Spring Boot 读自己 config 不读 env。

**候选**：
- A. CLAUDE.md 示例全部显式传 `--port=$MY_SERVICE_PORT`
- B. orchestrator 生成 `/tmp/start-<svc>.sh` 包装脚本，agent 直接 `svc-start ... /tmp/start-backend.sh`
- C. svc-start 内部注入 port 参数

**推荐**：**B**。orchestrator 生成包装脚本硬编 port，agent 无法跳过

---

### v104 — 协作质量（P2.8 + P4 + P5.15，四项）

#### P2.8 · C3 R5.5 hard reject + 2 轮上限

**根因**：v97 只 track `_post_r55_conflicts` 不 reject。

**推荐**：**B**（复用 P0.2 裁决器按优先级自动指派 owner）

---

#### P4.12 · R5.5 共写鼓励而非切分

**根因**：v98 "0 multi-owner" 假合规——UI 被窄化到只动 tokens.css。

**候选**：
- A. R5.5 prompt 改向：先问是否可通过 fine-dep 串行，再考虑切分
- B. 引入 `co_owned` ownership 类别带 dep 顺序
- C. acceptance 事后扫描"agent 职责被架空" WARN

**推荐**：**A + C**

---

#### P4.13 · acceptance-prep LLM 成本优化

**根因**：每 round 5-8min LLM 时间。

**候选**：
- A. prep 结果缓存（code hash 未变 skip）
- B. 合并 code-validation + api-validation
- C. scoring 合并（= P2.9）

**推荐**：**A + C**（B 不做，场景差异大）

---

#### P5.15 · agent 业务知识盲点

**根因**：Express 动态路由顺序、Spring Boot 进程树、Vite 504 缓存等 LLM 训练集盲点。

**候选**：
- A. 按框架在 CLAUDE.md 加 "framework pitfalls"（Express/Spring/FastAPI/Next/Vite 各一段）
- B. retrieval（flaky）
- C. 不做

**推荐**：**A**。5 个最常见框架即可

---

### P3.11 · svc-* 采用率观察（非修复，数据收集）

**根因**：v100 加了 helpers，agent 是否实际用未知。

**候选**：
- A. v101 round 抓 `grep 'svc-start\|nohup' /tmp/bash_history` 统计占比
- B. CLAUDE.md "MANDATORY: nohup FORBIDDEN"
- C. alias `nohup` → error msg

**推荐**：**A 先观察 1-2 个 round**；若 <50% 采用 → B；仍 <50% → C

---

## 版本规划总览

| 版本 | 包含 | 核心价值 |
|------|------|----------|
| **v101** | P0.1 + P0.2 + P0.3 | **验收分数真实**：fail-early + 技术栈裁决 + network 录制 |
| v102 | P1.4 + P1.5 + P5.14 | **卡死根治 + 扫雷**：观察工具区分 + stream watchdog + zero-tolerance |
| v103 | P2.6 + P2.7 + P2.9 + P3.10 | **闭环完整**：re-score + feedback loop + 合并 scoring + 包装脚本 |
| v104 | P2.8 + P4.12 + P4.13 + P5.15 | **协作质量**：裁决 R5.5 + 共写引导 + prep 缓存 + 框架 pitfalls |
| 观察 | P3.11 | 收集 svc-* 数据驱动决定强度 |

---

## 共性原则（沉淀）

1. **"proceed with warning" 是错误扩散源**：凡是"N 轮失败后降级 proceed"的地方都要识别权威、按优先级裁决、强制对齐
2. **agent 优先级**：功能 > 界面。`code-backend` (P0) > `code-frontend` (P1) > `design` (P2) > `qa` (P3)
3. **验证信号必须闭环**：PreCheck 的发现要能 block acceptance（#1），Roundtable 修要能 re-score（#6），fine-dep 漂移要能 feedback loop（#7）
4. **Mock 数据是伪交付**：前端漂亮 ≠ 功能可用。必须有 network-level 或 contract-level 检测（#3）
5. **系统层修 > prompt 层修**：prompt 靠 LLM 自觉，系统层（override / fail-early / 包装脚本）让错误无处可逃

---

## Out of Scope

- **P3.11 的强制化**（先观察，后决定）
- **框架 pitfall retrieval**（优先走 CLAUDE.md 静态注入，v105+ 考虑 retrieval）
- **acceptance-prep 缓存的 code hash 实现细节**（基于 git commit SHA 即可，复杂 hash 不做）
- **非 Node/Python/Java 生态的 svc-start 包装脚本**（Rust/Go/Ruby 先不做，按需扩展）

---

## Rollout 策略

- 每个版本独立 bundle，不混合
- v101 首重（3 条 P0 都做完才发 bundle），验证"分数真实"后 v102+
- 每 bundle 发布前至少跑 1 个完整 round（通关到 acceptance）确认无引入新 bug
- 回滚机制：保留上一版本 bundle 至少 1 周

---

## 自检

- **Placeholder**：无 TBD
- **一致性**：P0.2 的优先级体系在 P2.8 和 P5.14 被复用（裁决器）；P2.9 和 P4.13 都指 scoring 合并
- **Scope**：15 项全覆盖；按 v101-v104 分组合理；P3.11 作为观察项单列
- **歧义**：P0.2 的 mapping 表具体字段没列（交给 v101 plan 时补）；P1.4 的 `no_side_effect` evaluate 判定标准未定（plan 时补）
