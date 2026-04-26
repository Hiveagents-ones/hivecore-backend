# HiveCore v126 Plan-Critique Adversarial Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在 R2+ fix round 每个 subtask 派发给 agent 之前插入红蓝队对抗 loop —— 让 critic ClaudeCode session 在 agent workspace 主动找 counterexample 证明 plan 会破坏已 passed req, planner 必须加 mitigation 闭合攻击,迭代至 critic 攻不破或 cap=5 轮用尽(force_pass + root_cause)。

**Architecture:** 三层改动: **L1 (Pure Python 基础)** arbiter 决策模块 + planner/critic JSON parser + acceptance 输出 passed_reqs_snapshot; **L2 (Adversarial Engine)** critic 的 ClaudeRunner 调用(readonly 工具) + 修订 loop controller + root_cause reporter; **L3 (Integration)** SECTION_PLAN_CRITIQUE 教 planner 产出格式, container_orchestrator.py subtask dispatch 前触发, Redis 事件 + OSS 落盘 + round 级降级。

**Tech Stack:** Python 3.11, asyncio, pytest, aiohttp, AgentScope A2A, ClaudeRunner subprocess, DashScope anthropic-compatible LLM endpoint, aioboto3 (OSS 上传)。

**Working dir:** `/Users/prayer/yiju/backend` (branch `aliyun`)。部分 prompt 模板在 `orchestration/agent_templates/` 内,不涉及 `/Users/prayer/yiju/deploy/` 修改(对抗 critic 完全由 orchestrator 直接起 ClaudeRunner,无需 slash command)。

---

## Task Ordering Rationale

按 "纯 Python 基础 → 文本对抗引擎 → orchestrator 整合" 递进:
1. **T1-T3**: arbiter / parser / snapshot (pure function, 无依赖, 最快 TDD)
2. **T4**: SECTION_PLAN_CRITIQUE prompt (教 planner 新输出格式)
3. **T5-T6**: critic invocation + loop controller (依赖 T1-T3)
4. **T7**: orchestrator integration (依赖 T4-T6)
5. **T8**: observability (依赖 T7)
6. **T9**: 降级机制 (依赖 T7)
7. **T10**: regression playbook 初始化 (独立, 可平行)

---

## Task 1: Arbiter 决策模块

**根因覆盖:** spec §3 pipeline 的 pass/loop/force_pass 决策逻辑; spec §4.6 迭代示例的状态转移。

**Files:**
- Create: `/Users/prayer/yiju/backend/orchestration/_plan_arbiter.py`
- Test: `/Users/prayer/yiju/backend/tests/v126_plan_arbiter_test.py`

- [ ] **Step 1.1: 写 failing test (决策矩阵 5 分支)**

Create `/Users/prayer/yiju/backend/tests/v126_plan_arbiter_test.py`:

```python
"""v126 T1: Arbiter decision matrix tests."""
import pytest

from orchestration._plan_arbiter import (
    ArbiterDecision,
    arbitrate,
    score_diff,
)


# Fixture: score dicts
def _score(completeness=8, break_risk=2, complexity=5, test_coverage=7):
    return {
        "completeness": completeness,
        "break_risk": break_risk,
        "complexity": complexity,
        "test_coverage": test_coverage,
    }


def test_pass_when_no_counterexamples_and_diff_within_threshold():
    d = arbitrate(
        iter_idx=1,
        planner_score=_score(),
        critic_score=_score(completeness=7, break_risk=3),  # diff 1/1
        counterexamples=[],
        cap=5,
    )
    assert d.verdict == "pass"
    assert d.reason.startswith("clean")


def test_loop_when_counterexamples_present():
    d = arbitrate(
        iter_idx=1,
        planner_score=_score(),
        critic_score=_score(break_risk=8),
        counterexamples=[{"target_req": "req-1", "evidence": "..."}],
        cap=5,
    )
    assert d.verdict == "loop"


def test_force_pass_when_cap_reached():
    d = arbitrate(
        iter_idx=5,
        planner_score=_score(),
        critic_score=_score(break_risk=9),
        counterexamples=[{"target_req": "req-1", "evidence": "..."}],
        cap=5,
    )
    assert d.verdict == "force_pass"
    assert "cap_exhausted" in d.reason


def test_cognitive_divergence_passes_after_one_revision():
    # No CE but score diff > threshold → 认知分歧一轮修订后 pass
    d_iter1 = arbitrate(
        iter_idx=1,
        planner_score=_score(completeness=9, break_risk=1),
        critic_score=_score(completeness=3, break_risk=8),  # 6/7 diff, no CE
        counterexamples=[],
        cap=5,
    )
    assert d_iter1.verdict == "loop"  # 第一轮先迫修

    d_iter2 = arbitrate(
        iter_idx=2,
        planner_score=_score(completeness=9, break_risk=1),
        critic_score=_score(completeness=3, break_risk=8),
        counterexamples=[],
        cap=5,
    )
    assert d_iter2.verdict == "pass"  # 再无 CE 即通过


def test_score_diff_helper():
    diff = score_diff(_score(), _score(completeness=6, break_risk=5))
    assert diff["completeness"] == 2
    assert diff["break_risk"] == 3
    assert diff["complexity"] == 0
```

- [ ] **Step 1.2: Run test to verify failure**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v126_plan_arbiter_test.py -v 2>&1 | head -30
```

Expected: `ModuleNotFoundError: No module named 'orchestration._plan_arbiter'`

- [ ] **Step 1.3: Implement `_plan_arbiter.py`**

Create `/Users/prayer/yiju/backend/orchestration/_plan_arbiter.py`:

```python
# -*- coding: utf-8 -*-
"""v126 Plan-Critique arbiter decision logic.

Pure-Python decision module. Given per-iteration planner output (plan +
self_score) and critic output (counterexamples + critic_score), decides
whether to pass the plan, loop (let planner revise), or force_pass at cap.

No LLM calls, no I/O. Caller (_plan_critique.py) handles persistence
and loop orchestration.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


_AXES = ("completeness", "break_risk", "complexity", "test_coverage")

# Total-score diff threshold (sum across axes) for pass
_TOTAL_DIFF_THRESHOLD = 8  # sum of all axis diffs; above this = divergence

# Per-axis threshold overrides (break_risk stricter than others)
_BREAK_RISK_STRICT = 3


@dataclass
class ArbiterDecision:
    verdict: str       # "pass" | "loop" | "force_pass"
    reason: str        # short human-readable reason string
    iter_idx: int
    score_diff_axes: dict[str, int]
    ce_count: int


def score_diff(planner_score: dict, critic_score: dict) -> dict[str, int]:
    """Return per-axis |planner - critic|. Missing axes → 0."""
    out = {}
    for axis in _AXES:
        p = int(planner_score.get(axis, 0) or 0)
        c = int(critic_score.get(axis, 0) or 0)
        out[axis] = abs(p - c)
    return out


def arbitrate(
    iter_idx: int,
    planner_score: dict,
    critic_score: dict,
    counterexamples: list[dict],
    cap: int = 5,
) -> ArbiterDecision:
    """Decide pass / loop / force_pass for one iteration.

    Rules (in order):
        1. iter_idx >= cap → force_pass (cap_exhausted)
        2. counterexamples > 0 → loop (ce_present)
        3. ce=0 AND diff within thresholds → pass (clean)
        4. ce=0 AND diff beyond thresholds AND iter_idx == 1 → loop (divergence)
        5. ce=0 AND iter_idx >= 2 → pass (divergence_accepted)
    """
    diff = score_diff(planner_score, critic_score)
    ce_count = len(counterexamples or [])

    if iter_idx >= cap:
        return ArbiterDecision(
            verdict="force_pass",
            reason=f"cap_exhausted iter={iter_idx}",
            iter_idx=iter_idx,
            score_diff_axes=diff,
            ce_count=ce_count,
        )

    if ce_count > 0:
        return ArbiterDecision(
            verdict="loop",
            reason=f"ce_present n={ce_count}",
            iter_idx=iter_idx,
            score_diff_axes=diff,
            ce_count=ce_count,
        )

    total = sum(diff.values())
    strict_violated = diff.get("break_risk", 0) > _BREAK_RISK_STRICT
    within_threshold = total <= _TOTAL_DIFF_THRESHOLD and not strict_violated

    if within_threshold:
        return ArbiterDecision(
            verdict="pass",
            reason="clean no_ce_within_diff",
            iter_idx=iter_idx,
            score_diff_axes=diff,
            ce_count=0,
        )

    if iter_idx == 1:
        return ArbiterDecision(
            verdict="loop",
            reason="divergence no_ce_over_diff",
            iter_idx=iter_idx,
            score_diff_axes=diff,
            ce_count=0,
        )

    return ArbiterDecision(
        verdict="pass",
        reason="divergence_accepted after_one_revision",
        iter_idx=iter_idx,
        score_diff_axes=diff,
        ce_count=0,
    )
```

- [ ] **Step 1.4: Run test to verify pass**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v126_plan_arbiter_test.py -v 2>&1 | tail -15
```

Expected: `5 passed`

- [ ] **Step 1.5: Commit**

```bash
cd /Users/prayer/yiju/backend
git add orchestration/_plan_arbiter.py tests/v126_plan_arbiter_test.py
git commit -m "feat(v126-T1): arbiter decision module for plan-critique loop"
```

---

## Task 2: Planner / Critic JSON Output Parser

**根因覆盖:** spec §4.2 planner JSON, §4.3 critic JSON, §6.1-6.2 malformed retry。

**Files:**
- Modify: `/Users/prayer/yiju/backend/orchestration/_plan_arbiter.py` (extend)
- Test: `/Users/prayer/yiju/backend/tests/v126_plan_parser_test.py`

- [ ] **Step 2.1: 写 failing test (parser)**

Create `/Users/prayer/yiju/backend/tests/v126_plan_parser_test.py`:

```python
"""v126 T2: planner/critic JSON output parser."""
import pytest

from orchestration._plan_arbiter import (
    parse_planner_output,
    parse_critic_output,
    ParseResult,
)


def test_parse_valid_planner_output():
    raw = """
Here is my plan:

```json
{
  "brainstorm": "req-005 relies on Gantt drag",
  "spec": "add resize handle",
  "plan": [{"file": "src/Gantt.jsx", "action": "edit"}],
  "mitigations": {"req-005": "keep eventDrop"},
  "self_score": {"completeness": 8, "break_risk": 2, "complexity": 5, "test_coverage": 7}
}
```
"""
    r = parse_planner_output(raw)
    assert r.ok
    assert r.data["plan"][0]["file"] == "src/Gantt.jsx"
    assert r.data["self_score"]["completeness"] == 8


def test_parse_planner_missing_mitigations_field():
    raw = '{"plan": [], "self_score": {"completeness": 1, "break_risk": 1, "complexity": 1, "test_coverage": 1}}'
    r = parse_planner_output(raw)
    assert not r.ok
    assert "mitigations" in r.error


def test_parse_planner_malformed_json():
    r = parse_planner_output("not json at all")
    assert not r.ok
    assert "json" in r.error.lower()


def test_parse_planner_score_clamp():
    """Scores outside 0-10 get clamped (not rejected)."""
    raw = (
        '{"plan": [], "mitigations": {}, '
        '"self_score": {"completeness": 15, "break_risk": -3, '
        '"complexity": 5, "test_coverage": 7}}'
    )
    r = parse_planner_output(raw)
    assert r.ok
    assert r.data["self_score"]["completeness"] == 10
    assert r.data["self_score"]["break_risk"] == 0


def test_parse_valid_critic_output():
    raw = """
