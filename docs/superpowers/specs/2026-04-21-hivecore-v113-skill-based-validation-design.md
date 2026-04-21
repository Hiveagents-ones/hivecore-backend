# v113 — Skill-Based Validation & UX Cap Diagnostic Design

**Status**: 由 v112 smoke 实证驱动
**Goal**: 突破 v112 的 70% 天花板到 ≥ 85%，通过 skill 化 UX 验收约束 + 诊断式 UX cap + prototype 一致性机制
**Scope**: 6 项改动，约 2 周工期，分 2 阶段 ship（v113.0 UX cap 全套 / v113.1 prototype 全套）

---

## 背景（v111 完成 + v112 R1-R5 实测）

### v111 终态 (project 335, round 131)
- Best = 85%（R7 LLM raw 88%，status=partial，UX 凑巧交互）
- API=94%, UX=75%, cost=$38.35
- Delivery 完成，交付

### v112 R1-R5 数据（项目 335, round 132, 进行中）
| 轮 | raw | capped | cap 原因 | 后果 |
|---|---|---|---|---|
| R1 | 58 | **20** | ux_network_no_capture | ↓ |
| R2 | 58 | 58 | （未触发） | → best |
| R3 | 78 | 70 | per_req_empty_cap | → best |
| R4 | 82 | **20** | ux_network_no_capture | regression, 2 fatal_files → selective |
| R5 | 78 | **20** | ux_network_no_capture | regression, fatal_files=0 → fallback global |

### 诊断
v112 agents 实际能力 **raw 78-82% 稳定**，但 `ux_network_no_capture` cap 3/5 轮命中→ 压到 20% → 触发 regression → 反复 revert。

**UX cap 是 v112 突破 70% 的唯一 show-stopper**。v113 目标：解这一个瓶颈。

---

## 设计原则

1. **Skill 化优先**：约束用 SKILL.md + script 表达，orchestrator 最多改 3-5 行 Python
2. **诊断不靠直觉**：LLM 标 + 程序 transcript 解析双通道；冲突以程序为准
3. **共享层集中**：新增约束数据（required-flows）落 `/workspace/shared/` 跟现有 lock/spec 并列
4. **容器内闭环**：AA（外部 Django）零改动；所有决策在 ECI 内完成
5. **降级优先级**：target agent / skill / cap 都按 priority 降级，无硬依赖

---

## Architecture 总览

```
AA (backend Django, 外部，不改)
      │
      ▼
orchestrator ECI 启动（带 config + shared volume）
      │
R1 Consensus Phase
  ├→ project_spec.json     ← 已有
  ├→ services.json         ← 已有
  ├→ tech_stack.lock       ← v103 已有
  └→ required-flows.json   ← 🆕 v113-C
      │
R2+ Acceptance Phase（每轮）
  ├→ ux-validation ClaudeRunner
  │   └─ 挂载 /opt/skills/ux_validation_protocol/  ← 🆕 v113-A
  │       ├ SKILL.md (读 required-flows.json)
  │       ├ check-ux-coverage.sh
  │       └ parse-transcript.py
  │
  └→ _post_process_per_requirement (_acceptance.py)
      ├ v112 Mock penalty (已有)
      ├ v112 blocked floor (已有)
      └ 🆕 v113-B + 113-D 诊断式 UX cap

R1 Consensus 后 (gap filling)
  └→ 🆕 v113-F _pick_prototype_supplement_agent
      └→ UI/前端 agent 新 subtask: st-prototype-supplement-*
          └→ 产出 /workspace/shared/prototypes/supplement_*.md
              (前端 agent 后续 subtask 读取)

Agent (全 role builtin skills)
  └→ /home/node/.claude/skills/
      ├ prototype_consistency/  ← 🆕 v113-E (R1 强制 Read prototype)
      └ (v112 ASCII / 其他 builtin)
```

---

## 6 项改动细节

### 113-A: `ux_validation_protocol` skill (builtin)

**文件结构**:
```
backend/skills/ux_validation_protocol/
├── SKILL.md
├── required-flows-default.json     # 通用 fallback (5 flows)
└── scripts/
    ├── check-ux-coverage.sh
    └── parse-transcript.py
```

**SKILL.md 主体**:
```yaml
---
name: ux_validation_protocol
description: UX 验收流程强制检查清单
tags: [ux, validation, playwright, acceptance]
---
```

