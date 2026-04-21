# v113 Skill-Based Validation & UX Cap Diagnostic Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 解 v112 UX cap 瓶颈（3/5 轮压 82% 到 20%），通过 skill 化 UX 验收协议 + 诊断式 cap + prototype consistency 让 project 335 从 70% 突破到 85%+。

**Architecture:** 2 阶段 ship — v113.0 (Tasks 1-7) 解 UX cap；v113.1 (Tasks 8-10) 解 prototype 一致性。所有改动在 ECI 容器内（AA 外部零改动）。核心抽象：builtin skills (backend/skills/) + _acceptance.py 诊断 helpers + container_orchestrator.py R1 consensus / gap filling。

**Tech Stack:** Python 3.11 (orchestrator), Bash (skill scripts), MCP Playwright (UX validator tools), pytest TDD.

**Spec:** `/Users/prayer/yiju/backend/docs/superpowers/specs/2026-04-21-hivecore-v113-skill-based-validation-design.md`

---

## File Structure

**Creates:**
- `backend/skills/ux_validation_protocol/SKILL.md` — 验收协议 (113-A)
- `backend/skills/ux_validation_protocol/required-flows-default.json` — 通用 fallback
- `backend/skills/ux_validation_protocol/scripts/check-ux-coverage.sh`
- `backend/skills/ux_validation_protocol/scripts/parse-transcript.py`
- `backend/skills/prototype_consistency/SKILL.md` — prototype 必读约束 (113-E)
- `backend/skills/prototype_consistency/supplement-template.md`
- `backend/skills/prototype_consistency/scripts/check-prototype-coverage.sh`
- `tests/v113_ux_protocol_skill_test.py`
- `tests/v113_diagnostic_ux_cap_test.py`
- `tests/v113_required_flows_test.py`
- `tests/v113_transcript_streak_test.py`
- `tests/v113_prototype_skill_test.py`
- `tests/v113_gap_filling_test.py`

**Modifies:**
- `orchestration/_acceptance.py` — Tasks 3-5, 7 (submit_score schema / scoring_prompt / _classify_ux_failure / _apply_diagnostic_cap / _post_process)
- `orchestration/container_orchestrator.py` — Tasks 2, 6, 10 (ux-validation runner 挂载 skill / consensus required_flows / gap filling)

---

### Task 1: ux_validation_protocol skill files (113-A)

**Files:**
- Create: `backend/skills/ux_validation_protocol/SKILL.md`
- Create: `backend/skills/ux_validation_protocol/required-flows-default.json`
- Create: `backend/skills/ux_validation_protocol/scripts/check-ux-coverage.sh`
- Create: `backend/skills/ux_validation_protocol/scripts/parse-transcript.py`
- Create: `tests/v113_ux_protocol_skill_test.py`

- [ ] **Step 1: Write failing test**

```python
# tests/v113_ux_protocol_skill_test.py
"""v113-A: ux_validation_protocol skill files structure & content."""
import os
import stat
from pathlib import Path

_SKILL_DIR = Path(__file__).parent.parent / "skills" / "ux_validation_protocol"


def test_skill_dir_exists():
    assert _SKILL_DIR.is_dir(), "skill dir must exist at backend/skills/ux_validation_protocol"


def test_skill_md_has_frontmatter_and_phases():
    skill_md = _SKILL_DIR / "SKILL.md"
    assert skill_md.is_file()
    text = skill_md.read_text(encoding="utf-8")
    assert "name: ux_validation_protocol" in text
    assert "description:" in text
    assert "tags:" in text
    # 3 phases
    assert "Phase 1" in text
    assert "Phase 2" in text
    assert "Phase 3" in text
    # MCP tool references
    assert "browser_click" in text
    assert "browser_network_requests" in text
    assert "browser_fill_form" in text
    # self-check invocation
    assert "check-ux-coverage.sh" in text


def test_default_flows_json_valid():
    import json
    flows_json = _SKILL_DIR / "required-flows-default.json"
    assert flows_json.is_file()
    data = json.loads(flows_json.read_text())
    assert "flows" in data
    assert isinstance(data["flows"], list)
    assert len(data["flows"]) >= 5
    for flow in data["flows"]:
        assert "id" in flow and "description" in flow and "tool_sequence" in flow


def test_check_coverage_script_executable():
    script = _SKILL_DIR / "scripts" / "check-ux-coverage.sh"
    assert script.is_file()
    mode = script.stat().st_mode
    assert mode & stat.S_IXUSR, "check-ux-coverage.sh must be executable"


def test_parse_transcript_script_has_main():
    script = _SKILL_DIR / "scripts" / "parse-transcript.py"
    assert script.is_file()
    text = script.read_text(encoding="utf-8")
    assert "--min-clicks" in text
    assert "--min-network" in text
    assert "--min-fill" in text
    assert "browser_click" in text
    assert "browser_network_requests" in text
```

- [ ] **Step 2: Run test to verify it fails**

```bash
cd /Users/prayer/yiju/backend
pytest tests/v113_ux_protocol_skill_test.py -v
```

Expected: 5/5 FAIL (skill dir not created yet).

- [ ] **Step 3: Create SKILL.md**

Create `backend/skills/ux_validation_protocol/SKILL.md`:

```markdown
---
name: ux_validation_protocol
description: UX 验收流程强制检查清单，覆盖页面访问、交互流程、网络检查三阶段
tags: [ux, validation, playwright, acceptance, v113]
---

# UX 验收协议（硬约束）

本次 UX 验收必须按以下三阶段执行，**未完成者整轮验收失败（check-ux-coverage.sh 返回非零）**。

## Phase 1 — 页面覆盖

- `browser_navigate` 至少 5 个关键页面（首页 / 详情 / 弹层 / 管理后台登录 / 管理后台列表 / 其他核心 req 对应页面）
- 每页必须调用：
  - `browser_take_screenshot` 截图
  - `browser_console_messages` 检查 console error/warning 数

## Phase 2 — 交互流程

读取 `/workspace/shared/required-flows.json`（若不存在则读 `/opt/skills/ux_validation_protocol/required-flows-default.json`）里定义的流程，**逐个完整跑**。

每个流程至少包含：
- 1 次 `browser_click` 或 `browser_fill_form`
- 1 次 `browser_network_requests`（捕获 API 调用）
- 1 次 `browser_console_messages`（验无 error）

默认通用 5 流程（fallback）：`load_homepage` / `primary_interaction` / `detail_view` / `form_submit` / `network_check`。

## Phase 3 — 自校验（MANDATORY）

验收结束前你必须调用：

\`\`\`bash
bash /opt/skills/ux_validation_protocol/scripts/check-ux-coverage.sh
\`\`\`

脚本会检查你的 tool_use 历史是否满足：
- `browser_click` ≥ 5
- `browser_network_requests` ≥ 3
- `browser_fill_form` ≥ 3

若返回非零，必须补做缺失的流程再跑一次 check，直到通过。

**未通过 check 就产出 score 视为违规**，会被 v113 诊断式 cap 判为 `verifier_incomplete`。
```

- [ ] **Step 4: Create required-flows-default.json**

Create `backend/skills/ux_validation_protocol/required-flows-default.json`:

