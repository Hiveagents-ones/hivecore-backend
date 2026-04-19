# HiveCore v105 — Bug 清扫 Brainstorm Design

**日期**：2026-04-19
**状态**：Draft — 待用户 review
**范围**：v101 brainstorm 列出的 P1-P5 残余 + 今日审计新增的 agent 纪律问题，共 7 项小粒度修法

---

## 为什么是 v105 而非 v103/v104

- v103 = 检查器一致性 + 精准 revert（5 项）
- v104 = Roundtable 路由 + UX/API 天花板（2 项 架构级）
- v105 = 这 7 项都是**独立、localized、低风险**的 bug 清扫，适合一起打包

每项实施成本 < 半天，回归风险低。组合成 v105 可以一次验证多个修复。

---

## 7 项清单

### P1.5 · LLM stream chunk-idle watchdog

**根因**：qwen3.5 有时返回半截 stream 就断流（HTTP 200 但 body 被截），触发下游 json_repair 或直接失败。目前 ClaudeRunner 的 idle_timeout 只看 stdout，不看 stream API 本身。

**候选**：
- A. 在 `_call_llm` 包裹加超时 → 但会误杀合法长响应
- B. 监测 **chunk 间隔**（>60s 无新 chunk 视为 stalled）→ 保留合法响应，catch 半截断
- C. 依赖 qwen 官方 heartbeat（可能没有）

**推荐 B**：在 DashScope SDK 调用层加 async chunk timer，超 60s chunk gap → raise，上游 retry。

---

### P2.9 · A3 合并单 tool_use

**根因**：acceptance scoring LLM 被要求返回一个 tool_use（`submit_score`），但偶尔分成多条（先 text 再 tool_use）。当前只取第一条 tool_use，后续 text 内容丢弃（可能包含 reasoning）。

**候选**：
- A. prompt 强制 single tool_use（已做，仍偶发）
- B. SDK 层合并所有 tool_use content blocks before parsing
- **C. 重发 retry 若 tool_use 为空或 malformed**

**推荐 B + C**：B 处理主要 case，C 做兜底。

---

### P4.12 · R5.5 鼓励共写而非切分

**根因**：R5.5 detected file conflict 时（A+B 都要改同文件）会叫 Manager 决定一方 owner。但有些文件（`App.tsx` 多人加组件）真的适合共写 — 切分反而多余。

**候选**：
- A. 保留切分（现状）
- B. 按 **文件大小 + conflict 频率** 决定：小文件 + 高冲突频率 → 共写策略（A 做 part 1, B 做 part 2 via diff hint）
- C. 全切分

**推荐 B**：Manager 在 R5.5 加一个决策点 `strategy: "split" | "cowrite"`，小文件走 cowrite。

---

### P4.13 · acceptance-prep LLM 成本优化

**根因**：acceptance-prep phase 每次都重新 LLM 生成 tooling 命令（playwright 脚本、curl 列表），prompt 长 + 输出长。一轮 ~$0.30，10 轮 = $3 只在 prep 上。

**候选**：
- A. **首轮生成 → 写 `/workspace/shared/acceptance_tooling.json` → 后续轮复用**（变动时手动 regen）
- B. 降级到更小模型（qwen-mini）
- C. 硬编码 tooling 模板（放弃 LLM）

**推荐 A**：最多 1×prep cost per round，跨轮复用。

---

### P5.14 · proceed-with-warning zero-tolerance 扫描

**根因**：以前 v97 发现过"consensus 返回 plan 有致命问题但还是 proceed"的 bug（后已修为 v101 P0.2 stack override）。但代码里可能还有其他 "WARN but continue" 路径没被发现。

**候选**：
- A. grep 所有 `logger.warning.*continue|proceed.*warning` → 手动 audit 是否该 fail-early
- B. 自动化：每个 warning 加 severity label，CI 检查
- C. 不做（相信 v101 修复已覆盖）

**推荐 A**：手动扫一遍，列 warning → 决定哪些升 error。一天内完成。

---

### P5.15 · Agent 业务知识盲点

**根因**：agent 做"APP 下载页"不知道常见设计模式（下载按钮置顶、有 QR 码、版本更新提示）。现在 prompt 里没有业务知识 retrieval，全靠 LLM 训练 prior。

**候选**：
- A. `retrieve_biz_knowledge(domain, feature)` MCP tool → 从 `/workspace/biz-knowledge/` 目录读 markdown snippets
- B. 手工写 domain knowledge prompts（不可扩展）
- C. 不做

**推荐 A**：但这是 v106+ 的事，v105 先**占位 spec** 不实施，观察 v103/v104 修复后是否还是痛点。

---

### NEW · Agent 对 services.json 失聪

**根因（今日 v97/v98/v101 live 观察）**：Supervisor 反复警告 "端口漂移：你的服务跑在 X 但 services.json 约定 N"，agent 看到警告但**不改**。原因：
1. agent 看到的 `/workspace/shared/services.json` 和 Supervisor 看到的同一份，但 agent prompt 里没有强制约束
2. agent 已经完成了所有 subtask，进入"self-check"循环，修改 port 需要重启服务，agent 不愿意

**候选**：
- A. **agent prompt 加入"services.json 端口是合同"硬约束**，启动服务时必须 curl 自己的端口验证
- B. `svc-start` 检测到 port != services.json[svc].port 时 **拒绝启动**（强制 agent 改命令）
- C. 启动后 Supervisor 主动 `fuser -k` 杀错端口（破坏性）

**推荐 A + B**：A 是 prompt 改，B 是 bashrc-extra.sh 改（和 v102 P3.10 WARN 升级为 FAIL）。

---

## 实施顺序

1. **NEW (services.json 失聪)** — 最痛，先做，影响每轮
2. **P4.13 (prep 复用)** — cost 立省
3. **P2.9 (merge tool_use)** — SDK 层，简单
4. **P5.14 (warning audit)** — 一天
5. **P1.5 (chunk-idle)** — SDK 改动
6. **P4.12 (cowrite)** — Manager 逻辑
7. **P5.15 (占位)** — 不实施

---

## 自审

- 7 项大多是独立 bug 清扫，组合无冲突
- P5.15 明确不实施（占位 spec）
- NEW 项来自今日审计，证据充分（v97/v98/v101 反复 Supervisor 警告被无视）
- 每项均有推荐方案 + trade-off

---

**请 review 这份 spec，OK 我就进 v105 plan。v104 + v105 plans 可并行写。**