Body 要求 LLM 按 3 阶段执行:

- **Phase 1 覆盖页面**：`browser_navigate` ≥ 5 个关键页面，每页 `browser_take_screenshot` + `browser_console_messages`
- **Phase 2 交互流程**：按 `/workspace/shared/required-flows.json`（无则用 `required-flows-default.json`）逐个跑；每流程至少 1 次 `browser_click` / `browser_fill_form` + 1 次 `browser_network_requests`
- **Phase 3 自校验**：退出前必须调 `bash /opt/skills/ux_validation_protocol/scripts/check-ux-coverage.sh`；失败则补做缺失流程再跑

**check-ux-coverage.sh 逻辑**:
- 入参: `$1` = transcript 路径（默认 `/workspace/_logs/ux-validation.jsonl`）
- 调 `parse-transcript.py --transcript $1 --flows /workspace/shared/required-flows.json --min-clicks 5 --min-network 3 --min-fill 3`
- exit 0 通过；exit 1 列出缺少的流程

**parse-transcript.py 实现**:
- 读 JSONL 逐行解析 `{"tool": "mcp__playwright__browser_click", ...}` 之类的 tool_use 条目
- 统计每类 tool 调用次数
- 对比 flows.json 的 `required_flows[].tool_sequence` 验证流程覆盖

**挂载方式**: orchestrator `ux-validation` phase 的 ClaudeRunner 启动时：
1. `--add-dir /opt/skills/ux_validation_protocol` 暴露给 Claude Code
2. prompt 前缀加 `"You MUST invoke /ux_validation_protocol at start and MUST run check-ux-coverage.sh before finishing."`

### 113-B: 诊断式 UX cap (替换 flat cap)

**`_acceptance.py` 改动 4 处**:

#### 1. submit_score schema 加字段（约 line 3450）

```python
"ux_failure_reason": {
    "enum": [
        "verifier_incomplete",
        "backend_drift",
        "frontend_mock",
        "frontend_fatal",
        "mixed",
        "none",
    ],
    "description": (
        "v113: UX score 低分根因分类。verifier_incomplete = 验收 agent "
        "自己没完整做交互/网络检查；backend_drift = API 真实 404/500；"
        "frontend_mock = 前端用 Mock 数据顶；frontend_fatal = 代码白屏/"
        "组件崩；mixed = 多因素；none = 无 UX 问题。程序会用 transcript "
        "交叉验证，冲突以程序为准。"
    ),
}
```

#### 2. scoring_prompt 追加（约 line 3683 Mock 识别段之后）

```
## UX 根因分类（v113）
若 UX phase score < 0.7，必须在 ux_failure_reason 里分类：
- verifier_incomplete: 我（验收 agent）没做完整的 browser_click /
  browser_network_requests / browser_fill_form（透明承认）
- backend_drift: API 真实漂移（404/500 率 > 30%）
- frontend_mock: 前端用 apiMock.ts 硬编码数据顶
- frontend_fatal: 代码白屏/组件崩/import error
程序会用 transcript 交叉验证你的判断。
```

#### 3. 新 helper (module-level，放在 `_format_precheck_hints` 附近)

```python
def _parse_ux_transcript(path: str) -> dict[str, int]:
    """v113: 统计 ux-validation phase 的 tool_use 次数。

    返回 {"click": N, "network": N, "fill": N, "snapshot": N}
    读不到文件时返回全 0。
    """
    ...


def _classify_ux_failure(
    acceptance: dict,
    transcript_path: str,
    api_validation_stats: dict,
) -> tuple[str, bool]:
    """v113: 诊断 UX 低分根因。

    Args:
        acceptance: acceptance dict (含 LLM 自标的 ux_failure_reason)
        transcript_path: ux-validation phase transcript
        api_validation_stats: {"total": N, "errors_404_500": N}

    Returns:
        (final_reason, llm_was_accurate)

    冲突时以程序侧为准:
    - LLM 标 verifier_incomplete 但 transcript clicks >= 5 + network >= 3
      → override 为 backend_drift/frontend_fatal 基于 api_stats
    - LLM 标 backend_drift 但 api error rate < 10%
      → override 为 frontend_fatal
    - LLM 漏标 ('none' 或 missing) 但 transcript 证据强 → 补标
    """
    ...


def _apply_diagnostic_cap(
    acceptance: dict,
    raw_score: float,
    reason: str,
) -> tuple[float, str]:
    """v113: 按 reason 应用诊断式 cap。

    CAPS = {
        "verifier_incomplete": 1.0,   # 不 cap + 触发 re-run UX flag
        "backend_drift":       0.7,
        "frontend_mock":       0.5,
        "frontend_fatal":      0.5,
        "mixed":               0.6,
        "none":                1.0,
    }
    HARD_FLOOR = 0.20
    final = max(HARD_FLOOR, raw * CAPS[reason])
    """
    ...
```