```json
{
  "version": "v113-default",
  "flows": [
    {
      "id": "load_homepage",
      "description": "访问首页并截图",
      "tool_sequence": ["browser_navigate /", "browser_take_screenshot", "browser_console_messages"],
      "expected_network_calls": []
    },
    {
      "id": "primary_interaction",
      "description": "点击主要 CTA 按钮或交互元素",
      "tool_sequence": ["browser_click button.primary", "browser_take_screenshot"],
      "expected_network_calls": []
    },
    {
      "id": "detail_view",
      "description": "点击列表项进入详情/弹层",
      "tool_sequence": ["browser_click .card", "browser_take_screenshot", "browser_console_messages"],
      "expected_network_calls": []
    },
    {
      "id": "form_submit",
      "description": "填写表单并提交",
      "tool_sequence": ["browser_fill_form", "browser_click submit", "browser_network_requests"],
      "expected_network_calls": ["POST"]
    },
    {
      "id": "network_check",
      "description": "检查关键 API 网络调用",
      "tool_sequence": ["browser_network_requests"],
      "expected_network_calls": ["GET"]
    }
  ]
}
```

- [ ] **Step 5: Create parse-transcript.py**

Create `backend/skills/ux_validation_protocol/scripts/parse-transcript.py`:

```python
#!/usr/bin/env python3
"""v113-A: parse tool_use transcript JSONL to verify UX coverage."""
import argparse
import json
import sys
from pathlib import Path


def count_tool_calls(transcript_path: str) -> dict:
    """Count occurrences of key playwright tools in a JSONL transcript."""
    counts = {"click": 0, "network": 0, "fill": 0, "snapshot": 0, "console": 0}
    if not transcript_path or not Path(transcript_path).is_file():
        return counts
    with open(transcript_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except Exception:
                continue
            name = entry.get("name") or entry.get("tool") or ""
            if "browser_click" in name:
                counts["click"] += 1
            elif "browser_network_requests" in name:
                counts["network"] += 1
            elif "browser_fill_form" in name:
                counts["fill"] += 1
            elif "browser_take_screenshot" in name or "browser_snapshot" in name:
                counts["snapshot"] += 1
            elif "browser_console_messages" in name:
                counts["console"] += 1
    return counts


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--transcript", required=True)
    ap.add_argument("--min-clicks", type=int, default=5)
    ap.add_argument("--min-network", type=int, default=3)
    ap.add_argument("--min-fill", type=int, default=3)
    args = ap.parse_args()

    counts = count_tool_calls(args.transcript)
    failures = []
    if counts["click"] < args.min_clicks:
        failures.append(f"browser_click={counts['click']} < {args.min_clicks}")
    if counts["network"] < args.min_network:
        failures.append(f"browser_network_requests={counts['network']} < {args.min_network}")
    if counts["fill"] < args.min_fill:
        failures.append(f"browser_fill_form={counts['fill']} < {args.min_fill}")

    if failures:
        print("[v113-A] UX coverage INSUFFICIENT:", file=sys.stderr)
        for f in failures:
            print(f"  - {f}", file=sys.stderr)
        print(f"  totals: {counts}", file=sys.stderr)
        sys.exit(1)
    print(f"[v113-A] UX coverage OK: {counts}")
    sys.exit(0)


if __name__ == "__main__":
    main()
```

- [ ] **Step 6: Create check-ux-coverage.sh**

Create `backend/skills/ux_validation_protocol/scripts/check-ux-coverage.sh`:

```bash
#!/bin/bash
# v113-A: UX validation coverage checker.
# Usage: bash check-ux-coverage.sh [transcript_path]
set -eo pipefail

TRANSCRIPT="${1:-${CLAUDE_RUNNER_TRANSCRIPT:-/workspace/_logs/ux-validation.jsonl}}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

python3 "$SCRIPT_DIR/parse-transcript.py" \
    --transcript "$TRANSCRIPT" \
    --min-clicks 5 \
    --min-network 3 \
    --min-fill 3
```

Then make both scripts executable:

```bash
chmod +x backend/skills/ux_validation_protocol/scripts/check-ux-coverage.sh
chmod +x backend/skills/ux_validation_protocol/scripts/parse-transcript.py
```

- [ ] **Step 7: Run tests to verify pass**

```bash
pytest tests/v113_ux_protocol_skill_test.py -v
```

Expected: 5/5 PASS.

- [ ] **Step 8: Commit**

```bash
git add backend/skills/ux_validation_protocol/ tests/v113_ux_protocol_skill_test.py
git commit -m "feat(v113-A): ux_validation_protocol skill files

SKILL.md 定义 3 阶段协议（页面覆盖 / 交互流程 / 自校验）；
required-flows-default.json 提供通用 fallback；parse-transcript.py
+ check-ux-coverage.sh 程序化验证 browser_click/network/fill 最低量。"
```

---

### Task 2: Mount ux_validation_protocol skill into ux-validation runner (113-A orchestrator 挂载)

**Files:**
- Modify: `orchestration/_acceptance.py:2975-2993` (ux-validation runner 调用位置)

- [ ] **Step 1: Extend Task 1 test file**

Append to `tests/v113_ux_protocol_skill_test.py`:

```python
def test_ux_runner_mounts_skill():
    """_run_ux_validation 必须在 ClaudeRunner 调用里挂载 skill + prompt 引用。"""
    import inspect
    from orchestration import _acceptance
    src = inspect.getsource(_acceptance)
    # skill dir referenced
    assert "/opt/skills/ux_validation_protocol" in src or \
           "ux_validation_protocol" in src
    # runner prompt must mention skill invocation
    pos = src.find('phase="ux-validation"')
    assert pos > 0
    chunk = src[max(0, pos - 3000):pos + 1000]
    assert "ux_validation_protocol" in chunk, (
        "v113-A: ux-validation runner must reference skill in prompt or add_dir"
    )
```

- [ ] **Step 2: Run test to verify failure**

```bash
pytest tests/v113_ux_protocol_skill_test.py::test_ux_runner_mounts_skill -v
```

Expected: FAIL (skill not referenced yet).

- [ ] **Step 3: Inject skill reference into ux-validation prompt**

Read `_acceptance.py:2900-2993` (ux-validation method). Locate where the ux prompt string is built (search for `prompt` variable assignment before `runner.run(prompt, ...)`). 

Add to the prompt (prepend or append) the v113 skill usage directive. Minimal invasive: add a prefix string just before existing prompt:

```python
# v113-A: prepend ux_validation_protocol skill directive
_v113_skill_prefix = (
    "【v113 UX 验收协议硬约束】\n"
    "本次验收必须遵循 `ux_validation_protocol` skill（位于 "
    "`/opt/skills/ux_validation_protocol/`）定义的三阶段协议：\n"
    "1. 访问关键页面并截图\n"
    "2. 按 `/workspace/shared/required-flows.json` 跑完所有流程\n"
    "3. 结束前调 `bash /opt/skills/ux_validation_protocol/scripts/"
    "check-ux-coverage.sh` 自校验\n"
    "未通过 check 的产出将被 v113 诊断式 cap 判为 verifier_incomplete。\n\n"
)
prompt = _v113_skill_prefix + prompt  # existing prompt var
```

Insert this block immediately before `from claude_runner import ClaudeRunner` at around line 2977.

- [ ] **Step 4: Run tests to verify pass**

```bash
pytest tests/v113_ux_protocol_skill_test.py -v
```

Expected: 6/6 PASS.

- [ ] **Step 5: Commit**

```bash
git add orchestration/_acceptance.py tests/v113_ux_protocol_skill_test.py
git commit -m "feat(v113-A): mount ux_validation_protocol skill into runner

ux-validation phase prompt prepend skill directive; LLM 必须执行
三阶段协议 + check-ux-coverage.sh 自校验。"
```

---

### Task 3: submit_score schema + scoring_prompt (113-B part 1)

**Files:**
- Modify: `orchestration/_acceptance.py` (submit_score schema ~3450; scoring_prompt ~3683)
- Create: `tests/v113_diagnostic_ux_cap_test.py`

- [ ] **Step 1: Write failing test**

```python
# tests/v113_diagnostic_ux_cap_test.py
"""v113-B: diagnostic UX cap schema + scoring_prompt + helpers."""
import inspect