```json
{
  "counterexamples": [
    {"target_req": "req-478-005", "attack_dim": "break_risk",
     "evidence": "Gantt.jsx:142 depends on FullCalendar eventDrop",
     "severity": "high"}
  ],
  "critic_score": {"completeness": 6, "break_risk": 8, "complexity": 6, "test_coverage": 4},
  "verdict": "breaks 1 passed reqs"
}
```
"""
    r = parse_critic_output(raw)
    assert r.ok
    assert len(r.data["counterexamples"]) == 1
    assert r.data["counterexamples"][0]["target_req"] == "req-478-005"


def test_parse_critic_empty_counterexamples():
    raw = '{"counterexamples": [], "critic_score": {"completeness":8,"break_risk":2,"complexity":5,"test_coverage":7}, "verdict": "clean"}'
    r = parse_critic_output(raw)
    assert r.ok
    assert r.data["counterexamples"] == []


def test_parse_critic_drops_malformed_ce_entries():
    raw = (
        '{"counterexamples": ['
        '{"target_req": "r1", "evidence": "real one"},'
        '{"target_req": "r2"},'  # missing evidence
        '"not_an_object"'  # garbage
        '], "critic_score": {"completeness":5,"break_risk":5,"complexity":5,"test_coverage":5}, "verdict":"..."}'
    )
    r = parse_critic_output(raw)
    assert r.ok
    # Only the fully-formed CE kept
    assert len(r.data["counterexamples"]) == 1
    assert r.data["counterexamples"][0]["target_req"] == "r1"
```

- [ ] **Step 2.2: Run test, confirm failure**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v126_plan_parser_test.py -v 2>&1 | tail -20
```

Expected: `ImportError: cannot import name 'parse_planner_output' from 'orchestration._plan_arbiter'`

- [ ] **Step 2.3: Add parser functions to `_plan_arbiter.py`**

Append to `/Users/prayer/yiju/backend/orchestration/_plan_arbiter.py`:

```python
import json
import re
from dataclasses import field


@dataclass
class ParseResult:
    ok: bool
    data: dict = field(default_factory=dict)
    error: str = ""


_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*\n(\{.*?\})\s*\n```", re.DOTALL)


def _extract_json(raw: str) -> str | None:
    """Extract JSON from text, preferring fenced blocks, else first {...}."""
    if not raw:
        return None
    m = _JSON_BLOCK_RE.search(raw)
    if m:
        return m.group(1)
    # Fallback: greedy match of first outermost { ... }
    first = raw.find("{")
    last = raw.rfind("}")
    if first != -1 and last != -1 and last > first:
        return raw[first:last + 1]
    return None


def _clamp_score_axis(v: Any) -> int:
    try:
        iv = int(v)
    except (TypeError, ValueError):
        iv = 0
    return max(0, min(10, iv))


def _normalize_score_dict(d: Any) -> dict[str, int]:
    if not isinstance(d, dict):
        return {a: 0 for a in _AXES}
    return {a: _clamp_score_axis(d.get(a, 0)) for a in _AXES}


def parse_planner_output(raw: str) -> ParseResult:
    """Parse planner LLM output into dict with required fields.

    Required keys: plan (list), mitigations (dict), self_score (4-axis dict).
    Optional keys: brainstorm (str), spec (str).
    Score values clamped to 0-10. Missing required keys → ok=False.
    """
    js = _extract_json(raw)
    if js is None:
        return ParseResult(ok=False, error="json_not_found")
    try:
        parsed = json.loads(js)
    except json.JSONDecodeError as e:
        return ParseResult(ok=False, error=f"json_decode_error: {e}")
    if not isinstance(parsed, dict):
        return ParseResult(ok=False, error="not_object")
    for required in ("plan", "mitigations", "self_score"):
        if required not in parsed:
            return ParseResult(ok=False, error=f"missing_field: {required}")
    parsed["self_score"] = _normalize_score_dict(parsed.get("self_score"))
    if not isinstance(parsed.get("plan"), list):
        parsed["plan"] = []
    if not isinstance(parsed.get("mitigations"), dict):
        parsed["mitigations"] = {}
    parsed.setdefault("brainstorm", "")
    parsed.setdefault("spec", "")
    return ParseResult(ok=True, data=parsed)


def parse_critic_output(raw: str) -> ParseResult:
    """Parse critic LLM output into dict with required fields.

    Required keys: counterexamples (list), critic_score (4-axis dict),
    verdict (str). Malformed CE entries dropped; score clamped.
    """
    js = _extract_json(raw)
    if js is None:
        return ParseResult(ok=False, error="json_not_found")
    try:
        parsed = json.loads(js)
    except json.JSONDecodeError as e:
        return ParseResult(ok=False, error=f"json_decode_error: {e}")
    if not isinstance(parsed, dict):
        return ParseResult(ok=False, error="not_object")
    for required in ("counterexamples", "critic_score", "verdict"):
        if required not in parsed:
            return ParseResult(ok=False, error=f"missing_field: {required}")
    # Sanitize counterexamples
    raw_ces = parsed.get("counterexamples") or []
    clean_ces = []
    if isinstance(raw_ces, list):
        for entry in raw_ces:
            if not isinstance(entry, dict):
                continue
            if not entry.get("target_req") or not entry.get("evidence"):
                continue
            clean_ces.append(entry)
    parsed["counterexamples"] = clean_ces
    parsed["critic_score"] = _normalize_score_dict(parsed.get("critic_score"))
    return ParseResult(ok=True, data=parsed)
```

- [ ] **Step 2.4: Run test to verify pass**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v126_plan_parser_test.py -v 2>&1 | tail -15
```

Expected: `7 passed`

- [ ] **Step 2.5: Commit**

```bash
cd /Users/prayer/yiju/backend
git add orchestration/_plan_arbiter.py tests/v126_plan_parser_test.py
git commit -m "feat(v126-T2): planner/critic JSON output parser"
```

---

## Task 3: passed_reqs_snapshot Generation

**根因覆盖:** spec §5.1 前置 context 的 `passed_reqs_snapshot`; critic 需要上轮 passed req 列表 + 验证线索。

**Files:**
- Create: `/Users/prayer/yiju/backend/orchestration/_passed_reqs_snapshot.py`
- Test: `/Users/prayer/yiju/backend/tests/v126_passed_reqs_snapshot_test.py`

- [ ] **Step 3.1: 写 failing test**

Create `/Users/prayer/yiju/backend/tests/v126_passed_reqs_snapshot_test.py`:

```python
"""v126 T3: passed_reqs_snapshot generation from acceptance result."""
from orchestration._passed_reqs_snapshot import build_passed_reqs_snapshot


_FAKE_ACCEPTANCE_RESULT = {
    "status": "failed",
    "score": 0.41,
    "per_requirement": {
        "req-478-001": {"score": 0.95, "passed": True,
                        "reason": "OK", "endpoint": "/api/tasks"},
        "req-478-002": {"score": 0.3, "passed": False,
                        "reason": "missing"},
        "req-478-003": {"score": 1.0, "passed": True,
                        "reason": "OK", "files": ["src/Gantt.jsx"]},
        # Malformed row → skip safely
        "req-478-004": "garbage-string",
    },
    "recommendations": [
        "req-478-002: 实现 POST /api/tasks/bulk endpoint",
    ],
}


def test_snapshot_contains_only_passed_reqs():
    snap = build_passed_reqs_snapshot(_FAKE_ACCEPTANCE_RESULT)
    ids = {entry["req_id"] for entry in snap}
    assert ids == {"req-478-001", "req-478-003"}


def test_snapshot_entry_schema():
    snap = build_passed_reqs_snapshot(_FAKE_ACCEPTANCE_RESULT)
    r001 = next(e for e in snap if e["req_id"] == "req-478-001")
    assert r001["score"] >= 0.9
    assert r001["passed"] is True
    assert "endpoint" in r001["hints"]
    assert r001["hints"]["endpoint"] == "/api/tasks"


def test_snapshot_handles_empty_acceptance():
    assert build_passed_reqs_snapshot({}) == []
    assert build_passed_reqs_snapshot({"per_requirement": {}}) == []


def test_snapshot_skips_malformed_rows():
    snap = build_passed_reqs_snapshot(_FAKE_ACCEPTANCE_RESULT)
    ids = {entry["req_id"] for entry in snap}
    assert "req-478-004" not in ids


def test_snapshot_normalizes_score_greater_than_1():
    """v114 LLM sometimes returns 0-100 scale instead of 0-1."""
    acc = {
        "per_requirement": {
            "req-X": {"score": 95, "passed": True, "reason": "OK"},
        }
    }
    snap = build_passed_reqs_snapshot(acc)
    assert len(snap) == 1
    assert 0.9 <= snap[0]["score"] <= 1.0
```

- [ ] **Step 3.2: Run test to verify failure**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v126_passed_reqs_snapshot_test.py -v 2>&1 | tail -10
```

Expected: `ModuleNotFoundError: No module named 'orchestration._passed_reqs_snapshot'`

- [ ] **Step 3.3: Implement `_passed_reqs_snapshot.py`**

Create `/Users/prayer/yiju/backend/orchestration/_passed_reqs_snapshot.py`:

```python
# -*- coding: utf-8 -*-
"""v126 passed_reqs_snapshot builder.

Consumed by plan-critique as red-team attack targets. Entries include
validation hints (endpoint / files / selectors) when available in the
acceptance per_requirement result.
"""
from __future__ import annotations

from typing import Any


_HINT_KEYS = ("endpoint", "files", "selectors", "curl", "test_commands")


def _normalize_score(raw: Any) -> float:
    try:
        s = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if s > 1.0:
        s = s / 100.0
    return max(0.0, min(1.0, s))


def build_passed_reqs_snapshot(acceptance_result: dict | None) -> list[dict]:
    """Build list of passed req entries from acceptance output.

    Each entry:
        {
            "req_id": "req-478-001",
            "score": 0.95,
            "passed": True,
            "reason": "short explanation",
            "hints": {
                "endpoint": "/api/tasks",     # if present
                "files": [...],               # if present
                "selectors": [...],           # if present
            }
        }

    Malformed per_requirement rows (non-dict values, missing fields) are
    silently skipped. Score > 1.0 normalized to 0-1 (acceptance LLMs
    occasionally return 0-100 scale).
    """
    if not isinstance(acceptance_result, dict):
        return []
    per_req = acceptance_result.get("per_requirement", {}) or {}
    if not isinstance(per_req, dict):
        return []

    out: list[dict] = []
    for req_id, rdata in per_req.items():
        if not isinstance(rdata, dict):
            continue
        if not rdata.get("passed", False):
            continue
        score = _normalize_score(rdata.get("score", 0))
        hints = {k: rdata[k] for k in _HINT_KEYS if k in rdata}
        out.append({
            "req_id": str(req_id),
            "score": score,
            "passed": True,
            "reason": str(rdata.get("reason", ""))[:200],
            "hints": hints,
        })
    return out
```

- [ ] **Step 3.4: Run test to verify pass**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v126_passed_reqs_snapshot_test.py -v 2>&1 | tail -10
```

Expected: `5 passed`

- [ ] **Step 3.5: Commit**

```bash
cd /Users/prayer/yiju/backend
git add orchestration/_passed_reqs_snapshot.py tests/v126_passed_reqs_snapshot_test.py
git commit -m "feat(v126-T3): passed_reqs_snapshot builder for plan-critique context"
```

---

## Task 4: SECTION_PLAN_CRITIQUE Planner Prompt

**根因覆盖:** spec §4.2 planner output contract; agent 必须学会输出 brainstorm/spec/plan/mitigations/self_score 四段 JSON。

**Files:**
- Modify: `/Users/prayer/yiju/backend/orchestration/agent_templates/_base.py` (append SECTION_PLAN_CRITIQUE)
- Modify: `/Users/prayer/yiju/backend/orchestration/agent_templates/code_backend.py` (inject `{plan_critique}` placeholder)
- Modify: `/Users/prayer/yiju/backend/orchestration/agent_templates/code_frontend.py`
- Modify: `/Users/prayer/yiju/backend/orchestration/agent_templates/design.py`
- Modify: `/Users/prayer/yiju/backend/orchestration/agent_templates/research.py`
- Test: `/Users/prayer/yiju/backend/tests/v126_section_plan_critique_test.py`

- [ ] **Step 4.1: 写 failing test**

Create `/Users/prayer/yiju/backend/tests/v126_section_plan_critique_test.py`:

```python
"""v126 T4: SECTION_PLAN_CRITIQUE presence + wiring tests."""
from orchestration.agent_templates import _base


def test_section_plan_critique_exists():
    assert hasattr(_base, "SECTION_PLAN_CRITIQUE")
    s = _base.SECTION_PLAN_CRITIQUE
    # Core required output contract keywords
    for needle in (
        "brainstorm",
        "spec",
        "plan",
        "mitigations",
        "self_score",
        "completeness",
        "break_risk",
        "complexity",
        "test_coverage",
    ):
        assert needle in s, f"SECTION_PLAN_CRITIQUE missing key: {needle}"


def test_section_plan_critique_explains_when_triggered():
    s = _base.SECTION_PLAN_CRITIQUE
    # Must clarify: only on R2+ fix rounds
    assert "fix" in s.lower() or "修复" in s or "修订" in s


def test_section_plan_critique_explains_passed_reqs_protection():
    s = _base.SECTION_PLAN_CRITIQUE
    assert "passed" in s.lower() or "已通过" in s or "不破坏" in s


def test_code_backend_template_injects_section():
    from orchestration.agent_templates import code_backend
    # CLAUDE_MD has been .replace()'d at import time, so the SECTION text
    # should appear in the final string
    assert "plan_critique" not in code_backend.CLAUDE_MD or \
        "self_score" in code_backend.CLAUDE_MD, \
        "SECTION_PLAN_CRITIQUE not substituted into code_backend.CLAUDE_MD"
    assert "brainstorm" in code_backend.CLAUDE_MD
    assert "mitigations" in code_backend.CLAUDE_MD


def test_code_frontend_template_injects_section():
    from orchestration.agent_templates import code_frontend
    assert "brainstorm" in code_frontend.CLAUDE_MD
    assert "mitigations" in code_frontend.CLAUDE_MD


def test_design_template_injects_section():
    from orchestration.agent_templates import design
    assert "brainstorm" in design.CLAUDE_MD
    assert "mitigations" in design.CLAUDE_MD


def test_research_template_injects_section():
    from orchestration.agent_templates import research
    assert "brainstorm" in research.CLAUDE_MD
    assert "mitigations" in research.CLAUDE_MD
```

- [ ] **Step 4.2: Run test, confirm failure**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v126_section_plan_critique_test.py -v 2>&1 | tail -12
```

Expected: `AttributeError: module 'orchestration.agent_templates._base' has no attribute 'SECTION_PLAN_CRITIQUE'`

- [ ] **Step 4.3: Append SECTION_PLAN_CRITIQUE to `_base.py`**

Append to `/Users/prayer/yiju/backend/orchestration/agent_templates/_base.py`:

```python

SECTION_PLAN_CRITIQUE = """\
## 修复轮计划对抗 (仅 R2+ 修复轮)