#### 4. `_post_process_per_requirement` 尾部调用 (约 line 1328 之后)

```python
# v113: UX 根因诊断 + cap（替换原 ux_network_no_capture flat cap）
if acceptance.get("phase_scores", {}).get("ux", 1.0) < 0.7:
    transcript_path = (
        self._transcript_paths.get("ux-validation")
        if hasattr(self, "_transcript_paths") else ""
    )
    api_stats = self._last_api_validation_stats or {}
    reason, verified = _classify_ux_failure(
        acceptance, transcript_path, api_stats,
    )
    acceptance["ux_failure_reason"] = reason
    acceptance["ux_failure_reason_verified"] = verified
    raw = acceptance.get("score", 1.0)
    new_score, cap_log = _apply_diagnostic_cap(acceptance, raw, reason)
    if new_score < raw:
        logger.warning(
            "[v113] UX diagnostic cap [%s] %.2f → %.2f",
            reason, raw, new_score,
        )
        acceptance["score"] = new_score
    if reason == "verifier_incomplete":
        acceptance["ux_rerun_suggested"] = True
```

**保留旧 `ux_network_no_capture` 行为**: v113 完全替换（删除原 flat cap 逻辑），因为诊断式 cap 的 verifier_incomplete 路径已经覆盖这个场景（transcript 显示 network < 3 → 标 verifier_incomplete）。

### 113-C: R1 consensus 生成 `required-flows.json`

**`container_orchestrator.py` R1 consensus phase 改动**（约 line 9850，`_compose_stack_lock_prompt` / `_ascii_pkg_rule` 同区域）:

1. **consensus prompt 追加指令**:
```
## Required Flows 生成（v113）
你需要从 requirements 推断该项目的关键 UX 交互流程，输出到 project_spec.required_flows 字段：

required_flows: [
  {
    "id": "login",
    "description": "用户登录流程",
    "tool_sequence": ["browser_navigate /admin/login", "browser_fill_form", "browser_click submit", "browser_take_screenshot"],
    "expected_network_calls": ["POST /api/admin/login"],
    "source_reqs": ["req-1565"]
  },
  ...
]

要求：
- 每个主要 req 推 1-2 个流程
- tool_sequence 用 MCP playwright 工具名
- 至少包含 login / search / detail / form_submit / network_check 5 类通用流程
- 若 req 里没对应内容就跳过该类
```

2. **解析 consensus 结果写 shared**:
```python
# v113 consensus 后（紧邻 _init_repos_from_consensus）
required_flows = consensus.get("required_flows", [])
if required_flows:
    flows_path = os.path.join(self._shared_dir, "required-flows.json")
    with open(flows_path, "w", encoding="utf-8") as f:
        json.dump({"version": "v113", "flows": required_flows}, f, ensure_ascii=False, indent=2)
    logger.info("[v113-C] required-flows.json written: %d flows", len(required_flows))
else:
    # Fallback: copy default
    src = "/opt/skills/ux_validation_protocol/required-flows-default.json"
    dst = os.path.join(self._shared_dir, "required-flows.json")
    if os.path.isfile(src):
        shutil.copy(src, dst)
        logger.warning("[v113-C] consensus no required_flows — using default fallback")
```

3. **`required-flows-default.json`** (skill 里兜底):
```json
{
  "version": "v113-default",
  "flows": [
    {"id": "load_homepage", "description": "访问首页并截图", "tool_sequence": ["browser_navigate /", "browser_take_screenshot", "browser_console_messages"]},
    {"id": "primary_interaction", "description": "点击主要 CTA 按钮", "tool_sequence": ["browser_click button.primary"]},
    {"id": "detail_view", "description": "点击列表项进入详情/弹层", "tool_sequence": ["browser_click .card", "browser_take_screenshot"]},
    {"id": "form_submit", "description": "填写表单并提交", "tool_sequence": ["browser_fill_form", "browser_click submit", "browser_network_requests"]},
    {"id": "network_check", "description": "检查关键 API 网络调用", "tool_sequence": ["browser_network_requests"]}
  ]
}
```