from orchestration import _acceptance


def test_submit_score_schema_has_ux_failure_reason():
    src = inspect.getsource(_acceptance)
    pos = src.find('"name": "submit_score"')
    assert pos > 0
    chunk = src[pos:pos + 6000]
    assert '"ux_failure_reason"' in chunk, (
        "v113-B: submit_score schema must add ux_failure_reason"
    )
    # enum members
    for member in ("verifier_incomplete", "backend_drift",
                   "frontend_mock", "frontend_fatal", "mixed", "none"):
        assert f'"{member}"' in chunk, f"enum missing: {member}"


def test_scoring_prompt_contains_ux_diagnostic():
    src = inspect.getsource(_acceptance)
    pos = src.find("scoring_prompt = (")
    assert pos > 0
    chunk = src[pos:pos + 8000]
    assert "UX 根因分类" in chunk or "ux_failure_reason" in chunk, (
        "v113-B: scoring_prompt must explain ux_failure_reason"
    )
    # must list categories
    for member in ("verifier_incomplete", "backend_drift", "frontend_mock", "frontend_fatal"):
        assert member in chunk, f"scoring prompt missing category: {member}"
```

- [ ] **Step 2: Run test to verify failure**

```bash
pytest tests/v113_diagnostic_ux_cap_test.py -v
```

Expected: 2/2 FAIL.

- [ ] **Step 3: Add ux_failure_reason to submit_score schema**

Edit `orchestration/_acceptance.py`. Locate `"name": "submit_score"` block and find its `"properties": {` section (around line 3450). Add this property alongside existing ones (after `fatal_files`):

```python
"ux_failure_reason": {
    "type": "string",
    "enum": [
        "verifier_incomplete",
        "backend_drift",
        "frontend_mock",
        "frontend_fatal",
        "mixed",
        "none",
    ],
    "description": (
        "v113: 若 UX phase score < 0.7 的根因分类。"
        "verifier_incomplete = 验收 agent 没完整做交互/网络检查 (透明承认)；"
        "backend_drift = API 真实漂移 404/500；"
        "frontend_mock = 前端用 apiMock 硬编码顶；"
        "frontend_fatal = 代码白屏/组件崩/import error；"
        "mixed = 多因素叠加；none = UX 无问题或不适用。"
        "程序会用 transcript + api_validation 结果交叉验证你的判断，"
        "冲突时以程序为准。"
    ),
},
```

- [ ] **Step 4: Add UX diagnostic guidance to scoring_prompt**

Locate `scoring_prompt = (` (around 3463). After the existing Mock 识别和 fatal_files 段落之后（约 3683 area），追加：

```python
"\n\n## UX 根因分类（v113）\n"
"若 UX phase 分数 < 0.7，必须在 `ux_failure_reason` 字段分类：\n"
"- verifier_incomplete: 我（验收 agent）没做完整的 browser_click / "
"browser_network_requests / browser_fill_form（≥5/≥3/≥3）。透明承认即可，\n"
"  orchestrator 会触发 re-run 而非扣分。\n"
"- backend_drift: API 真实漂移（404/500 率 > 30%），前端代码没问题\n"
"- frontend_mock: 前端用 apiMock.ts / mockData 硬编码数据顶，没真连 API\n"
"- frontend_fatal: 代码白屏 / 组件 throw / import error / build failure\n"
"- mixed: 多因素叠加\n"
"- none: UX 分数 >= 0.7 或不适用\n"
"程序会用 transcript (browser_click/network/fill 计数) 和 "
"api_validation 结果交叉验证，冲突时以程序为准。\n"
```

- [ ] **Step 5: Run test to verify pass**

```bash
pytest tests/v113_diagnostic_ux_cap_test.py -v
```

Expected: 2/2 PASS.

- [ ] **Step 6: Commit**

```bash
git add orchestration/_acceptance.py tests/v113_diagnostic_ux_cap_test.py
git commit -m "feat(v113-B): submit_score schema + scoring_prompt for UX diagnostic

ux_failure_reason enum 6 种分类；scoring_prompt 指导 LLM 识别根因；
程序侧交叉验证放 Task 4。"
```

---

### Task 4: Diagnostic helpers `_parse_tool_history` / `_classify_ux_failure` / `_apply_diagnostic_cap` (113-B part 2 + 113-D part 1)

**Files:**
- Modify: `orchestration/_acceptance.py` (add 3 module-level helpers near `_format_precheck_hints` ~line 661)

- [ ] **Step 1: Write failing test**

Append to `tests/v113_diagnostic_ux_cap_test.py`:

```python
def test_parse_tool_history_counts_correctly():
    from orchestration._acceptance import _parse_tool_history
    history = [
        {"name": "mcp__playwright__browser_click", "desc": "click .card"},
        {"name": "mcp__playwright__browser_click", "desc": "click button"},
        {"name": "mcp__playwright__browser_network_requests", "desc": "network"},
        {"name": "mcp__playwright__browser_fill_form", "desc": "form"},
        {"name": "mcp__playwright__browser_take_screenshot", "desc": "shot"},
        {"name": "mcp__playwright__browser_console_messages", "desc": "console"},
        {"name": "Bash", "desc": "unrelated"},
    ]
    counts = _parse_tool_history(history)
    assert counts["click"] == 2
    assert counts["network"] == 1
    assert counts["fill"] == 1
    assert counts["snapshot"] == 1
    assert counts["console"] == 1


def test_parse_tool_history_empty():
    from orchestration._acceptance import _parse_tool_history
    assert _parse_tool_history([])["click"] == 0
    assert _parse_tool_history(None)["network"] == 0


def test_classify_ux_failure_llm_verifier_incomplete_override():
    """LLM 标 verifier_incomplete 但 transcript 显示充分交互 → 覆盖。"""
    from orchestration._acceptance import _classify_ux_failure
    acceptance = {"ux_failure_reason": "verifier_incomplete"}
    history = [{"name": "mcp__playwright__browser_click"}] * 6 + \
              [{"name": "mcp__playwright__browser_network_requests"}] * 4 + \
              [{"name": "mcp__playwright__browser_fill_form"}] * 4
    reason, verified = _classify_ux_failure(
        acceptance, history, {"total": 10, "errors_404_500": 1},
    )
    # transcript 证明充分 → LLM 撒谎 → 以程序为准
    assert reason != "verifier_incomplete"
    assert verified is False


def test_classify_ux_failure_accepts_llm_when_transcript_agrees():
    """LLM 标 verifier_incomplete 且 transcript 显示交互不足 → 接受。"""
    from orchestration._acceptance import _classify_ux_failure
    acceptance = {"ux_failure_reason": "verifier_incomplete"}
    history = [{"name": "mcp__playwright__browser_click"}] * 2  # too few
    reason, verified = _classify_ux_failure(
        acceptance, history, {"total": 10, "errors_404_500": 1},
    )
    assert reason == "verifier_incomplete"
    assert verified is True


def test_apply_diagnostic_cap_verifier_incomplete_no_cap():
    from orchestration._acceptance import _apply_diagnostic_cap
    score, cap_log = _apply_diagnostic_cap({}, 0.82, "verifier_incomplete")
    assert score == 0.82  # no cap
    assert "verifier_incomplete" in cap_log


def test_apply_diagnostic_cap_backend_drift_07():
    from orchestration._acceptance import _apply_diagnostic_cap
    score, _ = _apply_diagnostic_cap({}, 0.80, "backend_drift")
    assert abs(score - 0.56) < 0.01


def test_apply_diagnostic_cap_frontend_fatal_05_with_floor():
    from orchestration._acceptance import _apply_diagnostic_cap
    score, _ = _apply_diagnostic_cap({}, 0.80, "frontend_fatal")
    assert abs(score - 0.40) < 0.01
    # floor 0.20
    low, _ = _apply_diagnostic_cap({}, 0.10, "frontend_fatal")
    assert low == 0.20  # hard floor
```

- [ ] **Step 2: Run test to verify failure**

```bash
pytest tests/v113_diagnostic_ux_cap_test.py -v
```

Expected: new 6 tests FAIL (helpers not defined).

- [ ] **Step 3: Add 3 helpers to _acceptance.py**

Near `_format_precheck_hints` (around line 661), add:

```python
# ── v113-B/D: diagnostic UX cap helpers ────────────────────────────

def _parse_tool_history(history) -> dict[str, int]:
    """v113-D: count browser_* tool_uses from ClaudeRunner tool_history list.

    Args:
        history: ``list[dict]`` of {"name": tool, "desc": ..., ...} entries,
            or None.

    Returns:
        dict with keys ``click``, ``network``, ``fill``, ``snapshot``, ``console``.
    """
    counts = {"click": 0, "network": 0, "fill": 0, "snapshot": 0, "console": 0}
    if not history:
        return counts
    for entry in history:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or entry.get("tool") or "")
        if "browser_click" in name:
            counts["click"] += 1
        elif "browser_network_requests" in name:
            counts["network"] += 1
        elif "browser_fill_form" in name:
            counts["fill"] += 1
        elif "browser_take_screenshot" in name or "browser_snapshot" in name:
            counts["snapshot"] += 1
        elif "browser_console_messages" in name:
            counts["console"] += 1
    return counts


# v113-B cap factors by reason
_UX_CAP_FACTORS = {
    "verifier_incomplete": 1.0,   # no cap; trigger re-run suggestion
    "backend_drift":       0.7,
    "frontend_mock":       0.5,
    "frontend_fatal":      0.5,
    "mixed":               0.6,
    "none":                1.0,
}
_UX_CAP_FLOOR = 0.20


def _classify_ux_failure(
    acceptance: dict,
    ux_tool_history,
    api_validation_stats: dict,
) -> tuple[str, bool]:
    """v113-B: classify UX low-score root cause with LLM + programmatic verification.

    Programmatic rules (override LLM when they conflict):
    - transcript shows clicks≥5 AND network≥3 → NOT verifier_incomplete
      (override to backend_drift if api errors high, else frontend_fatal)
    - transcript shows clicks<5 OR network<3 → verifier_incomplete
      (regardless of what LLM said)
    - api_validation 404/500 rate > 30% AND transcript adequate → backend_drift

    Args:
        acceptance: full acceptance dict (may contain LLM's ux_failure_reason).
        ux_tool_history: list of tool-use entries from ux-validation ClaudeRunner.
        api_validation_stats: {"total": int, "errors_404_500": int}.

    Returns:
        (final_reason, llm_was_accurate) — llm_was_accurate True if LLM's
        classification agreed with programmatic evidence (or no evidence to
        contradict).
    """
    llm_reason = str(acceptance.get("ux_failure_reason") or "none")
    counts = _parse_tool_history(ux_tool_history)
    adequate_interaction = (
        counts["click"] >= 5
        and counts["network"] >= 3
        and counts["fill"] >= 3
    )
    insufficient_interaction = (
        counts["click"] < 5
        or counts["network"] < 3
    )
    api_total = max(1, int(api_validation_stats.get("total", 0)))
    api_err = int(api_validation_stats.get("errors_404_500", 0))
    backend_bad = (api_err / api_total) > 0.3 if api_total > 0 else False

    # Programmatic override 1: transcript proves insufficient interaction
    if insufficient_interaction:
        programmatic = "verifier_incomplete"
    # Override 2: interaction ok but backend broken
    elif adequate_interaction and backend_bad:
        programmatic = "backend_drift"
    # Override 3: interaction ok, backend ok → must be frontend issue
    elif adequate_interaction and not backend_bad:
        # Can't distinguish mock vs fatal without more data — trust LLM
        if llm_reason in ("frontend_mock", "frontend_fatal", "mixed"):
            return llm_reason, True
        programmatic = "frontend_fatal"  # default when LLM vague
    else:
        # No strong programmatic signal → accept LLM
        return llm_reason, True

    verified = (programmatic == llm_reason)
    return programmatic, verified


def _apply_diagnostic_cap(
    acceptance: dict,
    raw_score: float,
    reason: str,
) -> tuple[float, str]:
    """v113-B: apply factor by reason with hard floor 0.20.

    Returns ``(final_score, log_str)``.
    """
    factor = _UX_CAP_FACTORS.get(reason, 1.0)
    capped = raw_score * factor
    final = max(_UX_CAP_FLOOR, min(capped, raw_score))
    log = (
        f"v113 diagnostic cap reason={reason} factor={factor} "
        f"raw={raw_score:.2f} final={final:.2f}"
    )
    return final, log
```

- [ ] **Step 4: Run test to verify pass**

```bash
pytest tests/v113_diagnostic_ux_cap_test.py -v
```

Expected: 8/8 PASS.

- [ ] **Step 5: Commit**

```bash
git add orchestration/_acceptance.py tests/v113_diagnostic_ux_cap_test.py
git commit -m "feat(v113-B): diagnostic UX cap helpers

_parse_tool_history 统计 browser_* tool_use；_classify_ux_failure
LLM 标 + transcript/api 交叉验证；_apply_diagnostic_cap 按 reason
factor 应用 + 硬下限 0.20。"
```

---

### Task 5: Integrate diagnostic cap into _post_process (113-B part 3)

**Files:**
- Modify: `orchestration/_acceptance.py` (_post_process_per_requirement integration ~line 1328+)
- Modify: `orchestration/_acceptance.py` (capture ux tool_history in _run_ux_validation ~line 2992)

- [ ] **Step 1: Write failing test**

Append to `tests/v113_diagnostic_ux_cap_test.py`:

```python
def test_ux_runner_stashes_tool_history():
    """_run_ux_validation 必须 stash result.tool_history 到 self 供 diagnostic 用。"""
    import inspect
    src = inspect.getsource(_acceptance)
    pos = src.find("phase=\"ux-validation\"")
    assert pos > 0
    chunk = src[pos:pos + 500]
    assert "_ux_tool_history" in chunk or "tool_history" in chunk, (
        "v113-B: _run_ux_validation must stash tool_history for downstream cap"
    )


def test_post_process_calls_diagnostic_cap():
    import inspect
    src = inspect.getsource(_acceptance)
    pos = src.find("_post_process_per_requirement")
    chunk = src[pos:pos + 8000]
    assert "_classify_ux_failure" in chunk, (
        "v113-B: _post_process must call _classify_ux_failure"
    )
    assert "_apply_diagnostic_cap" in chunk, (
        "v113-B: _post_process must call _apply_diagnostic_cap"
    )
```

- [ ] **Step 2: Run test to verify failure**

```bash
pytest tests/v113_diagnostic_ux_cap_test.py::test_ux_runner_stashes_tool_history tests/v113_diagnostic_ux_cap_test.py::test_post_process_calls_diagnostic_cap -v
```

Expected: 2/2 FAIL.

- [ ] **Step 3: Stash ux tool_history in _run_ux_validation**

Find `_run_ux_validation` in `_acceptance.py` (around line 2900-2993). After `result = await runner.run(...)` (around line 2992 where `self._ux_validation_usage = result.usage`), add:

```python
self._ux_validation_usage = result.usage
# v113-B: stash tool_history for diagnostic cap in _post_process
self._ux_tool_history = getattr(result, "tool_history", []) or []
```

- [ ] **Step 4: Integrate diagnostic cap at post-process**

In the inline post-process block after Mock penalty + blocked floor (around line 1328-1345), append at end:

```python
# v113-B: UX diagnostic cap (replaces old ux_network_no_capture flat cap)
_ux_history = getattr(self, "_ux_tool_history", None) or []
_api_stats = getattr(self, "_last_api_validation_stats", None) or {}
_phase_scores = acceptance.get("phase_scores", {}) or {}
_ux_phase_score = _phase_scores.get("ux", 1.0)
if _ux_phase_score < 0.7 or acceptance.get("ux_failure_reason"):
    _reason, _verified = _classify_ux_failure(
        acceptance, _ux_history, _api_stats,
    )
    acceptance["ux_failure_reason"] = _reason
    acceptance["ux_failure_reason_verified"] = _verified
    _raw_overall = acceptance.get("score", 1.0)
    if isinstance(_raw_overall, (int, float)):
        _new_score, _cap_log = _apply_diagnostic_cap(
            acceptance, _raw_overall, _reason,
        )
        if _new_score < _raw_overall:
            logger.warning(
                "[v113-B] %s: %.2f → %.2f",
                _cap_log, _raw_overall, _new_score,
            )
            acceptance["score"] = _new_score
        if _reason == "verifier_incomplete":
            acceptance["ux_rerun_suggested"] = True
```

Also initialize `self._last_api_validation_stats = {}` in the class `__init__` (or wherever other underscore-prefixed instance attrs are init'd). Search for `self._ux_validation_usage` init and place it adjacent.

If `_last_api_validation_stats` isn't populated elsewhere yet (v113 doesn't fill it — leave empty dict fallback). Future task could fill from `_run_api_validation`.

- [ ] **Step 5: Run tests to verify pass**

```bash
pytest tests/v113_diagnostic_ux_cap_test.py -v
```

Expected: 10/10 PASS.

- [ ] **Step 6: Regression check**

```bash
pytest tests/v112_mock_penalty_test.py tests/v112_blocked_by_other_test.py tests/v111_fatal_aware_revert_test.py -v
```

Expected: all green (v113 doesn't touch Mock/blocked path).

- [ ] **Step 7: Commit**

```bash
git add orchestration/_acceptance.py tests/v113_diagnostic_ux_cap_test.py
git commit -m "feat(v113-B): integrate diagnostic UX cap into _post_process

_run_ux_validation stash tool_history；_post_process 调
_classify_ux_failure + _apply_diagnostic_cap 应用 factor；设
ux_rerun_suggested flag。替换旧 ux_network_no_capture flat cap。"
```

---

### Task 6: R1 consensus generates required-flows.json (113-C)

**Files:**
- Modify: `orchestration/container_orchestrator.py` (consensus prompt + write shared)
- Create: `tests/v113_required_flows_test.py`

- [ ] **Step 1: Write failing test**

```python
# tests/v113_required_flows_test.py
"""v113-C: R1 consensus generates required-flows.json."""
import inspect

from orchestration import container_orchestrator as co


def test_consensus_prompt_instructs_required_flows():
    src = inspect.getsource(co)
    assert "required_flows" in src, (
        "v113-C: consensus prompt must mention required_flows"
    )
    assert "browser_" in src or "MCP playwright" in src, (
        "v113-C: consensus prompt must reference MCP tools for flows"
    )


def test_consensus_writes_required_flows_json():
    src = inspect.getsource(co)
    # Writing shared/required-flows.json
    assert "required-flows.json" in src, (
        "v113-C: must write required-flows.json"
    )
    # Fallback path
    assert "required-flows-default.json" in src, (
        "v113-C: must fallback to required-flows-default.json on failure"
    )
```

- [ ] **Step 2: Run test to verify failure**

```bash
pytest tests/v113_required_flows_test.py -v
```

Expected: 2/2 FAIL.

- [ ] **Step 3: Add required_flows instruction to consensus prompt**

Find the consensus prompt construction around `container_orchestrator.py:9860` (where `_ascii_pkg_rule` was added in v112). Append a new block:

```python
# v113-C: required_flows generation directive
_required_flows_rule = (
    "\n\n【UX 流程推断 (v113)】\n"
    "你需要从 requirements 推断该项目的关键 UX 交互流程，输出到 "
    "project_spec.required_flows 字段（list of dict）：\n"
    "每个流程 {id, description, tool_sequence, "
    "expected_network_calls, source_reqs}。\n"
    "- tool_sequence 用 MCP playwright 工具名（browser_navigate / "
    "browser_click / browser_fill_form / browser_network_requests "
    "/ browser_take_screenshot / browser_console_messages）\n"
    "- 至少涵盖 login / search / detail / form_submit / network_check "
    "5 类（若 req 无对应就跳过）\n"
    "- 每个主要 req 推 1-2 个流程\n"
    "若输出空或格式错误，orchestrator 会 fallback 到 "
    "required-flows-default.json 通用 5 流程。\n"
)
```

Append this to the prompt concatenation chain (same way `_ascii_pkg_rule` is appended at `manager_prompt = _stack_lock_msg + _ascii_pkg_rule + ...` and similar).

- [ ] **Step 4: Parse + write required-flows.json after consensus**

Find `_init_repos_from_consensus` (around line 6911) or where consensus result gets written. Add a write step right after consensus result is available:

```python
# v113-C: write required-flows.json to shared volume
def _write_required_flows(self, consensus: dict) -> None:
    """v113-C: write required_flows from consensus to shared/required-flows.json.

    Falls back to copying required-flows-default.json from the builtin
    ux_validation_protocol skill if consensus produced no flows.
    """
    import shutil
    flows_path = os.path.join(self._shared_dir, "required-flows.json")
    flows = consensus.get("required_flows", []) if isinstance(consensus, dict) else []
    if flows:
        with open(flows_path, "w", encoding="utf-8") as f:
            json.dump(
                {"version": "v113", "flows": flows},
                f, ensure_ascii=False, indent=2,
            )
        logger.info(
            "[v113-C] required-flows.json written: %d flows", len(flows),
        )
        return
    # Fallback: copy from builtin skill
    src_candidates = [
        os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "skills", "ux_validation_protocol",
            "required-flows-default.json",
        ),
        "/opt/skills/ux_validation_protocol/required-flows-default.json",
    ]
    for src in src_candidates:
        if os.path.isfile(src):
            shutil.copy(src, flows_path)
            logger.warning(
                "[v113-C] consensus no required_flows — "
                "using default fallback from %s", src,
            )
            return
    logger.warning(
        "[v113-C] No required_flows from consensus AND no default available — "
        "skip required-flows.json"
    )