**触发条件**: 每次 orchestrator 给你派发 subtask 时,如果当前 round 是修复轮(R2 及之后),
你收到的 task description 里会标明 `[PLAN_CRITIQUE_REQUIRED]`。
在开始 edit/write/bash 之前,你必须先输出一段 JSON 计划,让 critic 独立审查。

**你需要输出的 plan JSON 格式**:

```json
{
  "brainstorm": "当前 subtask 的业务理解 + 你知道哪些已 passed req 依赖相关代码",
  "spec": "当前 subtask 的边界描述(必须做什么 + 明确不做什么)",
  "plan": [
    {"file": "src/xx.jsx", "action": "edit", "lines": "10-20",
     "intent": "这一步具体做什么"}
  ],
  "mitigations": {
    "req-xxx": "我会用 [具体方法] 保护 req-xxx, 不让它破坏",
    "req-yyy": "..."
  },
  "self_score": {
    "completeness": 0-10,
    "break_risk": 0-10,
    "complexity": 0-10,
    "test_coverage": 0-10
  }
}
```

**重点**:
- `mitigations` 必须针对 orchestrator 在 task 里附带的 `passed_reqs` 列表, 每个你计划接触的文件相关的 passed req 都要声明保护方法
- 空的 `mitigations` 只有在你 100% 确定当前改动不可能影响任何 passed req 时才允许
- `self_score`:
  - `completeness`: plan 是否覆盖当前 subtask 目标 (10 = 完整, 0 = 缺失关键步骤)
  - `break_risk`: plan 破坏已 passed req 的风险 (10 = 极高风险, 0 = 零风险)
  - `complexity`: plan 改动幅度 (10 = 大重构, 0 = 一处小修)
  - `test_coverage`: plan 里给的验证方式是否充分 (10 = 有明确 test/curl, 0 = 无)

**对抗流程**:
1. 你先输出上述 JSON → orchestrator 把你的 plan 交给 critic session 审查
2. critic 会读 workspace 代码 + passed_reqs 列表, 主动找 counterexample 证明你的 plan 会破坏某个 passed req
3. 如果 critic 找到 counterexamples, orchestrator 会把它们塞回给你, 你必须:
   - 针对每条 counterexample 在新 plan 的 mitigations 里明确如何规避
   - 或者修改 plan 本身 (换方式)
4. 最多 5 轮迭代, 用尽后 orchestrator 会 force-pass 并归档 root_cause
5. **plan 被 pass 之后, 你才可以开始真正的 edit/write/bash 操作**
"""
```

- [ ] **Step 4.4: Wire into `code_backend.py`**

Modify `/Users/prayer/yiju/backend/orchestration/agent_templates/code_backend.py`:

Change the import block (currently lines 16-23):

```python
from ._base import (
    SECTION_GIT,
    SECTION_NETWORK,
    SECTION_PEER_COMM,
    SECTION_PLAN_CRITIQUE,
    SECTION_REFLECTION,
    SECTION_SERVICE_MGMT,
    SECTION_WORKFLOW,
)
```

Add `{plan_critique}` placeholder into CLAUDE_MD template (before the closing `"""`, after `{peer_comm}`):

```python
{network}
{service_mgmt}
{reflection}
{workflow}
{git}
{peer_comm}
{plan_critique}
"""
```

Add corresponding `.replace(...)` call to the chain:

```python
.replace(
    "{peer_comm}", SECTION_PEER_COMM,
).replace(
    "{plan_critique}", SECTION_PLAN_CRITIQUE,
)
```

- [ ] **Step 4.5: Wire into `code_frontend.py`, `design.py`, `research.py`**

Apply the same import + placeholder + .replace() pattern to each of:
- `/Users/prayer/yiju/backend/orchestration/agent_templates/code_frontend.py`
- `/Users/prayer/yiju/backend/orchestration/agent_templates/design.py`
- `/Users/prayer/yiju/backend/orchestration/agent_templates/research.py`

For each file:
1. Add `SECTION_PLAN_CRITIQUE` to the `from ._base import (...)` tuple (alphabetical)
2. Add `{plan_critique}` placeholder line after the last existing placeholder in CLAUDE_MD (or equivalent template string)
3. Add `.replace("{plan_critique}", SECTION_PLAN_CRITIQUE)` to the chain tail

- [ ] **Step 4.6: Run test to verify pass**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v126_section_plan_critique_test.py -v 2>&1 | tail -12
```

Expected: `7 passed`

- [ ] **Step 4.7: Commit**

```bash
cd /Users/prayer/yiju/backend
git add orchestration/agent_templates/_base.py \
  orchestration/agent_templates/code_backend.py \
  orchestration/agent_templates/code_frontend.py \
  orchestration/agent_templates/design.py \
  orchestration/agent_templates/research.py \
  tests/v126_section_plan_critique_test.py
git commit -m "feat(v126-T4): SECTION_PLAN_CRITIQUE teaches planner output contract"
```

---

## Task 5: Critic ClaudeRunner Invocation

**根因覆盖:** spec §4.1 critic = workspace ClaudeCode session; §4.4 readonly tools + passed_reqs context; §6.1 session 异常。

**Files:**
- Create: `/Users/prayer/yiju/backend/orchestration/_plan_critique.py` (part 1 — critic runner)
- Test: `/Users/prayer/yiju/backend/tests/v126_critic_runner_test.py`

- [ ] **Step 5.1: 写 failing test (critic invocation with fake runner)**

Create `/Users/prayer/yiju/backend/tests/v126_critic_runner_test.py`:

```python
"""v126 T5: critic ClaudeRunner invocation tests."""
import pytest
from unittest.mock import AsyncMock, MagicMock

from orchestration._plan_critique import (
    run_critic,
    build_critic_prompt,
    CRITIC_DISALLOWED_TOOLS,
)


def test_critic_disallowed_tools_covers_write_surface():
    """Critic must not be able to mutate workspace."""
    # Block every common write/exec surface in Claude Code
    for tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        assert tool in CRITIC_DISALLOWED_TOOLS, (
            f"{tool} missing from CRITIC_DISALLOWED_TOOLS"
        )


def test_build_critic_prompt_embeds_passed_reqs():
    planner_output = {
        "plan": [{"file": "src/Gantt.jsx", "action": "edit"}],
        "mitigations": {},
        "self_score": {"completeness": 8, "break_risk": 3, "complexity": 5, "test_coverage": 5},
    }
    passed_snap = [
        {"req_id": "req-005", "score": 0.95, "passed": True,
         "reason": "drag works", "hints": {"selectors": [".gantt-bar"]}},
    ]
    prompt = build_critic_prompt(
        subtask_description="Add resize handle to Gantt",
        planner_output=planner_output,
        passed_reqs_snapshot=passed_snap,
        regression_playbook=["pattern-A: removing eventDrop breaks drag"],
        prior_counterexamples=[],
    )
    assert "req-005" in prompt
    assert "Gantt.jsx" in prompt
    assert "counterexample" in prompt.lower()
    assert "pattern-A" in prompt
    # Must instruct critic it's read-only
    assert "read" in prompt.lower() and ("only" in prompt.lower() or "不可" in prompt or "不能" in prompt)


def test_build_critic_prompt_embeds_prior_counterexamples_for_loop():
    prompt = build_critic_prompt(
        subtask_description="x",
        planner_output={"plan": [], "mitigations": {"req-X": "use wrapper"},
                        "self_score": {"completeness": 5, "break_risk": 5,
                                        "complexity": 5, "test_coverage": 5}},
        passed_reqs_snapshot=[],
        regression_playbook=[],
        prior_counterexamples=[
            {"target_req": "req-X", "evidence": "will break because Y"},
        ],
    )
    # On subsequent rounds, critic must see prior CEs + asked to verify mitigations
    assert "prior" in prompt.lower() or "上轮" in prompt or "上一轮" in prompt
    assert "will break because Y" in prompt


@pytest.mark.asyncio
async def test_run_critic_returns_parsed_output_on_success():
    fake_runner = MagicMock()
    fake_result = MagicMock()
    fake_result.text = (
        '```json\n'
        '{"counterexamples": [], '
        '"critic_score": {"completeness": 7, "break_risk": 2, "complexity": 5, "test_coverage": 6}, '
        '"verdict": "clean"}\n'
        '```'
    )
    fake_result.return_code = 0
    fake_runner.run = AsyncMock(return_value=fake_result)

    result = await run_critic(
        runner=fake_runner,
        cwd="/workspace/backend",
        prompt="critic prompt body",
        cli_config={"model": "qwen3-coder-next", "anthropic_api_key": "x", "anthropic_base_url": "y"},
    )
    assert result.ok
    assert result.data["verdict"] == "clean"
    # Assert --disallowed-tools was passed
    _, call_kwargs = fake_runner.run.call_args
    assert "disallowed_tools" in call_kwargs
    assert "Edit" in call_kwargs["disallowed_tools"]


@pytest.mark.asyncio
async def test_run_critic_retries_once_on_malformed_output():
    fake_runner = MagicMock()
    bad = MagicMock(); bad.text = "no json here"; bad.return_code = 0
    good = MagicMock()
    good.text = '{"counterexamples": [], "critic_score": {"completeness":5,"break_risk":5,"complexity":5,"test_coverage":5}, "verdict":"clean"}'
    good.return_code = 0
    fake_runner.run = AsyncMock(side_effect=[bad, good])

    result = await run_critic(
        runner=fake_runner,
        cwd="/workspace/backend",
        prompt="critic prompt",
        cli_config={},
    )
    assert result.ok
    assert fake_runner.run.call_count == 2


@pytest.mark.asyncio
async def test_run_critic_gives_up_after_retry_failure():
    fake_runner = MagicMock()
    bad = MagicMock(); bad.text = "no json"; bad.return_code = 0
    fake_runner.run = AsyncMock(side_effect=[bad, bad])

    result = await run_critic(
        runner=fake_runner,
        cwd="/workspace/backend",
        prompt="x",
        cli_config={},
    )
    assert not result.ok
    assert "malformed" in result.error.lower()
```

- [ ] **Step 5.2: Run test, confirm failure**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v126_critic_runner_test.py -v 2>&1 | tail -15
```

Expected: `ModuleNotFoundError: No module named 'orchestration._plan_critique'`

- [ ] **Step 5.3: Implement `_plan_critique.py` critic runner**

Create `/Users/prayer/yiju/backend/orchestration/_plan_critique.py`:

```python
# -*- coding: utf-8 -*-
"""v126 Plan-Critique adversarial loop.