### 113-D: Transcript 交叉验证 + 连续限额

**`_acceptance.py` helper**（113-B 内部依赖）:

#### 1. `_parse_ux_transcript` 实现（已在 113-B 出现）

```python
def _parse_ux_transcript(path: str) -> dict[str, int]:
    counts = {"click": 0, "network": 0, "fill": 0, "snapshot": 0, "console": 0}
    if not path or not os.path.isfile(path):
        return counts
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    entry = json.loads(line)
                except Exception:
                    continue
                tool = entry.get("tool", "")
                if "browser_click" in tool:
                    counts["click"] += 1
                elif "browser_network_requests" in tool:
                    counts["network"] += 1
                elif "browser_fill_form" in tool:
                    counts["fill"] += 1
                elif "browser_take_screenshot" in tool or "browser_snapshot" in tool:
                    counts["snapshot"] += 1
                elif "browser_console_messages" in tool:
                    counts["console"] += 1
    except Exception as e:
        logger.warning("[v113-D] transcript parse failed: %s", e)
    return counts
```

#### 2. 连续限额 state（container_orchestrator 层）

新增 instance 变量:
```python
# v113-D: 连续 N 轮同一 ux_failure_reason 追踪
self._ux_failure_streak: dict[str, int] = {}  # reason → streak count
self._last_raw_score: float = 0.0
```

在 `_post_process_per_requirement` 后（或 regression 检测点）加:
```python
reason = acceptance.get("ux_failure_reason", "none")
raw = acceptance.get("_raw_score_before_cap", acceptance.get("score", 0))
if raw <= self._last_raw_score:  # 无 raw 提升
    self._ux_failure_streak[reason] = self._ux_failure_streak.get(reason, 0) + 1
else:
    self._ux_failure_streak = {}  # raw 提升了，清空全部
self._last_raw_score = raw

if self._ux_failure_streak.get(reason, 0) >= 2 and reason == "verifier_incomplete":
    # 连续 2 轮标 verifier_incomplete 但 raw 没涨 → agent 真做不好
    # 升级为 real fatal，扣 cap
    logger.warning(
        "[v113-D] Streak limit: 2 rounds of verifier_incomplete without raw "
        "improvement — upgrading to frontend_fatal",
    )
    acceptance["ux_failure_reason"] = "frontend_fatal"
    acceptance["score"] = raw * 0.5
```

### 113-E: `prototype_consistency` skill (builtin)

**文件结构**:
```
backend/skills/prototype_consistency/
├── SKILL.md
├── supplement-template.md          # 给 113-F supplement 任务用的模板
└── scripts/
    └── check-prototype-coverage.sh
```

**SKILL.md 要求**:
```yaml
---
name: prototype_consistency
description: 前端/UI agent 必读 prototype + 按模板 supplement 未覆盖页面
tags: [prototype, consistency, frontend, ui-design]
---
```

Body:
- **R1 consensus 阶段硬约束**: 前端/UI agent 必须在 consensus 响应前 Read 所有 `/workspace/shared/prototypes/*.md`
- **Plan 约束**: 每个涉及 UI 的 subtask 必须在 `subtask.parent_prototypes` 字段标记引用的 prototype page 名
- **Supplement 任务**: 若 subtask id 匹配 `st-prototype-supplement-*`，按 `supplement-template.md` 产出文字规范（布局 / 组件 / 颜色 / 交互）

**supplement-template.md**:
```markdown
# Prototype Supplement: {page_name}

## Source Req
{req_id}: {req_content}

## Layout
- 结构: [grid/flex/sidebar/full-width]
- 响应式: [mobile-first/desktop-only/...]
- 间距: [tailwind 规范引用 p-4 / m-6 / gap-8...]

## Components
- [Button]: 主色 primary, 次色 secondary, 位置 ...
- [Input]: type=[text/email/password], 占位符 ...
- [Card/Table/Modal]: ...

## Colors / Typography
- 遵循 design-tokens.css / tailwind.config.ts
- 主色: [hex or token ref]
- 字体: [font-family]

## Interactions
- Click [button.primary] → [navigate/submit/modal]
- Submit form → [API endpoint + expected flow]

## Acceptance Criteria
- [ ] 页面可打开无 console error
- [ ] 响应式 breakpoints 正常
- [ ] 点击主按钮触发正确流程
```