```

Call site: after consensus dict is finalized and `_init_repos_from_consensus` runs (near where `services.json` / `tech_stack.lock` are written). Add `self._write_required_flows(consensus)`.

- [ ] **Step 5: Run test to verify pass**

```bash
pytest tests/v113_required_flows_test.py -v
```

Expected: 2/2 PASS.

- [ ] **Step 6: Regression check**

```bash
pytest tests/v112_ascii_package_name_test.py tests/v112_r55_full_path_conflict_test.py -v
```

Expected: green (consensus改动不破坏 v112 相邻机制).

- [ ] **Step 7: Commit**

```bash
git add orchestration/container_orchestrator.py tests/v113_required_flows_test.py
git commit -m "feat(v113-C): R1 consensus generates required-flows.json

Consensus prompt 加 required_flows 推断指令；_write_required_flows
helper 写入 /workspace/shared/required-flows.json，失败则 fallback
到 ux_validation_protocol skill 的 default json。"
```

---

### Task 7: UX failure streak limit (113-D part 2)

**Files:**
- Modify: `orchestration/_acceptance.py` (streak state init + logic at end of _post_process)
- Create: `tests/v113_transcript_streak_test.py`

- [ ] **Step 1: Write failing test**

```python
# tests/v113_transcript_streak_test.py
"""v113-D: consecutive UX failure streak limit."""
import inspect