Red team (critic) = fresh ClaudeCode session in the agent's workspace,
with a read-only tool set, whose job is to find counterexamples proving
the planner's plan will break a passed requirement.

This module contains:
    - CRITIC_DISALLOWED_TOOLS: list of tool names the critic cannot use
    - build_critic_prompt: assemble the attack prompt
    - run_critic: invoke ClaudeRunner once, parse output, retry once on
      malformed JSON
    - (T6) run_adversarial_loop: orchestrate planner/critic/arbiter until
      pass/force_pass
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

from orchestration._plan_arbiter import (
    ParseResult,
    parse_critic_output,
    parse_planner_output,
)

logger = logging.getLogger(__name__)


# Every tool that can mutate workspace/disk/network outbound. The critic
# may *read* anything but must never edit. Specific tool names are what
# Claude Code CLI accepts via --disallowed-tools.
CRITIC_DISALLOWED_TOOLS = [
    "Edit",
    "Write",
    "MultiEdit",
    "NotebookEdit",
    # WebFetch/WebSearch blocked to keep critic localized to the workspace
    "WebFetch",
    "WebSearch",
]


@dataclass
class CriticResult:
    ok: bool
    data: dict = field(default_factory=dict)
    raw_text: str = ""
    error: str = ""


def build_critic_prompt(
    subtask_description: str,
    planner_output: dict,
    passed_reqs_snapshot: list[dict],
    regression_playbook: list[str],
    prior_counterexamples: list[dict],
) -> str:
    """Compose the critic attack prompt.

    Arguments:
        subtask_description: Full subtask text (what agent is being asked to do).
        planner_output: Parsed planner JSON (plan, mitigations, self_score).
        passed_reqs_snapshot: From _passed_reqs_snapshot.build_passed_reqs_snapshot.
        regression_playbook: Short list of past-round break patterns.
        prior_counterexamples: Previous iteration's CE list (empty for iter 1).

    Returns:
        Prompt string to feed to ClaudeRunner.
    """
    planner_json = json.dumps(planner_output, ensure_ascii=False, indent=2)
    snap_lines = "\n".join(
        f"- {e['req_id']}: {e.get('reason', '')[:80]} | hints={e.get('hints', {})}"
        for e in passed_reqs_snapshot
    ) or "(no passed reqs yet)"
    playbook_lines = "\n".join(f"- {p}" for p in regression_playbook) or "(empty)"
    prior_ce_block = ""
    if prior_counterexamples:
        prior_ce_json = json.dumps(prior_counterexamples, ensure_ascii=False, indent=2)
        prior_ce_block = (
            f"\n\n## Prior iteration counterexamples (上轮攻击)\n"
            f"The planner already received these. Verify the new plan's mitigations "
            f"actually close them, AND find any new attack surface.\n\n"
            f"```json\n{prior_ce_json}\n```\n"
        )

    return f"""\
你是 HiveCore fix-round plan 对抗系统的 **红队 critic**。

## 你的任务

planner (蓝队) agent 即将执行一个 subtask,他/她给出了一份修改计划。你的任务是**攻击这份 plan**: 找出具体的 counterexample 证明 plan 会破坏某个已经通过的 requirement。

你**只能读,不能改**。允许的工具: Read, Grep, Glob, Bash (只读子集: grep / git blame / git log / ls / find / cat / head / tail / npm ls / node --eval for analysis)。禁止 Edit, Write, MultiEdit, WebFetch, WebSearch (已通过 --disallowed-tools 拦截)。

## 当前 subtask

{subtask_description}

## Planner 的计划

```json
{planner_json}
```

## 已通过的 requirements (攻击目标 —— 你要证明 plan 会破坏其中之一)

{snap_lines}

## 回归模式 playbook (历史上这些改动曾造成破坏)

{playbook_lines}
{prior_ce_block}
## 你要输出的 JSON

```json
{{
  "counterexamples": [
    {{
      "target_req": "req-xxx",
      "attack_dim": "completeness|break_risk|complexity|test_coverage",
      "evidence": "在 <file>:<line> 依赖 X, plan 的 [第 N 步] 会移除/改变 X, 因此 req-xxx 的 [验证方式] 会失败",
      "severity": "high|medium|low"
    }}
  ],
  "critic_score": {{
    "completeness": 0-10,
    "break_risk": 0-10,
    "complexity": 0-10,
    "test_coverage": 0-10
  }},
  "verdict": "breaks N passed reqs | clean | divergent"
}}
```

## 规则

1. Counterexample 必须**具体**: 至少给出 file:line 或 symbol name, 不接受"可能会破坏"这种笼统说法
2. 如果 planner 声明了 mitigation, 你要验证 mitigation 是否真能闭合攻击; 若不能, 把理由写进 evidence
3. 如果你**找不到任何 counterexample**, 输出空 `counterexamples: []` + verdict "clean" —— **这是合法结果,不要凑数**
4. 用 Bash 子集查 imports / git blame / 依赖链以加强证据,不要纯靠推理
5. 只输出 JSON 块,不要其他文字

开始攻击。
"""


async def run_critic(
    runner: Any,
    cwd: str,
    prompt: str,
    cli_config: dict,
    max_turns: int = 20,
    idle_timeout: int = 180,
) -> CriticResult:
    """Invoke ClaudeRunner once (with 1 retry on malformed JSON).

    Args:
        runner: ClaudeRunner instance (or mock with .run() AsyncMock).
        cwd: Agent workspace path (/workspace/backend, /workspace/frontend, ...).
        prompt: Critic prompt (from build_critic_prompt).
        cli_config: Dict with model, anthropic_api_key, anthropic_base_url,
            optional disable_thinking.
        max_turns / idle_timeout: ClaudeRunner params.

    Returns:
        CriticResult with parsed data on success, error explanation on failure.
    """
    async def _once() -> tuple[str, int]:
        result = await runner.run(
            prompt,
            cwd=cwd,
            model=cli_config.get("model", ""),
            max_turns=max_turns,
            idle_timeout=idle_timeout,
            api_key=cli_config.get("anthropic_api_key", ""),
            base_url=cli_config.get("anthropic_base_url", ""),
            phase="plan-critique",
            disable_thinking=cli_config.get("disable_thinking", False),
            disallowed_tools=CRITIC_DISALLOWED_TOOLS,
        )
        return result.text or "", getattr(result, "return_code", 0) or 0

    text, _rc = await _once()
    parsed = parse_critic_output(text)
    if parsed.ok:
        return CriticResult(ok=True, data=parsed.data, raw_text=text)

    logger.warning("[v126 T5] critic malformed (%s), retrying once", parsed.error)
    text2, _rc2 = await _once()
    parsed2 = parse_critic_output(text2)
    if parsed2.ok:
        return CriticResult(ok=True, data=parsed2.data, raw_text=text2)

    return CriticResult(
        ok=False,
        raw_text=(text2 or text),
        error=f"malformed_after_retry: {parsed2.error}",
    )
```

- [ ] **Step 5.4: Run test to verify pass**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v126_critic_runner_test.py -v 2>&1 | tail -15
```

Expected: `6 passed`

- [ ] **Step 5.5: Commit**

```bash
cd /Users/prayer/yiju/backend
git add orchestration/_plan_critique.py tests/v126_critic_runner_test.py
git commit -m "feat(v126-T5): critic ClaudeRunner invocation with readonly tools"
```

---

## Task 6: Revision Loop Controller + Root Cause Reporter

**根因覆盖:** spec §4.6 迭代示例; §5.5 root_cause JSON on force_pass; §6.2 planner malformed → force_pass。

**Files:**
- Modify: `/Users/prayer/yiju/backend/orchestration/_plan_critique.py` (extend with `run_adversarial_loop` + `build_root_cause`)
- Test: `/Users/prayer/yiju/backend/tests/v126_adversarial_loop_test.py`

- [ ] **Step 6.1: 写 failing test (loop scenarios)**

Create `/Users/prayer/yiju/backend/tests/v126_adversarial_loop_test.py`:

```python
"""v126 T6: adversarial revision loop scenarios."""
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from orchestration._plan_critique import (
    run_adversarial_loop,
    AdversarialResult,
    build_root_cause,
)


def _planner_text(ce_count_addressed=0, break_risk=5):
    """Synthesize valid planner JSON (LLM output)."""
    mitigations = {f"req-{i}": "use wrapper" for i in range(ce_count_addressed)}
    import json
    body = {
        "brainstorm": "...",
        "spec": "...",
        "plan": [{"file": "x.js", "action": "edit"}],
        "mitigations": mitigations,
        "self_score": {
            "completeness": 8,
            "break_risk": break_risk,
            "complexity": 5,
            "test_coverage": 6,
        },
    }
    return f"```json\n{json.dumps(body)}\n```"


def _critic_text(ce_count=0, break_risk_score=2):
    import json
    ces = [
        {"target_req": f"req-{i}",
         "attack_dim": "break_risk",
         "evidence": f"file.js:{10 + i} uses symbol X which plan removes",
         "severity": "high"}
        for i in range(ce_count)
    ]
    body = {
        "counterexamples": ces,
        "critic_score": {
            "completeness": 7,
            "break_risk": break_risk_score,
            "complexity": 5,
            "test_coverage": 5,
        },
        "verdict": "clean" if ce_count == 0 else f"breaks {ce_count}",
    }
    return f"```json\n{json.dumps(body)}\n```"


@pytest.mark.asyncio
async def test_loop_passes_on_iter1_when_critic_clean():
    fake_planner_call = AsyncMock(return_value=_planner_text())
    fake_runner = MagicMock()
    rc_mock = MagicMock(); rc_mock.text = _critic_text(ce_count=0); rc_mock.return_code = 0
    fake_runner.run = AsyncMock(return_value=rc_mock)

    result = await run_adversarial_loop(
        planner_invoker=fake_planner_call,
        critic_runner=fake_runner,
        cwd="/workspace/backend",
        subtask_description="task x",
        passed_reqs_snapshot=[{"req_id": "req-1", "score": 1.0, "passed": True,
                               "reason": "", "hints": {}}],
        regression_playbook=[],
        cli_config={},
        cap=5,
    )
    assert result.verdict == "pass"
    assert result.iterations == 1
    assert result.root_cause is None


@pytest.mark.asyncio
async def test_loop_iterates_until_clean():
    """Planner + 2 CEs → planner addresses them → critic clean → pass."""
    planner_texts = [
        _planner_text(ce_count_addressed=0),   # iter 1
        _planner_text(ce_count_addressed=2),   # iter 2 with mitigations
    ]
    critic_texts = [
        _critic_text(ce_count=2),              # iter 1: 2 CEs
        _critic_text(ce_count=0),              # iter 2: clean
    ]

    call_idx = {"p": 0, "c": 0}
    async def fake_planner(prompt):
        t = planner_texts[call_idx["p"]]
        call_idx["p"] += 1
        return t

    fake_runner = MagicMock()
    async def fake_run(*args, **kwargs):
        r = MagicMock()
        r.text = critic_texts[call_idx["c"]]
        call_idx["c"] += 1
        r.return_code = 0
        return r
    fake_runner.run = fake_run

    result = await run_adversarial_loop(
        planner_invoker=fake_planner,
        critic_runner=fake_runner,
        cwd="/workspace/backend",
        subtask_description="task y",
        passed_reqs_snapshot=[],
        regression_playbook=[],
        cli_config={},
        cap=5,
    )
    assert result.verdict == "pass"
    assert result.iterations == 2


@pytest.mark.asyncio
async def test_loop_force_pass_on_cap_exhaust_produces_root_cause():
    """5 iterations, critic always attacks → force_pass + root_cause."""
    async def fake_planner(prompt):
        return _planner_text()

    fake_runner = MagicMock()
    async def fake_run(*args, **kwargs):
        r = MagicMock()
        r.text = _critic_text(ce_count=2, break_risk_score=9)
        r.return_code = 0
        return r
    fake_runner.run = fake_run

    result = await run_adversarial_loop(
        planner_invoker=fake_planner,
        critic_runner=fake_runner,
        cwd="/workspace/backend",
        subtask_description="task z",
        passed_reqs_snapshot=[],
        regression_playbook=[],
        cli_config={},
        cap=5,
    )
    assert result.verdict == "force_pass"
    assert result.iterations == 5
    assert result.root_cause is not None
    assert "unresolved_counterexamples" in result.root_cause
    assert len(result.root_cause["unresolved_counterexamples"]) >= 1


@pytest.mark.asyncio
async def test_loop_force_pass_on_planner_malformed_after_retry():
    async def fake_planner(prompt):
        return "not json at all"

    fake_runner = MagicMock()
    fake_runner.run = AsyncMock()  # should not be called

    result = await run_adversarial_loop(
        planner_invoker=fake_planner,
        critic_runner=fake_runner,
        cwd="/workspace/backend",
        subtask_description="task w",
        passed_reqs_snapshot=[],
        regression_playbook=[],
        cli_config={},
        cap=5,
    )
    assert result.verdict == "force_pass"
    assert "planner_malformed" in result.root_cause.get("failure_mode", "")
    # Critic never invoked because planner never produced parseable output
    assert fake_runner.run.call_count == 0


def test_build_root_cause_structure():
    """Root cause shape snapshot."""
    planner_last = {
        "plan": [{"file": "x.js"}],
        "mitigations": {"req-A": "wrapper"},
        "self_score": {"completeness": 8, "break_risk": 2, "complexity": 5, "test_coverage": 6},
    }
    critic_last = {
        "counterexamples": [
            {"target_req": "req-A", "evidence": "wrapper doesn't cover resize",
             "severity": "high"}
        ],
        "critic_score": {"completeness": 6, "break_risk": 8, "complexity": 5, "test_coverage": 4},
        "verdict": "breaks 1",
    }
    rc = build_root_cause(
        planner_last=planner_last,
        critic_last=critic_last,
        iterations=5,
        failure_mode="cap_exhausted",
    )
    assert rc["failure_mode"] == "cap_exhausted"
    assert rc["iterations"] == 5
    assert len(rc["unresolved_counterexamples"]) == 1
    assert "final_diff" in rc
    assert rc["final_diff"]["break_risk"] == 6
```