**check-prototype-coverage.sh**:
- 入参 `$1` = plan.json 路径
- 遍历 prototype pages (from `/workspace/shared/prototypes/*.md`)
- 检查每个 page 是否在 plan.subtasks[].parent_prototypes 出现
- 未覆盖 → warning (不 block)，记到 `/workspace/shared/prototype-gap.log`

**acceptance 侧集成** (`_acceptance.py` code-validation 或 cross-diagnosis phase):
- prompt 加 "对照 `/workspace/shared/prototypes/*.md` 检查 prototype 定义的页面是否实现，扣分时体现"

### 113-F: Prototype Gap Filling（UI/前端 agent 补齐）

**`container_orchestrator.py` 新 helper**:

```python
def _pick_prototype_supplement_agent(
    self, agent_configs: list[dict],
) -> str | None:
    """v113-F: 按优先级选负责 prototype supplement 的 agent。

    Priority:
    1. role 含 "ui" / "设计" / "designer" / "design"
    2. role 含 "frontend" / "前端" / "front-end"
    3. agent in _repo_layout["frontend"] 第一个
    4. None → 跳过 supplement + warning
    """
    for cfg in agent_configs:
        role = (cfg.get("role") or "").lower()
        if any(k in role for k in ("ui", "设计", "designer", "design")):
            return cfg.get("agent_id")
    for cfg in agent_configs:
        role = (cfg.get("role") or "").lower()
        if any(k in role for k in ("frontend", "前端", "front-end")):
            return cfg.get("agent_id")
    if self._repo_layout:
        frontend_owners = self._repo_layout.get("frontend", []) or []
        if frontend_owners:
            return frontend_owners[0]
    logger.warning(
        "[v113-F] No UI/frontend agent found — skipping prototype supplement"
    )
    return None


def _detect_prototype_gap(
    self, project_spec: dict,
) -> list[dict]:
    """v113-F: 检测 req 提到的页面 vs prototype 已有 page_names 的 gap。

    返回 gap list: [{"req_id": ..., "page_name": ..., "source_req_content": ...}]
    仅在覆盖率 < 50% 时返回非空（避免对设计完整 project 过度触发）。
    """
    ...


def _inject_supplement_subtasks(
    self, agent_plans_data: dict, gaps: list[dict], target_aid: str,
) -> None:
    """v113-F: 给 target agent 的 plan 注入 supplement subtasks。"""
    if not gaps or not target_aid:
        return
    plan = agent_plans_data.get(target_aid, {})
    subtasks = plan.setdefault("subtasks", [])
    for gap in gaps:
        subtasks.append({
            "id": f"st-prototype-supplement-{gap['req_id']}",
            "content": (
                f"为 req {gap['req_id']} 的页面 '{gap['page_name']}' "
                f"生成 prototype supplement（按 supplement-template.md）"
            ),
            "files": [
                f"shared/prototypes/supplement_{gap['req_id']}.md"
            ],
            "parent_requirements": [gap["req_id"]],
        })
    logger.info(
        "[v113-F] Injected %d supplement subtasks to agent %s",
        len(gaps), target_aid,
    )
```

**触发位置**: R1 consensus 生成 agent_plans_data 后、submit 给 agents 前（约 line 11500 附近，`_decide_file_conflict_strategy` 前后）。

---

## Tests 总览

每项改动 1 个测试文件，源码级 inspect + 关键 helper 行为测试：