from orchestration import _acceptance


def test_streak_state_variable_declared():
    src = inspect.getsource(_acceptance)
    assert "_ux_failure_streak" in src, (
        "v113-D: must declare _ux_failure_streak state"
    )


def test_streak_resets_on_raw_improvement():
    src = inspect.getsource(_acceptance)
    pos = src.find("_ux_failure_streak")
    chunk = src[pos:pos + 3000]
    # must reset when raw improves
    assert "clear" in chunk or "= {}" in chunk or "pop" in chunk, (
        "v113-D: must reset streak on raw improvement"
    )


def test_streak_upgrade_after_2_rounds():
    src = inspect.getsource(_acceptance)
    pos = src.find("_ux_failure_streak")
    chunk = src[pos:pos + 3000]
    # Must check >= 2 and upgrade to frontend_fatal
    assert ">= 2" in chunk or "== 2" in chunk or "> 1" in chunk, (
        "v113-D: must check streak >= 2"
    )
    assert "frontend_fatal" in chunk, (
        "v113-D: streak limit must upgrade to frontend_fatal"
    )
```

- [ ] **Step 2: Run test to verify failure**

```bash
pytest tests/v113_transcript_streak_test.py -v
```

Expected: 3/3 FAIL.

- [ ] **Step 3: Add streak state to _acceptance.py class**

Find the `AcceptanceEvaluator` class `__init__` (or wherever instance attrs are initialized — search for `self._ux_validation_usage = {}` as anchor). Add:

```python
# v113-D: UX failure streak tracking (keyed by reason)
self._ux_failure_streak: dict[str, int] = {}
self._last_raw_ux_score: float = 0.0
```

- [ ] **Step 4: Implement streak logic at end of diagnostic cap block**

Append to the post-process block from Task 5 (after `acceptance["score"] = _new_score` logic):

```python
# v113-D: streak tracking — 2 rounds same reason without raw improvement
# triggers upgrade to frontend_fatal
_raw_this = _raw_overall if isinstance(_raw_overall, (int, float)) else 0.0
if _raw_this <= self._last_raw_ux_score + 0.01:
    self._ux_failure_streak[_reason] = (
        self._ux_failure_streak.get(_reason, 0) + 1
    )