- [ ] **Step 6.2: Run test to confirm failure**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v126_adversarial_loop_test.py -v 2>&1 | tail -12
```

Expected: `ImportError: cannot import name 'run_adversarial_loop' from 'orchestration._plan_critique'`

- [ ] **Step 6.3: Extend `_plan_critique.py` with loop + root cause**

Append to `/Users/prayer/yiju/backend/orchestration/_plan_critique.py`:

```python

from orchestration._plan_arbiter import ArbiterDecision, arbitrate, score_diff


@dataclass
class AdversarialResult:
    verdict: str                       # "pass" | "force_pass"
    iterations: int                    # how many planner↔critic rounds ran
    final_plan: dict                   # last planner output
    final_critic: dict | None          # last critic output (None on planner fail)
    decision_log: list[ArbiterDecision] = field(default_factory=list)
    root_cause: dict | None = None     # populated on force_pass


def build_root_cause(
    planner_last: dict,
    critic_last: dict | None,
    iterations: int,
    failure_mode: str,
) -> dict:
    """Assemble root_cause JSON for force_pass archival.

    Args:
        planner_last: Planner's final valid output (may be empty if failure_mode
            is planner_malformed).
        critic_last: Critic's final output (may be None if critic never ran).
        iterations: Total iterations attempted.
        failure_mode: One of cap_exhausted, planner_malformed, critic_failed,
            planner_hang.
    """
    planner_score = (planner_last or {}).get("self_score", {})
    critic_score = (critic_last or {}).get("critic_score", {})
    return {
        "failure_mode": failure_mode,
        "iterations": iterations,
        "final_diff": score_diff(planner_score, critic_score),
        "unresolved_counterexamples": list(
            (critic_last or {}).get("counterexamples", [])
        ),
        "planner_final_plan": planner_last,
        "critic_final_verdict": (critic_last or {}).get("verdict", "n/a"),
    }


async def _invoke_planner_with_retry(
    planner_invoker,
    prompt: str,
) -> ParseResult:
    """Call planner; retry once on malformed."""
    raw = await planner_invoker(prompt)
    r = parse_planner_output(raw or "")
    if r.ok:
        return r
    logger.warning("[v126 T6] planner malformed (%s), retrying once", r.error)
    raw2 = await planner_invoker(prompt)
    r2 = parse_planner_output(raw2 or "")
    return r2


def _planner_prompt(
    subtask_description: str,
    passed_reqs_snapshot: list[dict],
    prior_counterexamples: list[dict],
) -> str:
    """Build planner prompt including CEs to address from prior iteration."""
    snap_lines = "\n".join(
        f"- {e['req_id']}: {e.get('reason', '')[:80]}"
        for e in passed_reqs_snapshot
    ) or "(none)"
    prior_block = ""
    if prior_counterexamples:
        import json as _json
        ce_json = _json.dumps(prior_counterexamples, ensure_ascii=False, indent=2)
        prior_block = (
            "\n\n## 上一轮 critic 攻击点 (你必须在 mitigations 里逐条消解)\n\n"
            f"```json\n{ce_json}\n```\n"
        )
    return f"""\
[PLAN_CRITIQUE_REQUIRED]

当前 subtask:
{subtask_description}

已通过的 requirements (攻击目标, 你不能破坏这些):
{snap_lines}
{prior_block}
按 CLAUDE.md `## 修复轮计划对抗` 段描述的 JSON 格式输出你的 plan。
只输出一个 JSON 块,不要 edit/write/bash。
"""


async def run_adversarial_loop(
    planner_invoker,                  # async callable(prompt_str) -> raw_llm_text
    critic_runner,                    # ClaudeRunner instance
    cwd: str,
    subtask_description: str,
    passed_reqs_snapshot: list[dict],
    regression_playbook: list[str],
    cli_config: dict,
    cap: int = 5,
) -> AdversarialResult:
    """Run planner↔critic↔arbiter loop until pass / force_pass.

    Returns AdversarialResult. Caller is responsible for persistence +
    Redis event emission (see T8). This function is pure orchestration.
    """
    planner_last: dict = {}
    critic_last: dict | None = None
    prior_ces: list[dict] = []
    decision_log: list[ArbiterDecision] = []

    for iter_idx in range(1, cap + 1):
        # 1. Planner
        planner_prompt = _planner_prompt(
            subtask_description, passed_reqs_snapshot, prior_ces,
        )
        planner_parsed = await _invoke_planner_with_retry(
            planner_invoker, planner_prompt,
        )
        if not planner_parsed.ok:
            # Planner malformed after retry → force_pass
            rc = build_root_cause(
                planner_last=planner_last,
                critic_last=critic_last,
                iterations=iter_idx,
                failure_mode="planner_malformed",
            )
            return AdversarialResult(
                verdict="force_pass",
                iterations=iter_idx,
                final_plan=planner_last,
                final_critic=critic_last,
                decision_log=decision_log,
                root_cause=rc,
            )
        planner_last = planner_parsed.data

        # 2. Critic
        critic_prompt = build_critic_prompt(
            subtask_description=subtask_description,
            planner_output=planner_last,
            passed_reqs_snapshot=passed_reqs_snapshot,
            regression_playbook=regression_playbook,
            prior_counterexamples=prior_ces,
        )
        critic_result = await run_critic(
            runner=critic_runner,
            cwd=cwd,
            prompt=critic_prompt,
            cli_config=cli_config,
        )
        if not critic_result.ok:
            # Treat critic failure as "empty CEs" so arbiter uses score signal
            logger.warning(
                "[v126 T6] critic failed at iter %d (%s); treating as no CE",
                iter_idx, critic_result.error,
            )
            critic_last = {
                "counterexamples": [],
                "critic_score": planner_last.get("self_score", {}),
                "verdict": "critic_failed",
            }
        else:
            critic_last = critic_result.data

        # 3. Arbiter
        decision = arbitrate(
            iter_idx=iter_idx,
            planner_score=planner_last.get("self_score", {}),
            critic_score=critic_last.get("critic_score", {}),
            counterexamples=critic_last.get("counterexamples", []),
            cap=cap,
        )
        decision_log.append(decision)

        if decision.verdict == "pass":
            return AdversarialResult(
                verdict="pass",
                iterations=iter_idx,
                final_plan=planner_last,
                final_critic=critic_last,
                decision_log=decision_log,
            )
        if decision.verdict == "force_pass":
            rc = build_root_cause(
                planner_last=planner_last,
                critic_last=critic_last,
                iterations=iter_idx,
                failure_mode="cap_exhausted",
            )
            return AdversarialResult(
                verdict="force_pass",
                iterations=iter_idx,
                final_plan=planner_last,
                final_critic=critic_last,
                decision_log=decision_log,
                root_cause=rc,
            )

        # 4. Loop: pass CEs to next iteration for planner to address
        prior_ces = critic_last.get("counterexamples", [])

    # Unreachable (arbiter always returns decision at iter==cap)
    rc = build_root_cause(
        planner_last=planner_last,
        critic_last=critic_last,
        iterations=cap,
        failure_mode="cap_exhausted",
    )
    return AdversarialResult(
        verdict="force_pass",
        iterations=cap,
        final_plan=planner_last,
        final_critic=critic_last,
        decision_log=decision_log,
        root_cause=rc,
    )
```

- [ ] **Step 6.4: Run test to verify pass**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v126_adversarial_loop_test.py -v 2>&1 | tail -15
```

Expected: `5 passed`

- [ ] **Step 6.5: Commit**

```bash
cd /Users/prayer/yiju/backend
git add orchestration/_plan_critique.py tests/v126_adversarial_loop_test.py
git commit -m "feat(v126-T6): adversarial revision loop + root_cause reporter"
```

---

## Task 7: Orchestrator Integration (Trigger + Planner Invocation)

**根因覆盖:** spec §3 architecture 触发; §5.1 前置 context 组装; 只在 `_incremental_round=True` 触发。

**Files:**
- Modify: `/Users/prayer/yiju/backend/orchestration/container_orchestrator.py` (around line 8431-8470, inject critique before task dispatch)
- Test: `/Users/prayer/yiju/backend/tests/v126_orchestrator_integration_test.py`

- [ ] **Step 7.1: Inspect existing task dispatch loop**

Run:
```bash
sed -n '8420,8475p' /Users/prayer/yiju/backend/orchestration/container_orchestrator.py
```

Expected to find the loop around 8432 that iterates `work_nodes` and builds `task_dict` inside `agent_tasks_map`. This is where v126 injects plan-critique before each task is dispatched.

- [ ] **Step 7.2: 写 failing integration test**

Create `/Users/prayer/yiju/backend/tests/v126_orchestrator_integration_test.py`:

```python
"""v126 T7: orchestrator wires plan-critique into subtask dispatch (R2+ only)."""
import pytest
from unittest.mock import AsyncMock, MagicMock, patch


@pytest.mark.asyncio
async def test_r1_skips_plan_critique():
    """_incremental_round=False → subtask dispatch does NOT call run_adversarial_loop."""
    from orchestration import container_orchestrator
    # We only care about the flag gate; patch run_adversarial_loop to detect call
    with patch.object(
        container_orchestrator, "_run_plan_critique_for_subtask",
        new=AsyncMock(return_value=None),
    ) as mock_loop:
        config = {"_incremental_round": False}
        from orchestration.container_orchestrator import (
            _should_run_plan_critique,
        )
        assert _should_run_plan_critique(config, subtask={"task_id": "x"}) is False
    # Mock was never called because flag is False
    assert mock_loop.await_count == 0


def test_r2_plus_triggers_plan_critique():
    from orchestration.container_orchestrator import _should_run_plan_critique
    assert _should_run_plan_critique(
        {"_incremental_round": True},
        subtask={"task_id": "task-1"},
    ) is True


def test_task_description_tagged_with_plan_critique_marker_on_r2():
    """After plan-critique pass, task description gets prefixed with [PLAN_CRITIQUE_PASSED]."""
    from orchestration.container_orchestrator import _inject_plan_critique_result
    original = "原 subtask 描述"
    adversarial_result = MagicMock()
    adversarial_result.verdict = "pass"
    adversarial_result.iterations = 2
    adversarial_result.final_plan = {
        "plan": [{"file": "x.js"}],
        "mitigations": {"req-A": "wrapper"},
    }
    tagged = _inject_plan_critique_result(original, adversarial_result)
    assert "[PLAN_CRITIQUE_PASSED]" in tagged
    assert "原 subtask 描述" in tagged
    assert "wrapper" in tagged  # mitigations surfaced to agent for adherence


def test_force_pass_annotates_task_description():
    from orchestration.container_orchestrator import _inject_plan_critique_result
    original = "x"
    ar = MagicMock()
    ar.verdict = "force_pass"
    ar.iterations = 5
    ar.final_plan = {"plan": [], "mitigations": {}}
    ar.root_cause = {"failure_mode": "cap_exhausted",
                     "unresolved_counterexamples": [
                         {"target_req": "r1", "evidence": "..."}
                     ]}
    tagged = _inject_plan_critique_result(original, ar)
    assert "[PLAN_CRITIQUE_FORCE_PASS]" in tagged
    assert "r1" in tagged  # unresolved CEs surfaced as warning
```

- [ ] **Step 7.3: Run test to verify failure**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v126_orchestrator_integration_test.py -v 2>&1 | tail -12
```

Expected: `ImportError: cannot import name '_should_run_plan_critique' from 'orchestration.container_orchestrator'`

- [ ] **Step 7.4: Add helpers to `container_orchestrator.py`**

Insert near the top-level helper section of `/Users/prayer/yiju/backend/orchestration/container_orchestrator.py` (after the existing module-level helpers, before the first `class`). Use this marker to find an insertion spot:

```bash
grep -n "^def _append_rules_recap" /Users/prayer/yiju/backend/orchestration/container_orchestrator.py | head -1
```

Insert the following block **immediately after** `_append_rules_recap`'s definition (it will be before class definitions).

```python

# ── v126 T7: plan-critique integration helpers ──────────────────────

def _should_run_plan_critique(config: dict, subtask: dict) -> bool:
    """Trigger plan-critique only on fix rounds (R2+) with explicit opt-in.

    Opt-out: task metadata.skip_plan_critique = "true" disables for
    specific subtasks (used by verify-deliver synthetic task).
    """
    if not config.get("_incremental_round", False):
        return False
    meta = subtask.get("metadata") or {}
    if str(meta.get("skip_plan_critique", "")).lower() == "true":
        return False
    return True


def _inject_plan_critique_result(original_description: str, adversarial_result) -> str:
    """Prepend plan-critique outcome to subtask description for the agent.

    For pass: tag [PLAN_CRITIQUE_PASSED] + include mitigations the agent
    must follow during edit.

    For force_pass: tag [PLAN_CRITIQUE_FORCE_PASS] + include unresolved
    counterexamples as a strong warning (agent should still try to avoid
    them even though loop exhausted).
    """
    plan = adversarial_result.final_plan or {}
    mitigations = plan.get("mitigations") or {}
    mitig_lines = "\n".join(f"- {rid}: {txt}" for rid, txt in mitigations.items())

    if adversarial_result.verdict == "force_pass":
        rc = adversarial_result.root_cause or {}
        ces = rc.get("unresolved_counterexamples", [])
        ce_lines = "\n".join(
            f"- [{c.get('target_req', '?')}] {c.get('evidence', '?')}"
            for c in ces[:10]
        )
        banner = (
            f"[PLAN_CRITIQUE_FORCE_PASS] (iter={adversarial_result.iterations})\n"
            f"以下是 critic 未消解的攻击点 — 尽量避免触发,但 orchestrator 已放行:\n"
            f"{ce_lines or '(none)'}\n\n"
            f"你之前声明的 mitigations:\n{mitig_lines or '(none)'}\n\n"
            "---\n"
        )
    else:
        banner = (
            f"[PLAN_CRITIQUE_PASSED] (iter={adversarial_result.iterations})\n"
            f"critic 已审查通过。请严格按以下 mitigations 执行 edit:\n"
            f"{mitig_lines or '(none)'}\n\n"
            "---\n"
        )
    return banner + original_description


async def _run_plan_critique_for_subtask(
    orchestrator_self,
    agent_id: str,
    subtask: dict,
    passed_reqs_snapshot: list[dict],
    regression_playbook: list[str],
    agent_repo_path: str,
):
    """Wrapper: invoke run_adversarial_loop with orchestrator's resources.

    Returns AdversarialResult or None on setup failure (treat as skip).
    """
    from orchestration._plan_critique import run_adversarial_loop
    try:
        from claude_runner import ClaudeRunner  # sidecar-style import
    except ImportError:
        # Import path differs in backend deployment; fall back
        return None

    cli_config = orchestrator_self.config.get("cli_config", {}) or {}
    sse = getattr(orchestrator_self, "sse", None)
    critic_runner = ClaudeRunner(sse=sse)

    async def planner_invoker(prompt: str) -> str:
        """Call planner agent via existing A2A push_tasks_to_agent + wait.

        v126 MVP: reuse push_tasks_to_agent with a synthetic task whose
        description is the planner_prompt. Response text returned via
        task completion callback. If A2A call fails, return empty.
        """
        return await orchestrator_self._invoke_agent_for_plan(
            agent_id=agent_id,
            planner_prompt=prompt,
        )

    try:
        return await run_adversarial_loop(
            planner_invoker=planner_invoker,
            critic_runner=critic_runner,
            cwd=agent_repo_path,
            subtask_description=subtask.get("description", ""),
            passed_reqs_snapshot=passed_reqs_snapshot,
            regression_playbook=regression_playbook,
            cli_config=cli_config,
            cap=5,
        )
    except Exception as exc:
        logger.error("[v126 T7] run_adversarial_loop failed for %s/%s: %s",
                     agent_id, subtask.get("task_id"), exc)
        return None
```

- [ ] **Step 7.5: Wire into existing task-build loop at line 8470**

Locate the loop that appends to `agent_tasks_map` (around line 8470). Modify the block to call plan-critique right before `agent_tasks_map.setdefault(agent_id, []).append(task_dict)`:

Replace:

```python
            agent_tasks_map.setdefault(agent_id, []).append(task_dict)
            # v115-2a: cache for redispatch on retry
            self._task_dispatch_cache[(agent_id, nid)] = task_dict
```

With:

```python
            # v126 T7: plan-critique adversarial gate (R2+ only)
            if _should_run_plan_critique(self.config, task_dict):
                passed_snap = self.config.get("_passed_reqs_snapshot", []) or []
                playbook = self.config.get("_regression_playbook", []) or []
                agent_repo = _agent_workspace_path(self, agent_id)
                adversarial = await _run_plan_critique_for_subtask(
                    orchestrator_self=self,
                    agent_id=agent_id,
                    subtask=task_dict,
                    passed_reqs_snapshot=passed_snap,
                    regression_playbook=playbook,
                    agent_repo_path=agent_repo,
                )
                if adversarial is not None:
                    task_dict["description"] = _inject_plan_critique_result(
                        task_dict["description"], adversarial,
                    )
                    # Annotate metadata for acceptance post-mortem
                    task_dict.setdefault("metadata", {})["plan_critique_verdict"] = \
                        adversarial.verdict
                    task_dict["metadata"]["plan_critique_iterations"] = \
                        str(adversarial.iterations)

            agent_tasks_map.setdefault(agent_id, []).append(task_dict)
            # v115-2a: cache for redispatch on retry
            self._task_dispatch_cache[(agent_id, nid)] = task_dict
```

Add helper `_agent_workspace_path(self, agent_id)` near the other module helpers:

```python

def _agent_workspace_path(orchestrator_self, agent_id: str) -> str:
    """Return the agent's workspace repo path.

    Falls back to /workspace when agent_id has no recorded repo — critic
    then reads the whole workspace which is still safer than crashing.
    """
    mapping = getattr(orchestrator_self, "_agent_repo_map", {}) or {}
    return mapping.get(agent_id) or "/workspace"
```

- [ ] **Step 7.6: Add `_invoke_agent_for_plan` method on orchestrator**

Inside the orchestrator class (anywhere after `push_tasks_to_agent`), add:

```python
    async def _invoke_agent_for_plan(
        self,
        agent_id: str,
        planner_prompt: str,
        timeout: float = 300.0,
    ) -> str:
        """v126 T7: request a plan JSON from an agent without real edit.

        Pushes a synthetic task tagged `plan-critique-plan-only` to the
        agent's taskboard. Agent is expected (per SECTION_PLAN_CRITIQUE)
        to return only a JSON block and not invoke edit/write/bash.

        Returns the agent's text response, or empty string on timeout /
        failure. Caller parses via parse_planner_output.
        """
        inst = self._agent_instances.get(agent_id)
        if not inst:
            return ""
        synthetic_task = {
            "task_id": f"plan-critique/{agent_id}/{int(time.monotonic()*1000)}",
            "description": planner_prompt,
            "status": "pending",
            "metadata": {
                "plan_critique_plan_only": "true",
                "skip_plan_critique": "true",  # don't recursively gate
            },
        }
        # Push + poll a dedicated "plan reply" channel; for MVP we reuse
        # the same push_tasks_to_agent and await the first text event on
        # the SSE stream tagged with this task_id.
        board = await self.executor.push_tasks_to_agent(
            inst.url, [synthetic_task],
        )
        if board is None:
            return ""
        # Wait up to `timeout` seconds for a reply event
        return await self._await_plan_reply(
            agent_id=agent_id,
            task_id=synthetic_task["task_id"],
            timeout=timeout,
        )
```

- [ ] **Step 7.7: Stub `_await_plan_reply` (MVP: reads task_board output)**

Add:

```python
    async def _await_plan_reply(
        self,
        agent_id: str,
        task_id: str,
        timeout: float = 300.0,
    ) -> str:
        """MVP: poll the agent's taskboard until the synthetic plan task
        transitions to success; return its `output` text.
        """
        import time as _time
        deadline = _time.monotonic() + timeout
        inst = self._agent_instances.get(agent_id)
        if not inst:
            return ""
        while _time.monotonic() < deadline:
            try:
                client = await self._get_http_client(inst.url)
                resp = await client.get(f"{inst.url}/taskboard/tasks/{task_id}")
                if resp.status_code == 200:
                    body = resp.json()
                    if body.get("status") in ("success", "completed"):
                        return body.get("output", "") or ""
                    if body.get("status") == "failed":
                        return ""
            except Exception:
                pass
            await asyncio.sleep(2.0)
        logger.warning("[v126 T7] plan reply timeout for %s/%s", agent_id, task_id)
        return ""
```

- [ ] **Step 7.8: Run test to verify pass**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v126_orchestrator_integration_test.py -v 2>&1 | tail -15
```

Expected: `4 passed`

- [ ] **Step 7.9: Commit**

```bash
cd /Users/prayer/yiju/backend
git add orchestration/container_orchestrator.py tests/v126_orchestrator_integration_test.py
git commit -m "feat(v126-T7): orchestrator integration — trigger adversarial loop on R2+ subtask dispatch"
```

---

## Task 8: Observability — Redis Events + OSS Persistence

**根因覆盖:** spec §5.6 observability; §5.2-5.5 per-iter JSON 落盘 + root_cause 归档。