| 测试文件 | 覆盖 |
|---|---|
| `tests/v113_ux_protocol_skill_test.py` | SKILL.md 字段完整 / required-flows-default.json 结构正确 / check-ux-coverage.sh / parse-transcript.py 可执行 / orchestrator 挂载 skill 到 ux-validation runner |
| `tests/v113_diagnostic_ux_cap_test.py` | submit_score schema 有 ux_failure_reason enum 包含 6 种 / scoring_prompt 含诊断规则 / `_parse_ux_transcript` mock 4 类 tool_use 计数正确 / `_classify_ux_failure` 行为（LLM 对 vs 冲突场景） / `_apply_diagnostic_cap` 6 种 reason 映射 |
| `tests/v113_required_flows_test.py` | R1 consensus prompt 含 required_flows 生成指令 / 写入逻辑调用位置 / fallback copy default 逻辑 |
| `tests/v113_transcript_streak_test.py` | `_ux_failure_streak` 初始化 / raw 提升 reset / 2 轮限额升级 frontend_fatal |
| `tests/v113_prototype_skill_test.py` | SKILL.md 有 must-read + supplement 段 / supplement-template.md 存在 / check-prototype-coverage.sh 可执行 |
| `tests/v113_gap_filling_test.py` | `_pick_prototype_supplement_agent` 4 档优先级 / `_detect_prototype_gap` 阈值 < 50% 触发 / `_inject_supplement_subtasks` 正确加 subtask / 无匹配 agent 时 skip 不抛 |

---

## 非目标（v113 不做）

- ❌ `ux_network_no_capture` 旧 flat cap 保留 — v113 完全替换为诊断式 cap
- ❌ Pencil 原型内容扩充 — 不是代码问题；若 supplement 无法弥补，需要设计师侧介入
- ❌ AA 侧改动 — 所有逻辑在容器内
- ❌ EPGZ 自动上传机制 — v113 不做（AA 侧改动）
- ❌ skills.sh metaso gating 破除 — 本次聚焦 UX cap，gating 留到 v113.2（AA 改动较大）
- ❌ Runtime skill hot-reload — 很大工程，v114+ 候选

---

## Risk × Mitigation

| # | Risk | Mitigation |
|---|---|---|
| R1 | UX skill 失灵 — LLM 不按 skill 走 | `check-ux-coverage.sh` exit 1 触发 re-run UX 一次；仍失败标 verifier_incomplete |
| R2 | 诊断式 cap 误判 — LLM 标错 reason | transcript 程序交叉验证兜底（113-D）；冲突以程序为准 |
| R3 | required-flows.json 质量参差 — consensus LLM 漏流程 | DEFAULT_FLOWS fallback + 连续 2 轮未覆盖某流程自动加入 DEFAULT 补 |
| R4 | prototype gap 检测假阳性 — req 提页面但不是独立页面 | 覆盖率阈值 < 50% 才触发 gap filling |
| R5 | UI agent supplement 质量低 — 生成的 md 太虚 | best-effort：失败不阻塞；supplement md < 500 bytes 视为失败 |
| R6 | skill 化带来的 debug 难度 — SKILL.md 改动不在 git diff 明显 | 每 skill 目录独立 version；bundle 打包时 log skill hash；`[v113-A]` 等标记 |
| R7 | 连续 2 轮限额过严 — 合法场景误判 | 限额基于"同 reason + raw 无提升" 双条件；单独 raw 提升 reset |
| R8 | 外部 skills.sh 不可用 | v113 不依赖外部 skills.sh（选 builtin），无此风险 |

---

## 实施顺序（建议）

### Phase 1 — v113.0 UX cap 全套（~1 周）
- Day 1-2: **113-A** ux_validation_protocol skill 文件 + 挂载到 runner
- Day 3: **113-D** transcript parser + 连续限额 state
- Day 4-5: **113-B** 诊断式 UX cap + `_classify_ux_failure`
- Day 6: **113-C** required-flows.json 生成
- Day 7: 集成 smoke project 335 → 验证是否冲 85%

### Phase 2 — v113.1 prototype 全套（~1 周）
- Day 8-9: **113-E** prototype_consistency skill + SKILL.md + check 脚本
- Day 10-11: **113-F** gap filling + `_pick_prototype_supplement_agent` + subtask 注入
- Day 12: 集成 smoke → 验证是否冲 90%

**总计 ~2 周**。每 task 独立 commit，TDD。

---

## 成功标准

| 指标 | baseline (v112) | v113.0 目标 | v113.1 目标 |
|---|---|---|---|
| project 335 best score | 70% | **≥ 85%** | **≥ 90%** |
| UX cap 命中触发 regression | 3/5 | **≤ 1/N** | **≤ 1/N** |
| raw vs final 差 (avg) | ~40% | **≤ 20%** | **≤ 15%** |
| `ux_failure_reason` verified 准确率 | N/A | **≥ 80%**（程序侧与 LLM 标一致率） | 同 |
| prototype 页面覆盖率（supplement 后） | 4/26 | 4/26 | **≥ 12/26** |