else:
    self._ux_failure_streak = {}  # raw improved → reset all streaks
self._last_raw_ux_score = _raw_this

if (
    self._ux_failure_streak.get(_reason, 0) >= 2
    and _reason == "verifier_incomplete"
):
    logger.warning(
        "[v113-D] Streak limit: 2 rounds of verifier_incomplete "
        "without raw improvement — upgrading to frontend_fatal",
    )
    acceptance["ux_failure_reason"] = "frontend_fatal"
    _upgrade_score, _ = _apply_diagnostic_cap(
        acceptance, _raw_this, "frontend_fatal",
    )
    acceptance["score"] = _upgrade_score
    acceptance["ux_streak_upgraded"] = True
    self._ux_failure_streak = {}  # reset after upgrade action
```

- [ ] **Step 5: Run test to verify pass**

```bash
pytest tests/v113_transcript_streak_test.py -v
```

Expected: 3/3 PASS.

- [ ] **Step 6: Commit**

```bash
git add orchestration/_acceptance.py tests/v113_transcript_streak_test.py
git commit -m "feat(v113-D): UX failure streak limit

_ux_failure_streak state 按 reason 累计；raw score 提升则 reset；
连续 2 轮 verifier_incomplete 且 raw 无涨 → 升级为 frontend_fatal
并应用 0.5 cap。"
```

---

### Task 8: prototype_consistency skill files (113-E)

**Files:**
- Create: `backend/skills/prototype_consistency/SKILL.md`
- Create: `backend/skills/prototype_consistency/supplement-template.md`
- Create: `backend/skills/prototype_consistency/scripts/check-prototype-coverage.sh`
- Create: `tests/v113_prototype_skill_test.py`

- [ ] **Step 1: Write failing test**

```python
# tests/v113_prototype_skill_test.py
"""v113-E: prototype_consistency skill files."""
import stat
from pathlib import Path

_SKILL_DIR = Path(__file__).parent.parent / "skills" / "prototype_consistency"


def test_skill_dir_and_files_exist():
    assert _SKILL_DIR.is_dir()
    assert (_SKILL_DIR / "SKILL.md").is_file()
    assert (_SKILL_DIR / "supplement-template.md").is_file()
    assert (_SKILL_DIR / "scripts" / "check-prototype-coverage.sh").is_file()