**Files:**
- Modify: `/Users/prayer/yiju/backend/orchestration/_plan_critique.py` (append persistence helpers)
- Modify: `/Users/prayer/yiju/backend/orchestration/container_orchestrator.py` (wrap loop call with event emission + OSS upload)
- Test: `/Users/prayer/yiju/backend/tests/v126_observability_test.py`

- [ ] **Step 8.1: 写 failing test**

Create `/Users/prayer/yiju/backend/tests/v126_observability_test.py`:

```python
"""v126 T8: observability — Redis events + OSS paths."""
from unittest.mock import MagicMock

from orchestration._plan_critique import (
    build_iter_event,
    build_oss_key,
)


def test_build_iter_event_shape():
    ev = build_iter_event(
        round_id="abc-123",
        subtask_id="task-1",
        iter_idx=2,
        verdict="loop",
        ce_count=3,
    )
    assert ev["phase"] == "plan-critique"
    assert ev["round_id"] == "abc-123"
    assert ev["subtask_id"] == "task-1"
    assert ev["iter"] == 2
    assert ev["verdict"] == "loop"
    assert ev["ce_count"] == 3


def test_build_oss_key_for_planner_output():
    key = build_oss_key(
        tenant="t1",
        project="p1",
        round_id="r1",
        subtask_id="task-1",
        iter_idx=2,
        artifact="planner",
    )
    assert key == "deliveries/t1/p1/r1/plan-critique/task-1/r2_planner.json"


def test_build_oss_key_for_root_cause():
    key = build_oss_key(
        tenant="t1", project="p1", round_id="r1",
        subtask_id="task-1", iter_idx=5, artifact="root_cause",
    )
    assert key == "deliveries/t1/p1/r1/plan-critique/task-1/root_cause.json"
```

- [ ] **Step 8.2: Run test to confirm failure**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v126_observability_test.py -v 2>&1 | tail -10
```

Expected: `ImportError: cannot import name 'build_iter_event' from 'orchestration._plan_critique'`

- [ ] **Step 8.3: Add persistence helpers to `_plan_critique.py`**

Append to `/Users/prayer/yiju/backend/orchestration/_plan_critique.py`:

```python

# ── v126 T8: observability helpers ──────────────────────────────────

_OSS_ARTIFACT_SLUGS = {
    "planner": "r{iter}_planner.json",
    "critic": "r{iter}_critic.json",
    "arbiter": "arbiter.jsonl",
    "root_cause": "root_cause.json",
}


def build_iter_event(
    round_id: str,
    subtask_id: str,
    iter_idx: int,
    verdict: str,
    ce_count: int,
) -> dict:
    """Shape a Redis pub/sub event for plan-critique progress.

    Matches the envelope shape used by other orchestrator events
    (`phase`, `round_id`, plus phase-specific fields).
    """
    return {
        "phase": "plan-critique",
        "round_id": round_id,
        "subtask_id": subtask_id,
        "iter": iter_idx,
        "verdict": verdict,
        "ce_count": ce_count,
    }


def build_oss_key(
    tenant: str,
    project: str,
    round_id: str,
    subtask_id: str,
    iter_idx: int,
    artifact: str,
) -> str:
    """OSS object key for plan-critique artifacts.

    artifact ∈ {"planner", "critic", "arbiter", "root_cause"}.
    arbiter & root_cause keys are iteration-independent (one per subtask).
    """
    slug_tmpl = _OSS_ARTIFACT_SLUGS[artifact]
    slug = slug_tmpl.format(iter=iter_idx)
    return (
        f"deliveries/{tenant}/{project}/{round_id}"
        f"/plan-critique/{subtask_id}/{slug}"
    )
```

- [ ] **Step 8.4: Wire event emission into `run_adversarial_loop`**

Modify `/Users/prayer/yiju/backend/orchestration/_plan_critique.py`'s `run_adversarial_loop` signature and body to accept optional `event_sink` callable. Add as first code change inside function (after parameters):

Change signature from:

```python
async def run_adversarial_loop(
    planner_invoker,
    critic_runner,
    cwd: str,
    subtask_description: str,
    passed_reqs_snapshot: list[dict],
    regression_playbook: list[str],
    cli_config: dict,
    cap: int = 5,
) -> AdversarialResult:
```

to:

```python
async def run_adversarial_loop(
    planner_invoker,
    critic_runner,
    cwd: str,
    subtask_description: str,
    passed_reqs_snapshot: list[dict],
    regression_playbook: list[str],
    cli_config: dict,
    cap: int = 5,
    event_sink=None,       # async callable(event_dict) for Redis
    artifact_sink=None,    # async callable(artifact: str, iter_idx: int, data: dict)
    round_id: str = "",
    subtask_id: str = "",
) -> AdversarialResult:
```

Add emission calls inside the per-iteration loop. Replace the loop body's decision handling with:

At end of each iteration (after `decision = arbitrate(...)` and before the `if decision.verdict == "pass"` block), insert:

```python
        # T8: emit per-iter event + persist artifacts
        if event_sink is not None:
            try:
                await event_sink(build_iter_event(
                    round_id=round_id,
                    subtask_id=subtask_id,
                    iter_idx=iter_idx,
                    verdict=decision.verdict,
                    ce_count=decision.ce_count,
                ))
            except Exception as exc:
                logger.warning("[v126 T8] event_sink failed: %s", exc)
        if artifact_sink is not None:
            try:
                await artifact_sink("planner", iter_idx, planner_last)
                await artifact_sink("critic", iter_idx, critic_last or {})
            except Exception as exc:
                logger.warning("[v126 T8] artifact_sink failed: %s", exc)
```

Also emit root_cause artifact on force_pass paths (both `cap_exhausted` branch and `planner_malformed` early return):

Before each `return AdversarialResult(verdict="force_pass", ...)` that includes `root_cause=rc`, insert:

```python
        if artifact_sink is not None:
            try:
                await artifact_sink("root_cause", iter_idx, rc)
            except Exception as exc:
                logger.warning("[v126 T8] artifact_sink (root_cause) failed: %s", exc)
```

- [ ] **Step 8.5: Wire sinks in `_run_plan_critique_for_subtask`**

Modify `_run_plan_critique_for_subtask` in `container_orchestrator.py` (from T7) to build `event_sink` and `artifact_sink` from orchestrator resources.

Replace the `return await run_adversarial_loop(...)` call with:

```python
    # Build observability sinks
    round_id = orchestrator_self.config.get("execution_round_id", "")
    tenant = orchestrator_self.config.get("tenant_id", "default")
    project = orchestrator_self.config.get("project_id", "default")
    subtask_id = subtask.get("task_id", "unknown")
    redis_pub = getattr(orchestrator_self, "redis_publish", None)
    oss_upload = getattr(orchestrator_self, "oss_upload_bytes", None)

    async def event_sink(event):
        if redis_pub is None:
            return
        try:
            await redis_pub(f"execution:{round_id}", event)
        except Exception as exc:
            logger.warning("[v126 T8] redis publish failed: %s", exc)

    async def artifact_sink(artifact, iter_idx, data):
        if oss_upload is None:
            return
        from orchestration._plan_critique import build_oss_key
        import json as _json
        key = build_oss_key(tenant, project, round_id, subtask_id,
                            iter_idx, artifact)
        payload = _json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        try:
            await oss_upload(key, payload, "application/json")
        except Exception as exc:
            logger.warning("[v126 T8] oss upload failed for %s: %s", key, exc)

    try:
        return await run_adversarial_loop(
            planner_invoker=planner_invoker,
            critic_runner=critic_runner,
            cwd=agent_repo_path,
            subtask_description=subtask.get("description", ""),
            passed_reqs_snapshot=passed_reqs_snapshot,
            regression_playbook=regression_playbook,
            cli_config=cli_config,
            cap=5,
            event_sink=event_sink,
            artifact_sink=artifact_sink,
            round_id=round_id,
            subtask_id=subtask_id,
        )
    except Exception as exc:
        logger.error("[v126 T7] run_adversarial_loop failed for %s/%s: %s",
                     agent_id, subtask.get("task_id"), exc)
        return None
```

Note: `redis_publish` and `oss_upload_bytes` are assumed to exist as optional orchestrator attributes. They may be None in unit tests; both sinks silently no-op in that case.

- [ ] **Step 8.6: Run test to verify pass**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v126_observability_test.py tests/v126_adversarial_loop_test.py -v 2>&1 | tail -12
```

Expected: `8 passed` (3 new observability + 5 pre-existing loop)

- [ ] **Step 8.7: Commit**

```bash
cd /Users/prayer/yiju/backend
git add orchestration/_plan_critique.py orchestration/container_orchestrator.py \
  tests/v126_observability_test.py
git commit -m "feat(v126-T8): Redis event + OSS artifact persistence for plan-critique"
```

---

## Task 9: Round-level Degradation (fail rate > 50%)

**根因覆盖:** spec §6.4 降级策略; 避免 v126 bug 导致整个 round 卡死。

**Files:**
- Modify: `/Users/prayer/yiju/backend/orchestration/container_orchestrator.py` (add degradation tracker state + check)
- Test: `/Users/prayer/yiju/backend/tests/v126_degradation_test.py`

- [ ] **Step 9.1: 写 failing test**

Create `/Users/prayer/yiju/backend/tests/v126_degradation_test.py`:

```python
"""v126 T9: degradation — per-round failure tracker."""
from orchestration.container_orchestrator import (
    _PlanCritiqueDegradationTracker,
)


def test_tracker_initial_state_not_degraded():
    t = _PlanCritiqueDegradationTracker(threshold=0.5)
    assert t.is_degraded() is False


def test_tracker_degrades_after_50pct_failures():
    t = _PlanCritiqueDegradationTracker(threshold=0.5, min_samples=4)
    t.record(success=False)  # 1/1 = 100%
    assert t.is_degraded() is False  # still under min_samples
    t.record(success=False)
    t.record(success=False)
    t.record(success=False)  # 4/4 = 100% failure → degraded
    assert t.is_degraded() is True


def test_tracker_stays_normal_under_threshold():
    t = _PlanCritiqueDegradationTracker(threshold=0.5, min_samples=4)
    t.record(success=True)
    t.record(success=False)
    t.record(success=True)
    t.record(success=True)
    # 1/4 = 25% fail → under 50%
    assert t.is_degraded() is False


def test_tracker_counts_only_hard_failures():
    """force_pass counts as success because plan was admitted; only setup
    failures (None returned from _run_plan_critique_for_subtask) count
    as hard failures."""
    t = _PlanCritiqueDegradationTracker(threshold=0.5, min_samples=2)
    t.record(success=True)   # pass
    t.record(success=True)   # force_pass admitted as ok
    assert t.is_degraded() is False
```

- [ ] **Step 9.2: Run test to verify failure**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v126_degradation_test.py -v 2>&1 | tail -10
```

Expected: `ImportError: cannot import name '_PlanCritiqueDegradationTracker' from 'orchestration.container_orchestrator'`

- [ ] **Step 9.3: Implement tracker**

Insert near the other v126 helpers in `container_orchestrator.py`:

```python

class _PlanCritiqueDegradationTracker:
    """Per-round counter; flips to degraded once fail rate > threshold.

    Rationale: if half the plan-critique invocations return None (setup
    failure, import error, missing ClaudeRunner, etc.) there is a
    systemic problem and the round should skip plan-critique entirely
    rather than block forever.

    Thread-safety: orchestrator is single-event-loop; no lock needed.
    """

    def __init__(self, threshold: float = 0.5, min_samples: int = 4):
        self.threshold = threshold
        self.min_samples = min_samples
        self._success = 0
        self._failure = 0

    def record(self, success: bool) -> None:
        if success:
            self._success += 1
        else:
            self._failure += 1

    def is_degraded(self) -> bool:
        total = self._success + self._failure
        if total < self.min_samples:
            return False
        return (self._failure / total) > self.threshold

    def stats(self) -> dict:
        return {"success": self._success, "failure": self._failure}
```

- [ ] **Step 9.4: Wire tracker into orchestrator task-build loop**

Find where the orchestrator initializes round state (around the consensus / fix-round prep — search `"_incremental_round"] = True` at line 6278). Immediately after setting this flag, instantiate:

```python
        self._plan_critique_tracker = _PlanCritiqueDegradationTracker()