def test_skill_md_mandates_prototype_read():
    text = (_SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    assert "name: prototype_consistency" in text
    assert "prototypes" in text.lower()
    # Must mandate Read during R1 / consensus
    assert "R1" in text or "consensus" in text.lower() or "必读" in text
    # Supplement task mention
    assert "supplement" in text.lower()


def test_supplement_template_has_sections():
    text = (_SKILL_DIR / "supplement-template.md").read_text(encoding="utf-8")
    # Key sections
    for section in ("Layout", "Components", "Interactions", "Acceptance"):
        assert section in text, f"template missing section: {section}"


def test_check_script_executable():
    script = _SKILL_DIR / "scripts" / "check-prototype-coverage.sh"
    assert script.stat().st_mode & stat.S_IXUSR
```

- [ ] **Step 2: Run test to verify failure**

```bash
pytest tests/v113_prototype_skill_test.py -v
```

Expected: 4/4 FAIL.

- [ ] **Step 3: Create SKILL.md**

Create `backend/skills/prototype_consistency/SKILL.md`:

```markdown
---
name: prototype_consistency
description: 前端/UI agent R1 必读 prototype 规范 + 按模板 supplement 未设计页面
tags: [prototype, consistency, frontend, ui-design, v113]
---

# Prototype Consistency（硬约束）

## R1 必读

若你是 **前端 / UI 设计师 / design** 角色 agent：
- consensus 阶段**必须 Read** `/workspace/shared/prototypes/*.md`
- 每个 subtask 若涉及 UI 页面/组件，必须在 `subtask.parent_prototypes` 字段
  标记对应的 prototype page 名（来自 `prototypes/design_*.md` 的 Pages 列表）

## Supplement 任务

若你被分配到 `st-prototype-supplement-*` 开头的 subtask：
- 读取 `/opt/skills/prototype_consistency/supplement-template.md` 了解格式
- 为任务指定的 req 页面生成 text-based wireframe 到 
  `/workspace/shared/prototypes/supplement_{req_id}.md`
- 至少包含：Layout / Components / Colors / Interactions / Acceptance 5 段
- 无需画图；参照设计系统（tailwind / design-tokens.css）
- 若 prototype 缺关键 req 页面设计，此 supplement 是前端实施的 fallback 规范

## Coverage 检查

Plan 提交后 orchestrator 会运行：

\`\`\`bash
bash /opt/skills/prototype_consistency/scripts/check-prototype-coverage.sh <plan.json>
\`\`\`

未覆盖的 prototype page → warning（不 block）记到 
`/workspace/shared/prototype-gap.log`。
```

- [ ] **Step 4: Create supplement-template.md**

Create `backend/skills/prototype_consistency/supplement-template.md`:

```markdown
# Prototype Supplement: {page_name}

## Source Req
{req_id}: {req_content}

## Layout
- 结构: [grid / flex / sidebar / full-width]
- 响应式: [mobile-first / desktop-only / fluid]
- 间距规范: [tailwind tokens，如 p-4 m-6 gap-8]

## Components
- [Button]: 主色 primary / 次色 secondary / 位置
- [Input]: type=[text/email/password/...] / 占位符
- [Card/Table/Modal/List]: 数据源 / 排序 / 分页

## Colors / Typography
- 遵循 design-tokens.css / tailwind.config.ts
- 主色: [hex or token]
- 字体: [font-family + size + weight]

## Interactions
- Click [button.primary] → [navigate/submit/open-modal]
- Submit form → [API endpoint + expected payload + success UI]
- Error states: [display inline / toast / error-page]

## Acceptance Criteria
- [ ] 页面可打开无 console error
- [ ] 响应式 breakpoints 正常（sm/md/lg）
- [ ] 主交互触发正确流程
- [ ] 错误状态有视觉反馈
```

- [ ] **Step 5: Create check-prototype-coverage.sh**

Create `backend/skills/prototype_consistency/scripts/check-prototype-coverage.sh`:

```bash
#!/bin/bash
# v113-E: check if plan subtasks cover prototype pages.
# Usage: bash check-prototype-coverage.sh <plan.json>
set -eo pipefail

PLAN_JSON="${1}"
PROTO_DIR="/workspace/shared/prototypes"
GAP_LOG="/workspace/shared/prototype-gap.log"

if [ -z "$PLAN_JSON" ] || [ ! -f "$PLAN_JSON" ]; then
    echo "[v113-E] usage: $0 <plan.json>" >&2
    exit 2
fi

if [ ! -d "$PROTO_DIR" ]; then
    echo "[v113-E] no prototypes/ dir — skip"
    exit 0
fi

# Extract page names from prototype *.md (Pages: <comma-separated>)
PAGES=$(grep -h '^Pages:' "$PROTO_DIR"/*.md 2>/dev/null | \
    sed 's/^Pages:[[:space:]]*//' | tr ',' '\n' | \
    sed 's/^[[:space:]]*//;s/[[:space:]]*$//' | sort -u | grep -v '^$' || true)

if [ -z "$PAGES" ]; then
    echo "[v113-E] prototypes have no Pages — skip"
    exit 0
fi

# Extract parent_prototypes refs from plan
COVERED=$(jq -r '
    .subtasks[]?
    | .parent_prototypes // []
    | .[]
' "$PLAN_JSON" 2>/dev/null | sort -u || true)

MISSING=""
while IFS= read -r page; do
    [ -z "$page" ] && continue
    if ! echo "$COVERED" | grep -qF "$page"; then
        MISSING="$MISSING$page\n"
    fi
done <<< "$PAGES"

if [ -n "$MISSING" ]; then
    echo -e "[v113-E] prototype pages NOT covered by plan:\n$MISSING" | \
        tee "$GAP_LOG" >&2
    # Do not block — just warn
    exit 0
fi

echo "[v113-E] prototype coverage OK"
exit 0
```

Make scripts executable:

```bash
chmod +x backend/skills/prototype_consistency/scripts/check-prototype-coverage.sh
```

- [ ] **Step 6: Run tests to verify pass**

```bash
pytest tests/v113_prototype_skill_test.py -v
```

Expected: 4/4 PASS.

- [ ] **Step 7: Commit**

```bash
git add backend/skills/prototype_consistency/ tests/v113_prototype_skill_test.py
git commit -m "feat(v113-E): prototype_consistency skill files

SKILL.md 约束前端/UI agent R1 必读 prototypes；supplement-template.md
提供 text wireframe 模板；check-prototype-coverage.sh 对比 plan 的
parent_prototypes vs prototype page names。"
```

---

### Task 9: Prototype gap filling helpers + subtask injection (113-F)

**Files:**
- Modify: `orchestration/container_orchestrator.py` (add 3 helpers + call site after consensus)
- Create: `tests/v113_gap_filling_test.py`

- [ ] **Step 1: Write failing test**

```python
# tests/v113_gap_filling_test.py
"""v113-F: prototype gap filling - agent picker + gap detector + subtask injector."""
import inspect

from orchestration import container_orchestrator as co


def test_pick_supplement_agent_helper_exists():
    src = inspect.getsource(co)
    assert "_pick_prototype_supplement_agent" in src, (
        "v113-F: must define _pick_prototype_supplement_agent helper"
    )


def test_pick_priority_ui_first_frontend_second():
    src = inspect.getsource(co)
    pos = src.find("def _pick_prototype_supplement_agent")
    chunk = src[pos:pos + 2000]
    # Priority 1: ui/design
    assert any(k in chunk for k in ("\"ui\"", "\"设计\"", "\"designer\"", "\"design\"")), (
        "v113-F: priority 1 must check ui/design roles"
    )
    # Priority 2: frontend
    assert any(k in chunk for k in ("\"frontend\"", "\"前端\"", "\"front-end\"")), (
        "v113-F: priority 2 must check frontend roles"
    )
    # Priority 3: _repo_layout frontend owners
    assert "_repo_layout" in chunk, (
        "v113-F: priority 3 must fall back to _repo_layout frontend owners"
    )


def test_detect_prototype_gap_threshold():
    src = inspect.getsource(co)
    assert "_detect_prototype_gap" in src
    pos = src.find("def _detect_prototype_gap")
    chunk = src[pos:pos + 2000]
    # Coverage threshold < 50%
    assert "0.5" in chunk or "50" in chunk, (
        "v113-F: gap detection must use < 50% coverage threshold"
    )


def test_inject_supplement_subtasks_exists():
    src = inspect.getsource(co)
    assert "_inject_supplement_subtasks" in src


def test_supplement_subtask_id_format():
    src = inspect.getsource(co)
    pos = src.find("_inject_supplement_subtasks")
    chunk = src[pos:pos + 2000]
    assert "st-prototype-supplement" in chunk, (
        "v113-F: supplement subtask id must start with st-prototype-supplement-"
    )


def test_gap_filling_wired_after_consensus():
    """Pipeline: consensus → detect_gap → pick_agent → inject_subtasks."""
    src = inspect.getsource(co)
    # All 3 helpers must appear in close proximity (within 6000 chars)
    # in the orchestration call path.
    pos = src.find("_detect_prototype_gap(")  # call site, not def
    if pos == -1:
        # fallback — maybe they're nested in a method body elsewhere
        pos = src.find("_pick_prototype_supplement_agent(")
    assert pos > 0
    chunk = src[max(0, pos - 2000):pos + 4000]
    assert "_inject_supplement_subtasks" in chunk, (
        "v113-F: gap detect and subtask inject must be wired together after consensus"
    )
```

- [ ] **Step 2: Run test to verify failure**

```bash
pytest tests/v113_gap_filling_test.py -v
```

Expected: 6/6 FAIL.

- [ ] **Step 3: Add 3 helpers to ContainerOrchestrator class**

Add these method stubs on the orchestrator class (near `_qualify_file_path` from v112-6a, around line 7009):

```python
def _pick_prototype_supplement_agent(
    self, agent_configs: list[dict],
) -> str | None:
    """v113-F: pick agent for prototype supplement tasks by priority.

    Priority:
    1. role containing "ui" / "设计" / "designer" / "design"
    2. role containing "frontend" / "前端" / "front-end"
    3. first agent in ``_repo_layout["frontend"]``
    4. None → caller skips supplement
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
    """v113-F: detect req pages mentioned but not in prototypes/.

    Returns list of gap dicts [{"req_id", "page_name", "source_req_content"}]
    only if prototype coverage < 50% of UI-flavored reqs.
    """
    proto_dir = os.path.join(self._shared_dir, "prototypes")
    proto_pages: set[str] = set()
    if os.path.isdir(proto_dir):
        for fname in os.listdir(proto_dir):
            if not fname.endswith(".md"):
                continue
            try:
                with open(
                    os.path.join(proto_dir, fname), encoding="utf-8",
                ) as f:
                    for line in f:
                        if line.startswith("Pages:"):
                            for p in line[len("Pages:"):].split(","):
                                p = p.strip()
                                if p:
                                    proto_pages.add(p)
            except Exception:
                continue

    reqs = project_spec.get("requirements") or []
    ui_reqs: list[dict] = []
    gaps: list[dict] = []
    page_keywords = ("页面", "页", "页签", "弹层", "表单", "列表", "后台")
    for req in reqs:
        content = req.get("content") or req.get("notes") or ""
        if any(k in content for k in page_keywords):
            ui_reqs.append(req)
            # Check if any proto page substring matches req content
            if not any(page in content or content[:30] in page for page in proto_pages):
                gaps.append({
                    "req_id": req.get("id") or "",
                    "page_name": content[:60],
                    "source_req_content": content,
                })

    if not ui_reqs:
        return []
    coverage = 1.0 - (len(gaps) / len(ui_reqs))
    if coverage >= 0.5:
        logger.info(
            "[v113-F] prototype coverage %.0f%% >= 50%% — skipping gap filling",
            coverage * 100,
        )
        return []
    logger.info(
        "[v113-F] prototype coverage %.0f%% < 50%% — %d gap(s) to fill",
        coverage * 100, len(gaps),
    )
    return gaps


def _inject_supplement_subtasks(
    self,
    agent_plans_data: dict,
    gaps: list[dict],
    target_aid: str,
) -> None:
    """v113-F: inject supplement subtasks into target agent plan."""
    if not gaps or not target_aid:
        return
    plan = agent_plans_data.setdefault(target_aid, {})
    subtasks = plan.setdefault("subtasks", [])
    for gap in gaps:
        rid = gap.get("req_id", "unknown")
        subtasks.append({
            "id": f"st-prototype-supplement-{rid}",
            "content": (
                f"为 req {rid} 生成 prototype supplement（按 "
                f"/opt/skills/prototype_consistency/supplement-template.md）"
            ),
            "files": [f"shared/prototypes/supplement_{rid}.md"],
            "parent_requirements": [rid] if rid != "unknown" else [],
            "parent_prototypes": [gap.get("page_name", "")],
        })
    logger.info(
        "[v113-F] Injected %d supplement subtask(s) into agent %s plan",
        len(gaps), target_aid,
    )
```

- [ ] **Step 4: Wire helpers at call site (after consensus, before agent plans submit)**

Find where `agent_plans_data` is finalized after R5.5 consensus (around line 11500 per spec). Add after the plan validation block:

```python
# v113-F: prototype gap filling
try:
    _gaps = self._detect_prototype_gap(consensus or {})
    if _gaps:
        _target_aid = self._pick_prototype_supplement_agent(
            list(config_map.values()) if isinstance(config_map, dict) else []
        )
        if _target_aid:
            self._inject_supplement_subtasks(
                agent_plans_data, _gaps, _target_aid,
            )
except Exception as e:
    logger.warning("[v113-F] gap filling failed: %s — continuing", e)
```

- [ ] **Step 5: Run tests to verify pass**

```bash
pytest tests/v113_gap_filling_test.py -v
```

Expected: 6/6 PASS.

- [ ] **Step 6: Regression check**

```bash
pytest tests/v112_r55_hard_arbitration_test.py tests/v112_r55_full_path_conflict_test.py tests/v112_spec_checkpoint_split_test.py -v
```

Expected: green.

- [ ] **Step 7: Commit**

```bash
git add orchestration/container_orchestrator.py tests/v113_gap_filling_test.py
git commit -m "feat(v113-F): prototype gap filling with UI/frontend priority

_pick_prototype_supplement_agent 按 UI > 前端 > repo owner > None
降级选 target；_detect_prototype_gap 阈值 < 50% 触发；
_inject_supplement_subtasks 给 target plan 加 st-prototype-supplement-*
subtasks。"
```

---

## Integration Tests

After all 9 tasks complete:

```bash
cd /Users/prayer/yiju/backend
pytest tests/v113_*.py -v
```

Expected: **all passing** (32 tests total: Task1=5, Task2=6, Task3=2, Task4=8 (accumulated), Task5=10 (accumulated), Task6=2, Task7=3, Task8=4, Task9=6).

Cross-version regression:

```bash
pytest tests/v112_*.py tests/v111_fatal_aware_revert_test.py tests/acceptance_precheck_hints_test.py -v
```

Expected: all green.

---

## Self-Review Checklist

**Spec coverage:**

| Spec task | Plan task | 状态 |
|---|---|---|
| 113-A ux_validation_protocol skill | Task 1 (files) + Task 2 (mount) | ✅ |
| 113-B diagnostic UX cap | Task 3 (schema/prompt) + Task 4 (helpers) + Task 5 (integration) | ✅ |
| 113-C required-flows.json | Task 6 | ✅ |
| 113-D transcript + streak | Task 4 (_parse_tool_history) + Task 7 (streak) | ✅ |
| 113-E prototype_consistency skill | Task 8 | ✅ |
| 113-F gap filling | Task 9 | ✅ |

**Type consistency:**
- `_parse_tool_history(history) -> dict[str, int]` consistent Task 4 定义 / Task 7 streak 使用同类型 ✅
- `_classify_ux_failure(acceptance, history, api_stats) -> tuple[str, bool]` Task 4 定义 / Task 5 调用 ✅
- `_apply_diagnostic_cap(acceptance, raw, reason) -> tuple[float, str]` Task 4 定义 / Task 5+7 复用 ✅
- `_pick_prototype_supplement_agent(agent_configs) -> str | None` Task 9 内部一致 ✅

**Placeholder scan:** no TBD / implement later / fill in details. ✅

---

## Commit Summary

9 独立 commits，conventional format `feat(v113-X): …`：

| Task | Scope | SHA 位置 |
|---|---|---|
| 1 | 113-A files | TBD |
| 2 | 113-A mount | TBD |
| 3 | 113-B schema + prompt | TBD |
| 4 | 113-B helpers | TBD |
| 5 | 113-B _post_process integration | TBD |
| 6 | 113-C required-flows | TBD |
| 7 | 113-D streak | TBD |
| 8 | 113-E prototype skill | TBD |
| 9 | 113-F gap filling | TBD |

---

## 实施顺序 & Deployment

**Phase 1 (v113.0)**: Tasks 1-7 → 单 commit `build: bundle v113.0` → deploy + parallel smoke project 335

**Phase 2 (v113.1)**: Tasks 8-9 → bundle v113.1 → deploy + second smoke

按 spec `docs/superpowers/specs/.../v113-design.md` 的实施顺序给出。user 已授权 subagent-driven-development 全流程执行 + bundle 打包 + deploy + smoke trigger。