```

Modify the T7 call site to consult + update the tracker. Replace the T7 block from T7.5:

```python
            # v126 T7: plan-critique adversarial gate (R2+ only)
            if _should_run_plan_critique(self.config, task_dict):
                passed_snap = self.config.get("_passed_reqs_snapshot", []) or []
                playbook = self.config.get("_regression_playbook", []) or []
                agent_repo = _agent_workspace_path(self, agent_id)
                adversarial = await _run_plan_critique_for_subtask(
                    orchestrator_self=self,
                    agent_id=agent_id,
                    subtask=task_dict,
                    passed_reqs_snapshot=passed_snap,
                    regression_playbook=playbook,
                    agent_repo_path=agent_repo,
                )
                if adversarial is not None:
                    task_dict["description"] = _inject_plan_critique_result(
                        task_dict["description"], adversarial,
                    )
                    task_dict.setdefault("metadata", {})["plan_critique_verdict"] = \
                        adversarial.verdict
                    task_dict["metadata"]["plan_critique_iterations"] = \
                        str(adversarial.iterations)
```

With:

```python
            # v126 T7+T9: plan-critique adversarial gate with degradation check
            tracker = getattr(self, "_plan_critique_tracker", None)
            should_attempt = (
                _should_run_plan_critique(self.config, task_dict)
                and (tracker is None or not tracker.is_degraded())
            )
            if should_attempt:
                passed_snap = self.config.get("_passed_reqs_snapshot", []) or []
                playbook = self.config.get("_regression_playbook", []) or []
                agent_repo = _agent_workspace_path(self, agent_id)
                adversarial = await _run_plan_critique_for_subtask(
                    orchestrator_self=self,
                    agent_id=agent_id,
                    subtask=task_dict,
                    passed_reqs_snapshot=passed_snap,
                    regression_playbook=playbook,
                    agent_repo_path=agent_repo,
                )
                if tracker is not None:
                    tracker.record(success=(adversarial is not None))
                    if tracker.is_degraded():
                        logger.warning(
                            "[v126 T9] plan-critique DEGRADED "
                            "(success=%d fail=%d); subsequent subtasks skip",
                            tracker.stats()["success"],
                            tracker.stats()["failure"],
                        )
                if adversarial is not None:
                    task_dict["description"] = _inject_plan_critique_result(
                        task_dict["description"], adversarial,
                    )
                    task_dict.setdefault("metadata", {})["plan_critique_verdict"] = \
                        adversarial.verdict
                    task_dict["metadata"]["plan_critique_iterations"] = \
                        str(adversarial.iterations)
            elif _should_run_plan_critique(self.config, task_dict):
                # Degraded: tag task so post-mortem can tell it's unreviewed
                task_dict.setdefault("metadata", {})["plan_critique_verdict"] = \
                    "degraded_skipped"
```

- [ ] **Step 9.5: Run tests**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v126_degradation_test.py -v 2>&1 | tail -10
```

Expected: `4 passed`

- [ ] **Step 9.6: Commit**

```bash
cd /Users/prayer/yiju/backend
git add orchestration/container_orchestrator.py tests/v126_degradation_test.py
git commit -m "feat(v126-T9): round-level degradation fuse for plan-critique"
```

---

## Task 10: Regression Playbook Bootstrap

**根因覆盖:** spec §4.4 regression playbook; 初始 pattern 从 postmortem 抽取,供 critic 作为历史经验。

**Files:**
- Create: `/Users/prayer/yiju/backend/orchestration/_regression_playbook.py`
- Modify: `/Users/prayer/yiju/backend/orchestration/container_orchestrator.py` (populate `config["_regression_playbook"]` on fix-round init)
- Test: `/Users/prayer/yiju/backend/tests/v126_regression_playbook_test.py`

- [ ] **Step 10.1: 写 failing test**

Create `/Users/prayer/yiju/backend/tests/v126_regression_playbook_test.py`:

```python
"""v126 T10: regression playbook bootstrap."""
from orchestration._regression_playbook import (
    DEFAULT_PLAYBOOK,
    load_playbook,
)


def test_default_playbook_has_known_patterns():
    # Hard-coded patterns from postmortem memory
    joined = "\n".join(DEFAULT_PLAYBOOK)
    assert "Gantt" in joined or "gantt" in joined.lower()
    assert "dnd-kit" in joined.lower() or "drag" in joined.lower()
    assert "TipTap" in joined or "tiptap" in joined.lower() or "editor" in joined.lower()


def test_playbook_entries_are_short_one_liners():
    for entry in DEFAULT_PLAYBOOK:
        assert len(entry) <= 300, f"entry too long: {entry!r}"
        assert "\n" not in entry, f"entry has newline: {entry!r}"


def test_playbook_has_at_least_5_and_at_most_10_entries():
    """Keep prompt size manageable."""
    assert 5 <= len(DEFAULT_PLAYBOOK) <= 10


def test_load_playbook_returns_default_when_no_file():
    """No override file → DEFAULT_PLAYBOOK used verbatim."""
    result = load_playbook(override_path="/nonexistent/path/playbook.txt")
    assert result == DEFAULT_PLAYBOOK


def test_load_playbook_reads_override_file(tmp_path):
    override = tmp_path / "pb.txt"
    override.write_text("custom-A\ncustom-B\ncustom-C\ncustom-D\ncustom-E\n",
                        encoding="utf-8")
    result = load_playbook(override_path=str(override))
    assert result == ["custom-A", "custom-B", "custom-C", "custom-D", "custom-E"]
```

- [ ] **Step 10.2: Run test to verify failure**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v126_regression_playbook_test.py -v 2>&1 | tail -10
```

Expected: `ModuleNotFoundError: No module named 'orchestration._regression_playbook'`

- [ ] **Step 10.3: Implement `_regression_playbook.py`**

Create `/Users/prayer/yiju/backend/orchestration/_regression_playbook.py`:

```python
# -*- coding: utf-8 -*-
"""v126 regression playbook — short list of historical break patterns.

Each entry: a one-line description of a change pattern that previously
broke already-passed requirements. Fed to critic's prompt so attack
generation has prior-art guidance.

Patterns extracted from:
    - v112/v114/v115/v116 round post-mortems
    - v125 project 478 R6-R7 regression observations
    - v125 project 335 R1-R4 execute observations

Keep short: 5-10 entries, each ≤300 chars, single-line. Prompt size
discipline.
"""
from __future__ import annotations

import os


DEFAULT_PLAYBOOK: list[str] = [
    "pattern-gantt-rewrite: replacing FullCalendar/Gantt drag handler with dnd-kit removes eventDrop callback — any passed req verifying 拖拽任务排期 with mouse will fail because the target selector no longer fires",
    "pattern-tiptap-strip: removing TipTap ProseMirror editor in favor of plain <textarea> breaks passed reqs relying on bold/italic/link formatting — the DOM structure under .editor-content disappears",
    "pattern-dnd-library-swap: swapping dnd-kit for react-beautiful-dnd (or reverse) preserves visual drag but changes onDragEnd payload shape — any passed req that depends on drop metadata (item id, source/target index) breaks silently",
    "pattern-framework-switch: switching backend framework (Fastify→Express→NestJS) mid-round rewrites request/response parsing, breaking any passed req whose acceptance curl expects specific header/body conventions",
    "pattern-port-reassignment: renaming MY_SERVICE_PORT or hardcoding a new port in restart script leaves earlier passed curl-based reqs pointing at dead port 3001/3000",
    "pattern-api-response-reshape: changing REST response from `{data: [...]}` to `[...]` (or reverse) passes type-check but breaks frontend fetch; any passed req whose selector depends on rendered list is at risk",
    "pattern-shared-contract-overwrite: non-owner agent rewriting shared/contracts/api_spec.json changes endpoint list; passed reqs whose consumer reads the old spec may fail to find expected paths",
    "pattern-startup-manifest-drift: editing startup_manifest.json `start` command (changing flags / cwd / node binary) breaks supervisor-started services even if code is correct — passed reqs verifying 健康检查 go red",
    "pattern-auth-middleware-reorder: inserting new auth middleware before existing routes causes 401 on previously public endpoints (health, static, status) — any passed req that hits those breaks",
    "pattern-database-schema-migration: dropping or renaming columns used by passed req queries; ORM silently returns nulls or 500s depending on driver",
]


def load_playbook(override_path: str | None = None) -> list[str]:
    """Load playbook from override file if present, else DEFAULT_PLAYBOOK.

    Override file format: one pattern per line, blank lines ignored,
    lines starting with # are comments.
    """
    if override_path and os.path.isfile(override_path):
        try:
            with open(override_path, encoding="utf-8") as f:
                lines = [
                    l.strip() for l in f
                    if l.strip() and not l.strip().startswith("#")
                ]
            if lines:
                return lines
        except Exception:
            pass
    return list(DEFAULT_PLAYBOOK)
```

- [ ] **Step 10.4: Populate `config["_regression_playbook"]` on fix-round init**

Find where `self.config["_incremental_round"] = True` is set in `container_orchestrator.py` (line 6278 per the pre-survey). Immediately after that line, add:

```python
        # v126 T10: load regression playbook for plan-critique
        from orchestration._regression_playbook import load_playbook
        override = self.config.get("regression_playbook_path")
        self.config["_regression_playbook"] = load_playbook(override)
```

Repeat the addition at the other `_incremental_round = True` sites (lines 6962, 6973 — skip already-handled sites by checking context around each).

- [ ] **Step 10.5: Run test to verify pass**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v126_regression_playbook_test.py -v 2>&1 | tail -10
```

Expected: `5 passed`

- [ ] **Step 10.6: Run full v126 test suite**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest tests/v126_*.py -v 2>&1 | tail -20
```

Expected: all v126 tests pass (should see `40 passed` approximately).

- [ ] **Step 10.7: Commit**

```bash
cd /Users/prayer/yiju/backend
git add orchestration/_regression_playbook.py \
  orchestration/container_orchestrator.py \
  tests/v126_regression_playbook_test.py
git commit -m "feat(v126-T10): regression playbook bootstrap with 10 postmortem-derived patterns"
```

---

## Post-Merge Smoke Checklist

After all 10 tasks merged, before shipping v126.0 bundle:

- [ ] Full test suite green:
  ```bash
  cd /Users/prayer/yiju/backend && pytest tests/v126_*.py -v
  ```

- [ ] Staging ECI smoke round: force `_incremental_round=True` on a 3-subtask fix round.
  - Expected OSS artifacts: `deliveries/*/plan-critique/{subtask_id}/r1_planner.json`, `r1_critic.json`, `arbiter.jsonl`
  - Expected Redis events: phase="plan-critique" visible in `execution:{round_id}` stream
  - Expected task_dict.description prefix: `[PLAN_CRITIQUE_PASSED]` or `[PLAN_CRITIQUE_FORCE_PASS]`

- [ ] Manual degradation trigger: set `cli_config` to fail `import claude_runner` 4+ times and verify subsequent subtasks see `metadata.plan_critique_verdict == "degraded_skipped"`

- [ ] R1 regression: force `_incremental_round=False` → verify `_should_run_plan_critique` returns False; no plan-critique OSS files appear; task_dict.description unchanged.

- [ ] 478 project replay: run the historical 478 fix rounds with v126 enabled. Acceptance `best` should not drop below R1 value (was 65→36 in v125; target: no drop).

- [ ] Observability dashboard: OSS `deliveries/<tenant>/<project>/<round>/plan-critique/` populated with at least 1 subtask's 4-file set (planner/critic/arbiter/root_cause-if-any).

---

## Rollback Plan

If v126 causes regressions in production:

1. **Soft disable (no redeploy):** Flip orchestrator config `disable_plan_critique=True` — `_should_run_plan_critique` respects this (add check if not already present).
2. **Hard rollback:** Revert the 10 commits `feat(v126-T*)`. The bundle immediately falls back to v125 behavior; no DB or OSS migration required.
3. **Partial rollback:** Revert only T7+T9 (orchestrator integration + degradation) to keep the pure-Python modules available but disconnected from the critical path.
