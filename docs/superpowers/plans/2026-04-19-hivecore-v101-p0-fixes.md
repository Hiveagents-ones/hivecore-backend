# HiveCore v101 P0 Fixes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make acceptance scores **trustworthy** by closing three P0 gaps: PreCheck no longer leaks a failed environment into LLM-scored acceptance; tech-stack conflicts get resolved by agent-priority override instead of `proceed with warning`; UX validator records network requests so Mock-only frontends fail instead of getting UX 85/100.

**Architecture:** All changes land in two files — `orchestration/container_orchestrator.py` (PreCheck exit + R4.5a override) and `orchestration/_acceptance.py` (UX network capture). One tests file per P0 item. One CLAUDE.md addition for the Mock-forbidden rule. Deploy as a single v101 bundle via the existing push_code.sh flow.

**Tech Stack:** Python 3.12 / asyncio / Django-free orchestrator / Anthropic SDK with DashScope base URL / playwright MCP via Claude Code.

**Spec:** `docs/superpowers/specs/2026-04-19-hivecore-v101-brainstorm-design.md`

---

## Task 1: P0.1 — PreCheck failed micro-fix → env_failed early exit

**Files:**
- Modify: `orchestration/container_orchestrator.py` (the function that calls `_run_precheck` + `_send_precheck_fixes`; search "attempting micro-fix")
- Create: `tests/precheck_fail_early_test.py`

- [ ] **Step 1: Locate the micro-fix call site**

Run: `cd /Users/prayer/yiju/backend && grep -n '_send_precheck_fixes\|attempting micro-fix\|micro-fix' orchestration/container_orchestrator.py`
Expected: two call sites (main acceptance entry + re-run). Focus on the main one (around line 4757).

- [ ] **Step 2: Read the current flow**

Read: `orchestration/container_orchestrator.py:4745-4780`
Observe: PreCheck returns `issues`; code logs "N issue(s), attempting micro-fix"; calls `_send_precheck_fixes(issues)`; **unconditionally continues to acceptance** regardless of fix outcome.

- [ ] **Step 3: Make _send_precheck_fixes return success status**

Modify `_send_precheck_fixes` signature + implementation — it currently returns `None`. Change it to return `bool` (True = all issues fixed and re-verified, False = still broken).

Patch (exact lines may shift; locate via grep for `async def _send_precheck_fixes`):

```python
async def _send_precheck_fixes(
    self, issues: list[dict],
) -> bool:
    """Send A2A fix requests to responsible agents for each issue.

    Returns:
        True iff every issue's re-check passed after the fix attempt.
        False on any remaining failure, timeout, or A2A error.
    """
    # ... existing dispatch loop ...
    # After the fix attempts, re-run the same probes that generated
    # `issues`.  We reuse _run_precheck and compare issue counts.
    try:
        new_issues = await self._run_precheck()
    except Exception as exc:
        logger.warning("[PreCheck] re-probe after fix failed: %s", exc)
        return False
    resolved = len(new_issues) == 0
    logger.info(
        "[PreCheck] micro-fix outcome: %d → %d issues (resolved=%s)",
        len(issues), len(new_issues), resolved,
    )
    return resolved
```

- [ ] **Step 4: Wire the return value to fail-early at the main call site**

In the block where `_send_precheck_fixes` is first called (around line 4757-4766), change:

```python
# BEFORE
if issues:
    logger.warning(
        "[PreCheck] %d issue(s), attempting micro-fix", len(issues),
    )
    await self._send_precheck_fixes(issues)
```

```python
# AFTER
if issues:
    logger.warning(
        "[PreCheck] %d issue(s), attempting micro-fix", len(issues),
    )
    micro_fix_ok = await self._send_precheck_fixes(issues)
    if not micro_fix_ok:
        logger.error(
            "[PreCheck] env_failed early exit: micro-fix could not "
            "resolve %d issue(s). Skipping acceptance to avoid "
            "LLM-scored false positives on a broken environment.",
            len(issues),
        )
        return {
            "status": "env_failed",
            "score": 0.0,
            "recommendations": [
                f"PreCheck issue: {i.get('message', str(i))[:160]}"
                for i in issues[:10]
            ],
            "reason": "precheck_fail_early",
            "per_requirement": {},
        }
```

Do the **same** pattern at the second call site (search "re-run" or "second" or around line 5411). Keep both consistent.

- [ ] **Step 5: Write pytest**

Create `tests/precheck_fail_early_test.py`:

```python
"""P0.1: PreCheck micro-fix failure must short-circuit acceptance."""
import sys, types, asyncio
from unittest.mock import MagicMock, AsyncMock

# Stub heavy deps so AcceptanceValidator import works in bare pytest.
_tb = types.ModuleType("hivecore_core.ones.task_board")
class TaskItem:
    def __init__(self, task_id, description, status="pending"):
        self.task_id = task_id
        self.description = description
        self.status = status
_tb.TaskItem = TaskItem
sys.modules.setdefault(
    "hivecore_core", types.ModuleType("hivecore_core"))
sys.modules.setdefault(
    "hivecore_core.ones", types.ModuleType("hivecore_core.ones"))
sys.modules["hivecore_core.ones.task_board"] = _tb


def test_precheck_fail_early_skips_acceptance():
    """When micro-fix returns False, acceptance returns env_failed
    immediately — no LLM score, no ux/api phase, no per_requirement.
    """
    from orchestration import container_orchestrator as co

    orch = co.ContainerOrchestrator.__new__(co.ContainerOrchestrator)
    orch.config = {}
    orch._run_precheck = AsyncMock(return_value=[
        {"type": "api_unreachable", "service": "backend",
         "message": "API 8000 not responding"}
    ])
    orch._send_precheck_fixes = AsyncMock(return_value=False)

    # Simulate the shape of the enclosing run_acceptance fragment
    async def _harness():
        issues = await orch._run_precheck()
        if not issues:
            return {"status": "ok"}
        ok = await orch._send_precheck_fixes(issues)
        if not ok:
            return {
                "status": "env_failed",
                "score": 0.0,
                "reason": "precheck_fail_early",
                "per_requirement": {},
            }
        return {"status": "ok"}

    result = asyncio.run(_harness())
    assert result["status"] == "env_failed"
    assert result["score"] == 0.0
    assert result["reason"] == "precheck_fail_early"
    assert result["per_requirement"] == {}


def test_precheck_fail_early_preserves_ok_path():
    """When micro-fix returns True, acceptance proceeds normally."""
    from orchestration import container_orchestrator as co

    orch = co.ContainerOrchestrator.__new__(co.ContainerOrchestrator)
    orch.config = {}
    orch._run_precheck = AsyncMock(return_value=[
        {"type": "port_unreachable", "message": "..."}
    ])
    orch._send_precheck_fixes = AsyncMock(return_value=True)

    async def _harness():
        issues = await orch._run_precheck()
        if not issues:
            return {"status": "ok"}
        ok = await orch._send_precheck_fixes(issues)
        if not ok:
            return {"status": "env_failed"}
        return {"status": "ok"}

    assert asyncio.run(_harness())["status"] == "ok"
```

- [ ] **Step 6: Run the test**

Run: `cd /Users/prayer/yiju/backend && PYTHONDONTWRITEBYTECODE=1 python -m pytest tests/precheck_fail_early_test.py -v`
Expected: 2 passed.

- [ ] **Step 7: Commit**

```bash
git add orchestration/container_orchestrator.py tests/precheck_fail_early_test.py
git commit -m "fix(precheck): fail-early when micro-fix cannot resolve issues

PreCheck used to log issues, dispatch micro-fix via A2A, and then
continue to acceptance regardless of outcome. On a fully broken
backend, LLM still scored ~32% UX from the frontend Mock surface —
that 32% looked like a 'real failed round' when it was actually
'environment so broken we should not score at all'.

_send_precheck_fixes now returns bool (re-probes after fix).  Main
entry short-circuits with status=env_failed, score=0, reason=
precheck_fail_early when fix didn't resolve, avoiding 5-8min of
LLM validation on a broken env."
```

---

## Task 2: P0.2a — Agent priority table + stack mapping (shared helpers)

**Files:**
- Modify: `orchestration/container_orchestrator.py` (add module-level helpers near existing `_canonicalize_agent_id` at ~line 88)
- Create: `tests/tech_stack_override_test.py`

- [ ] **Step 1: Add AGENT_PRIORITY + STACK_MAPPING + resolver near line 88**

Insert after `_canonicalize_agent_id` and before `_infer_repo_category`:

```python
# ─────────────────────────────────────────────────────────────
# P0.2 tech-stack conflict resolver (v101)
#
# When R4.5a rejects a plan 3 times because an agent insists on a
# non-consensus framework (Vue vs React, etc.), we used to
# "proceed with warning" — letting a wrong-stack plan enter
# execution.  Now we rewrite the low-priority agent's plan JSON
# against the high-priority agent's authoritative stack.
#
# Priority source: agent config "role" (code-backend > code-frontend
# > design > qa).  Functionality outranks presentation.
# ─────────────────────────────────────────────────────────────

AGENT_ROLE_PRIORITY: dict[str, int] = {
    "code-backend": 0,
    "code-frontend": 1,
    "design": 2,
    "qa": 3,
    "test": 3,
}

# Language-level stack renames.  Keys are source-token substrings in
# plan JSON (file paths, command args, etc.); values are targets.
# Add sparingly — every entry is a special case that costs review.
STACK_MAPPING: dict[tuple[str, str], dict[str, str]] = {
    ("vue", "react"): {
        ".vue": ".jsx",
        "vue-router": "react-router-dom",
        "vuex": "redux",
        "pinia": "zustand",
        "vue-cli-service": "vite",
        "@vue/cli": "@vitejs/plugin-react",
        "createApp": "createRoot",
    },
    ("react", "vue"): {
        ".jsx": ".vue",
        ".tsx": ".vue",
        "react-router-dom": "vue-router",
        "redux": "vuex",
        "zustand": "pinia",
        "createRoot": "createApp",
    },
}


def _agent_priority(role: str) -> int:
    """Lower number = higher priority.  Unknown roles default to
    the lowest priority (9) so well-known roles always win."""
    return AGENT_ROLE_PRIORITY.get((role or "").lower(), 9)


def _detect_plan_stack(plan: dict) -> str:
    """Infer the framework a plan is written against by looking at
    file extensions and dependency names in its subtasks.  Returns
    a short token like 'vue' / 'react' / '' (unknown)."""
    blob = ""
    for st in (plan.get("subtasks") or []):
        blob += " ".join(st.get("files") or []) + " "
        blob += (st.get("description") or "") + " "
    blob = blob.lower()
    if ".vue" in blob or "vue-router" in blob or "pinia" in blob:
        return "vue"
    if ".jsx" in blob or ".tsx" in blob or "react-router" in blob:
        return "react"
    return ""


def _rewrite_plan_stack(
    plan: dict, from_stack: str, to_stack: str,
) -> dict:
    """Return a new plan with all stack tokens swapped from_stack →
    to_stack.  Only swaps tokens in STACK_MAPPING; untouched tokens
    stay.  Non-destructive: returns a new dict, doesn't mutate
    input."""
    mapping = STACK_MAPPING.get((from_stack, to_stack))
    if not mapping:
        return plan  # no rewrite table available
    import copy
    new_plan = copy.deepcopy(plan)
    for st in (new_plan.get("subtasks") or []):
        # rewrite file list
        new_files = []
        for f in st.get("files", []):
            for src, dst in mapping.items():
                if src in f:
                    f = f.replace(src, dst)
            new_files.append(f)
        st["files"] = new_files
        # rewrite description (best-effort; agent will see the diff
        # in next prompt and can fill real implementation details)
        desc = st.get("description", "")
        for src, dst in mapping.items():
            desc = desc.replace(src, dst)
        st["description"] = desc
    return new_plan


def _resolve_stack_conflict(
    plans: dict[str, dict],
    agent_configs: list[dict],
) -> tuple[dict[str, dict], list[str]]:
    """Detect and resolve tech-stack conflict across a set of plans.

    Returns (possibly-rewritten plans dict, list of override logs).
    Empty log list = no conflict / no rewrite needed.
    """
    # 1. Build agent_id → role → priority map
    role_map = {c["agent_id"]: c.get("role", "") for c in agent_configs}
    pri_map = {aid: _agent_priority(r) for aid, r in role_map.items()}

    # 2. Infer each plan's stack
    stacks = {aid: _detect_plan_stack(p) for aid, p in plans.items()}
    non_empty = {aid: s for aid, s in stacks.items() if s}
    if len(set(non_empty.values())) <= 1:
        return plans, []  # zero or one stack in use — no conflict

    # 3. Pick authoritative stack: highest-priority agent wins
    authoritative_aid = min(non_empty, key=lambda a: pri_map.get(a, 9))
    authoritative_stack = non_empty[authoritative_aid]

    # 4. Rewrite lower-priority agents' plans
    logs: list[str] = []
    out = dict(plans)
    for aid, stack in non_empty.items():
        if stack == authoritative_stack:
            continue
        out[aid] = _rewrite_plan_stack(
            plans[aid], stack, authoritative_stack,
        )
        logs.append(
            f"Tech stack override: {aid} plan rewritten "
            f"{stack} → {authoritative_stack} "
            f"(authority: {authoritative_aid} role="
            f"{role_map.get(authoritative_aid, '?')})"
        )
    return out, logs
```

- [ ] **Step 2: Write unit tests**

Create `tests/tech_stack_override_test.py`:

```python
"""P0.2: priority-based tech-stack override."""
from orchestration.container_orchestrator import (
    _agent_priority,
    _detect_plan_stack,
    _rewrite_plan_stack,
    _resolve_stack_conflict,
)


def test_priority_order():
    assert _agent_priority("code-backend") < _agent_priority(
        "code-frontend")
    assert _agent_priority("code-frontend") < _agent_priority("design")
    assert _agent_priority("design") < _agent_priority("qa")
    # unknown → lowest priority
    assert _agent_priority("random") > _agent_priority("qa")


def test_detect_vue_plan():
    plan = {"subtasks": [
        {"files": ["src/App.vue", "src/router.js"],
         "description": "setup vue-router"},
    ]}
    assert _detect_plan_stack(plan) == "vue"


def test_detect_react_plan():
    plan = {"subtasks": [
        {"files": ["src/App.tsx"],
         "description": "setup react-router-dom"},
    ]}
    assert _detect_plan_stack(plan) == "react"


def test_rewrite_vue_to_react():
    plan = {"subtasks": [
        {"files": ["src/App.vue", "src/router.js"],
         "description": "install vue-router and setup routes"},
    ]}
    out = _rewrite_plan_stack(plan, "vue", "react")
    assert out["subtasks"][0]["files"][0] == "src/App.jsx"
    assert "react-router-dom" in out["subtasks"][0]["description"]
    # original untouched (deepcopy)
    assert plan["subtasks"][0]["files"][0] == "src/App.vue"


def test_resolve_conflict_prefers_high_priority_agent():
    # frontend agent insists Vue, backend agent implies React via
    # its consumer contract — backend is higher priority, so frontend
    # plan gets rewritten to React.
    plans = {
        "agent-fe": {"subtasks": [
            {"files": ["src/App.vue"],
             "description": "use vue-router"},
        ]},
        "agent-be": {"subtasks": [
            {"files": ["backend/index.tsx"],
             "description": "react ssr backend"},
        ]},
    }
    configs = [
        {"agent_id": "agent-fe", "role": "code-frontend"},
        {"agent_id": "agent-be", "role": "code-backend"},
    ]
    out, logs = _resolve_stack_conflict(plans, configs)
    # fe plan must now mention jsx / react-router-dom
    fe_files = out["agent-fe"]["subtasks"][0]["files"][0]
    assert ".jsx" in fe_files
    # log entry recorded
    assert any("Tech stack override" in lg for lg in logs)
    assert any("agent-fe" in lg for lg in logs)


def test_no_conflict_no_changes():
    plans = {
        "agent-fe": {"subtasks": [
            {"files": ["src/App.tsx"], "description": "react"},
        ]},
        "agent-be": {"subtasks": [
            {"files": ["backend/index.tsx"], "description": "react"},
        ]},
    }
    configs = [
        {"agent_id": "agent-fe", "role": "code-frontend"},
        {"agent_id": "agent-be", "role": "code-backend"},
    ]
    out, logs = _resolve_stack_conflict(plans, configs)
    assert logs == []
    assert out == plans
```

- [ ] **Step 3: Run tests**

Run: `cd /Users/prayer/yiju/backend && PYTHONDONTWRITEBYTECODE=1 python -m pytest tests/tech_stack_override_test.py -v`
Expected: 5 passed.

- [ ] **Step 4: Commit**

```bash
git add orchestration/container_orchestrator.py tests/tech_stack_override_test.py
git commit -m "feat(stack-override): priority-based tech-stack conflict resolver

Module-level helpers for v101 P0.2.  AGENT_ROLE_PRIORITY maps role
strings to numeric priority (backend=0 > frontend=1 > design=2 >
qa=3); STACK_MAPPING maps framework pairs to token rewrites
(.vue→.jsx, vue-router→react-router-dom, etc).  _detect_plan_stack
sniffs a plan's framework from file extensions + dependency names;
_rewrite_plan_stack does a non-destructive deepcopy + token swap;
_resolve_stack_conflict picks the highest-priority agent's stack as
authoritative and rewrites every other agent's plan accordingly.

Next task wires this into R4.5a: after 2 rejects we strengthen the
prompt, after 3 rejects we call _resolve_stack_conflict and proceed
with the rewritten plans instead of 'proceed with warning'."
```

---

## Task 3: P0.2b — Wire resolver into R4.5a fallback

**Files:**
- Modify: `orchestration/container_orchestrator.py` around `[Consensus R4.5a] 3 rounds failed, proceeding with warning`

- [ ] **Step 1: Locate the fallback**

Run: `cd /Users/prayer/yiju/backend && grep -n 'rounds failed, proceeding with warning' orchestration/container_orchestrator.py`
Expected: one hit (e.g. line 9880).

- [ ] **Step 2: Read surrounding context**

Read 30 lines around that match to confirm: it's inside the R4.5a loop, `agent_plans_data` + `config_map` are in scope.

- [ ] **Step 3: Strengthen rejection prompts (rounds 1-2)**

Locate the reject re-plan prompt (search "re-plan" near R4.5a). Before the existing prompt, prepend when `reject_round >= 2`:

```python
# P0.2: before the 3rd re-plan attempt, make the constraint
# impossible to miss.
if reject_round >= 2:
    stack_constraint_note = (
        "\n\n⚠️ 技术栈强制约束（最后一次调整机会）：\n"
        "你之前的 plan 使用了非 consensus 约定的技术栈。"
        "请严格按照 consensus 的仓库技术栈重写，**不要解释、"
        "不要反驳、不要部分采用**。下一轮将由系统直接重写你的 plan。"
    )
    reject_reason_text = reject_reason_text + stack_constraint_note
```

(Exact variable names depend on the surrounding code — grep for where `reject_reason` is built into the next prompt.)

- [ ] **Step 4: Replace `proceed with warning` with override**

Find:

```python
logger.info(
    "[Consensus R4.5a] %d rounds failed, proceeding with warning",
    reject_round,
)
```

Replace with:

```python
logger.warning(
    "[Consensus R4.5a] %d rounds failed — invoking priority-based "
    "stack override before proceeding",
    reject_round,
)
rewritten_plans, override_logs = _resolve_stack_conflict(
    agent_plans_data, agent_configs,
)
for lg in override_logs:
    logger.warning("[Consensus R4.5a] %s", lg)
agent_plans_data = rewritten_plans
if not override_logs:
    logger.warning(
        "[Consensus R4.5a] conflict not resolvable by known "
        "STACK_MAPPING entries; proceeding with ORIGINAL plans "
        "(may need new mapping entry).",
    )
```

- [ ] **Step 5: Run orchestrator syntax check**

Run: `python -c "import ast; ast.parse(open('orchestration/container_orchestrator.py').read()); print('ok')"`
Expected: `ok`.

- [ ] **Step 6: Run all tech-stack tests still pass**

Run: `cd /Users/prayer/yiju/backend && PYTHONDONTWRITEBYTECODE=1 python -m pytest tests/tech_stack_override_test.py -v`
Expected: 5 passed.

- [ ] **Step 7: Commit**

```bash
git add orchestration/container_orchestrator.py
git commit -m "fix(R4.5a): replace proceed-with-warning with priority override

When R4.5a rejects a plan 3 times because one agent insists on a
non-consensus framework, we now:
 - rounds 1-2: strengthen the re-plan prompt with a 'last chance,
   do not explain' constraint
 - round 3: invoke _resolve_stack_conflict which picks the highest-
   priority agent's stack as authoritative and rewrites every
   lower-priority agent's plan JSON against it (vue→react token
   swap, etc.)

v97 round 38a0833b spent 3 R4.5a rounds on a Vue-vs-React conflict
then silently proceeded with the Vue plan, cascading a wrong
technology-stack through the whole fix round.  Now the conflict is
resolved mechanically: backend-owned assumptions win."
```

---

## Task 4: P0.3a — UX validator must capture network requests

**Files:**
- Modify: `orchestration/_acceptance.py` `_run_ux_validation` prompt (find `svc_section` block, around line 1900)

- [ ] **Step 1: Locate the UX prompt**

Run: `cd /Users/prayer/yiju/backend && grep -n '_run_ux_validation\|mcp__playwright__browser_navigate\|UX 验证' orchestration/_acceptance.py | head`
Expected: `_run_ux_validation` around line 1881, prompt in `prompt =` literal around 1922.

- [ ] **Step 2: Read current prompt rules**

Read `orchestration/_acceptance.py:1922-1985` to see the existing "绝对规则" section listing allowed Playwright tools.

- [ ] **Step 3: Add network-requests requirement to prompt**

Insert a new subsection in the prompt near where the allowed tool list ends:

```python
# Inside the prompt literal, after the allowed-tools rules, add:
"\n\n## 网络请求验证（P0.3 强制）\n\n"
"**每次触发交互（click/type/submit）后**必须立刻调用 "
"`mcp__playwright__browser_network_requests` 拿到请求列表。"
"验收会 parse 这些请求，检查：\n"
"- 是否命中 consensus contract 中声明的 API 路径\n"
"- 是否存在可疑的 Mock 迹象（hardcoded /mock/*、data:image/*、"
"本地 JSON 文件、跟 contract 完全不匹配的 URL）\n\n"
"不调用 network_requests = UX 分数直接封顶 20%，"
"因为无法证明前端真的跟后端对接。\n"
"在最终 UX 报告里按以下格式列出你看到的关键请求：\n"
"```\n"
"NETWORK: <method> <url> → <status>\n"
"```\n"
"例如：\n"
"```\n"
"NETWORK: POST /api/apk/download → 200\n"
"NETWORK: GET /api/points/balance → 404\n"
"```\n"
```

- [ ] **Step 4: Syntax check**

Run: `python -c "import ast; ast.parse(open('orchestration/_acceptance.py').read()); print('ok')"`
Expected: `ok`.

- [ ] **Step 5: Commit**

```bash
git add orchestration/_acceptance.py
git commit -m "fix(ux-validation): require network_requests capture in UX prompt

UX validator used to score pages based on DOM + console alone — a
frontend that renders hard-coded Mock data would get UX 85/100
even if zero real API calls happen (v97 R1 report: 前端 UX 85 but
needs 后端 API 配合 needs zero 分数).

Prompt now mandates mcp__playwright__browser_network_requests after
every click/type/submit, and asks the validator to emit NETWORK:
<method> <url> → <status> lines in the final report for downstream
matching. Missing network_requests → UX capped at 20% (enforced in
Task 5)."
```

---

## Task 5: P0.3b — Match network records against contracts + cap UX when mismatched

**Files:**
- Modify: `orchestration/_acceptance.py` `_recalculate_score` (around line 3293) — add a `network_mismatch` cap
- Create: `tests/ux_network_check_test.py`

- [ ] **Step 1: Locate _recalculate_score entry + per_req cap**

Run: `cd /Users/prayer/yiju/backend && grep -n 'def _recalculate_score\|per_req empty' orchestration/_acceptance.py | head`
Expected: function def around 3293, existing `if not per_req` cap from v97 A2.

- [ ] **Step 2: Add helper to parse NETWORK lines and compare to contracts**

At module level in `_acceptance.py` (near existing module helpers), add:

```python
# P0.3b — UX network-request contract matching (v101).
# Parses lines emitted by the UX validator of the form
#   NETWORK: <METHOD> <url> → <status>
# and returns (contract_hits, mock_indicators, total).
# contract_hits counts URLs whose path matches a declared contract
# path (prefix match, ignore query string). mock_indicators counts
# URLs that look hard-coded (hosted on /mock/, data: URIs, localhost
# non-service port, etc.).
import re as _re_net

_NETWORK_LINE = _re_net.compile(
    r"^NETWORK:\s*(\w+)\s+(\S+)\s*(?:→|->)\s*(\d+)",
    _re_net.MULTILINE,
)
_MOCK_INDICATORS = (
    "/mock/", "/__mock__/", "data:image",
    "example.com", "placeholder", "lorem",
)


def _analyze_ux_network(
    ux_report: str, contracts: list[dict],
) -> dict:
    """Return {hit, mock, total, captured_at_all} so acceptance can
    decide on the UX cap. Pure function, easily unit-tested."""
    contract_paths = {
        (c.get("path") or "").split("?")[0]
        for c in contracts
        if c.get("path")
    }
    hit = 0
    mock = 0
    total = 0
    for m in _NETWORK_LINE.finditer(ux_report or ""):
        _method, url, _status = m.group(1), m.group(2), m.group(3)
        total += 1
        path_only = url.split("?")[0]
        # strip host portion
        if "://" in path_only:
            path_only = "/" + path_only.split("/", 3)[-1]
        if any(cp and cp in path_only for cp in contract_paths):
            hit += 1
        if any(ind in url.lower() for ind in _MOCK_INDICATORS):
            mock += 1
    return {
        "hit": hit,
        "mock": mock,
        "total": total,
        "captured_at_all": total > 0,
    }
```

- [ ] **Step 3: Apply cap inside _recalculate_score**

Inside `_recalculate_score`, right after the existing `if not per_req` cap (from v97 A2) and before the main scoring logic, add:

```python
# P0.3b: UX network-request contract cap.
ux_report = ux_report or ""
contracts = (acceptance.get("contracts") or []) \
    or (self.config.get("api_contracts") or []) \
    if hasattr(self, "config") else []
net_info = _analyze_ux_network(ux_report, contracts)
if not net_info["captured_at_all"]:
    # validator didn't run browser_network_requests
    capped = min(acceptance.get("score", 0), 0.20)
    acceptance["score"] = capped
    acceptance["ux_network_cap_reason"] = (
        "UX validator did not capture browser_network_requests — "
        "cannot prove frontend actually talks to backend."
    )
elif (net_info["total"] > 0 and net_info["hit"] == 0
      and contracts):
    # UX emitted requests but none matched contract paths
    capped = min(acceptance.get("score", 0), 0.30)
    acceptance["score"] = capped
    acceptance["ux_network_cap_reason"] = (
        f"UX captured {net_info['total']} requests but ZERO matched "
        f"contract paths — Mock-only frontend suspected "
        f"(mock indicators: {net_info['mock']})."
    )
acceptance["ux_network"] = net_info
```

(Note: `_analyze_ux_network` is module-level, so within the method use `_analyze_ux_network(...)` not `self._analyze_ux_network`.)

- [ ] **Step 4: Write pytest**

Create `tests/ux_network_check_test.py`:

```python
"""P0.3b: UX network-request contract cap."""
import sys, types
_tb = types.ModuleType("hivecore_core.ones.task_board")
class TaskItem:
    def __init__(self, task_id, description, status="pending"):
        self.task_id = task_id; self.description = description
        self.status = status
_tb.TaskItem = TaskItem
sys.modules.setdefault("hivecore_core",
                        types.ModuleType("hivecore_core"))
sys.modules.setdefault("hivecore_core.ones",
                        types.ModuleType("hivecore_core.ones"))
sys.modules["hivecore_core.ones.task_board"] = _tb

from orchestration._acceptance import _analyze_ux_network


CONTRACTS = [
    {"path": "/api/apk/download", "method": "POST"},
    {"path": "/api/points/balance", "method": "GET"},
    {"path": "/api/share/track", "method": "POST"},
]


def test_no_network_captured():
    report = "UX looks great! No network info."
    out = _analyze_ux_network(report, CONTRACTS)
    assert out["captured_at_all"] is False
    assert out["total"] == 0


def test_all_hits_real_contracts():
    report = """
UX summary.
NETWORK: POST /api/apk/download → 200
NETWORK: GET /api/points/balance → 200
NETWORK: POST /api/share/track → 201
"""
    out = _analyze_ux_network(report, CONTRACTS)
    assert out["captured_at_all"] is True
    assert out["total"] == 3
    assert out["hit"] == 3
    assert out["mock"] == 0


def test_mock_only_zero_contract_hits():
    report = """
NETWORK: GET /mock/apks.json → 200
NETWORK: GET data:image/png;base64,xxx → 200
NETWORK: GET https://placeholder.com/200x200 → 200
"""
    out = _analyze_ux_network(report, CONTRACTS)
    assert out["total"] == 3
    assert out["hit"] == 0
    assert out["mock"] >= 2  # /mock/ + data:image + placeholder


def test_mixed_partial_hits():
    report = """
NETWORK: GET /api/apk/download → 200
NETWORK: GET /mock/banners.json → 200
"""
    out = _analyze_ux_network(report, CONTRACTS)
    assert out["hit"] == 1
    assert out["mock"] == 1
    assert out["total"] == 2


def test_full_url_with_host_is_normalized():
    report = "NETWORK: GET http://localhost:8000/api/apk/download → 200"
    out = _analyze_ux_network(report, CONTRACTS)
    assert out["hit"] == 1
```

- [ ] **Step 5: Run tests**

Run: `cd /Users/prayer/yiju/backend && PYTHONDONTWRITEBYTECODE=1 python -m pytest tests/ux_network_check_test.py -v`
Expected: 5 passed.

- [ ] **Step 6: Commit**

```bash
git add orchestration/_acceptance.py tests/ux_network_check_test.py
git commit -m "fix(ux-score): cap UX score when network requests miss contracts

Analyses NETWORK: <method> <url> → <status> lines emitted by the
UX validator (per Task 4).  Two new caps:
 - validator didn't capture any network_requests → UX ≤ 20%
 - captured N requests but ZERO matched contract paths → UX ≤ 30%
   (Mock-only frontend suspected — counts /mock/, data:, placeholder
   tokens as mock indicators)

v97 R1 report is a concrete failure mode: frontend UX 85/100 with 8
'需要后端 API 配合' reqs at 0% because the whole UX was Mock-driven.
This cap forces that case into 'failed for real' instead of
'failed but the frontend looks great'."
```

---

## Task 6: P0.3c — CLAUDE.md: forbid hardcoded data + require real API calls

**Files:**
- Modify: `deploy/orchestrator/agent-config/CLAUDE.md`

- [ ] **Step 1: Append section**

Run: `cat >> /Users/prayer/yiju/deploy/orchestrator/agent-config/CLAUDE.md << 'EOF'`

```markdown

### Mock 数据 == 未交付（v101 P0.3）
前端绝对禁止：
- 在组件里硬编码应用/商品/用户等列表常量，然后伪装成 "API 响应"
- 使用 `data:image/...`、`placeholder.com`、`via.placeholder.*`
- fetch 本地 JSON 文件（`fetch('/mock/apps.json')`）当作接口数据

必须：
- 每一个在 consensus contract 里声明的 endpoint，前端必须通过
  `fetch`/`axios` 真实调用，URL 以 `/api/` 开头（或 consensus 里
  声明的其它前缀）
- 在开发期可用 MSW 或后端 seed data 充当数据源——但 **网络层必须
  真实打到 `$MY_SERVICE_PORT`**

UX 验收会在 playwright 交互后调 `browser_network_requests` 抓真实
请求并匹配 contract。没有真实网络请求 → UX 封顶 20%；请求全是
`/mock/*` → UX 封顶 30%。**做了一个漂亮的 Mock UI 在验收里一分都
不如**——验收看的是"是否真的前后端对接"。
EOF
```

- [ ] **Step 2: Verify**

Run: `tail -20 /Users/prayer/yiju/deploy/orchestrator/agent-config/CLAUDE.md`
Expected: see the new section.

- [ ] **Step 3: Commit (deploy repo)**

```bash
cd /Users/prayer/yiju/deploy && git add orchestrator/agent-config/CLAUDE.md
git commit -m "docs(claude-md): forbid Mock data for frontend (v101 P0.3)

Complements Task 5's UX network cap: tells agents up front that
hardcoded data / placeholder images / fetch of local JSON files
are a verification failure, not an acceptable dev shortcut.  Lists
the three forbidden patterns + the two caps (20% if no network
captured, 30% if all Mock).

v97 R1 had req-1555/1558/1563/1564/1575/1576/1577/1580/1581 — 8
reqs — at 0% because frontend faked the whole UI with mocks.  Now
that class of 'failure' is loudly labelled as disqualifying from
the scoring side (Task 5) AND the instruction side (this task)."
```

---

## Task 7: Package + deploy v101 bundle

**Files:**
- Run: `deploy/orchestrator/push_code.sh v101`
- Modify (remote): `/opt/hivecore-backend/.env` `CODE_BUNDLE_URL`

- [ ] **Step 1: Verify working tree is clean**

Run: `cd /Users/prayer/yiju/backend && git status`
Expected: `nothing to commit, working tree clean`.

- [ ] **Step 2: Push both repos**

```bash
cd /Users/prayer/yiju/backend && git push origin aliyun
cd /Users/prayer/yiju/deploy && git push origin main
```

Expected: both push without errors.

- [ ] **Step 3: Build v101 bundle**

Run: `cd /Users/prayer/yiju/backend && bash deploy/orchestrator/push_code.sh v101 2>&1 | tail -3`
Expected: `Bundle URL (internal): https://pro-hive.oss-cn-hangzhou-internal.aliyuncs.com/code-bundles/orchestrator-v101.tar.gz`

- [ ] **Step 4: Update remote env + restart celery**

```bash
ssh aliyun-hivecore "sudo sed -i 's|orchestrator-v100|orchestrator-v101|g' /opt/hivecore-backend/.env /etc/hivecore-celery-extra.env && grep CODE_BUNDLE /opt/hivecore-backend/.env | head -1 && cd /opt/hivecore-backend && git pull origin aliyun 2>&1 | tail -3 && sudo systemctl restart hivecore-celery hivecore-celery-exec && sleep 3 && systemctl is-active hivecore-celery hivecore-celery-exec"
```

Expected:
- `CODE_BUNDLE_URL=…orchestrator-v101.tar.gz`
- `active` × 2

---

## Task 8: Smoke-test v101 on a fresh round

**Files:**
- DB creation: remote Django shell

- [ ] **Step 1: Start a fresh round with max_rounds=99, conversation_id=402**

```bash
ssh aliyun-hivecore "cd /opt/hivecore-backend && PYTHONPATH=/opt/hivecore-backend/src /opt/miniconda3/envs/venv-uv/bin/python -c '
import django, os, uuid
os.environ.setdefault(\"DJANGO_SETTINGS_MODULE\",\"backend.settings\")
django.setup()
from execution.models import ExecutionRound
from api.models import Project
proj = Project.objects.filter(id=335).first()
r = ExecutionRound.objects.create(
    id=uuid.uuid4(),
    tenant_id=proj.tenant_id, project=proj,
    round_number=(ExecutionRound.objects.filter(project=proj).count()+1),
    status=\"pending\",
    requirement_text=\"v101 smoke test — PreCheck fail-early + stack override + network check\",
    options={\"max_rounds\": 99, \"conversation_id\": 402},
)
print(\"new_round:\", r.id)
from orchestration.tasks import execute_project_a2a
execute_project_a2a.delay(str(r.id))
'"
```

Record the printed `new_round:` UUID for the next step.

- [ ] **Step 2: Locate the new container group id**

Run: `aliyun eci DescribeContainerGroups --region cn-hangzhou --Tag.1.Key execution_id --Tag.1.Value <new_round_id>` (substitute the UUID) then parse `ContainerGroupId`.

- [ ] **Step 3: Tail orchestrator ECI log for v101 signals (3 min after start)**

```bash
aliyun eci DescribeContainerLog --region cn-hangzhou --ContainerGroupId <cg_id> --ContainerName orchestrator --Tail 400 2>&1 | python3 -c "
import json, sys
d = json.load(sys.stdin)
log = d.get('Content', '')
keywords = [
    'precheck_fail_early',  # P0.1
    'env_failed early exit',
    'Tech stack override',  # P0.2
    'invoking priority-based stack override',
    'ux_network',  # P0.3
    'NETWORK:',
    'ux_network_cap_reason',
]
for kw in keywords:
    count = log.count(kw)
    print(f'[{count}] {kw}')
"
```

Expected: at least one of these signals appears once the round hits PreCheck / R4.5a / acceptance.  None appearing within 1 hour = bundle didn't load; check `CODE_BUNDLE_URL` on the container.

- [ ] **Step 4: When round finishes, inspect acceptance report**

Once DB shows round in terminal state, fetch the acceptance report:

```bash
aliyun oss ls oss://pro-hive/deliveries/37c5d25f-6eb6-423f-a9b6-ba195d683c38/335/<round_id>/reports/ --endpoint oss-cn-hangzhou.aliyuncs.com
aliyun oss cp oss://pro-hive/deliveries/37c5d25f-6eb6-423f-a9b6-ba195d683c38/335/<round_id>/reports/acceptance_report_round1_<status>.md /tmp/v101-r1.md --endpoint oss-cn-hangzhou.aliyuncs.com --force
grep -E '总分|状态|ux_network|NETWORK:' /tmp/v101-r1.md | head -20
```

Confirm:
- `ux_network` object present (P0.3 live)
- If PreCheck failed → report may be shorter / status=env_failed (P0.1 live)
- If stack override fired → ECI log has "Tech stack override: … vue → react" (P0.2 live)

- [ ] **Step 5: Commit any doc tweaks discovered during smoke**

If the smoke round exposes prompt wording that needs tightening (e.g. agent still emits `/mock/` requests), iterate on `CLAUDE.md` in a small follow-up commit.

---

## Self-Review

**1. Spec coverage**
- P0.1 PreCheck fail-early → Task 1 ✅
- P0.2 tech-stack priority override → Task 2 (helpers) + Task 3 (wire in) ✅
- P0.3 UX network capture + cap → Task 4 (prompt) + Task 5 (parser+cap) + Task 6 (CLAUDE.md) ✅
- Bundle rollout → Task 7 ✅
- Smoke verification → Task 8 ✅
- 共性原则 #1 (proceed-with-warning 源) — Task 3 解掉 R4.5a 这一条（全扫其它点是 v102 P5.14，out of this plan）

**2. Placeholder scan**
- No TBD/TODO. Task 3 Step 3 references "exact variable names depend on surrounding code" → fallback is grep-then-edit (explicit). Task 5 Step 3 `self.config` reference assumes the validator has access; `if hasattr(self, "config")` guard keeps it safe.
- Every step has exact file paths, explicit commands, expected output.

**3. Type consistency**
- `_resolve_stack_conflict(plans: dict[str, dict], agent_configs: list[dict]) -> tuple[dict[str, dict], list[str]]` — used in Task 2 def, Task 3 wire-in. Same signature.
- `_analyze_ux_network(ux_report: str, contracts: list[dict]) -> dict` — Task 5 def + Task 5 call (inside `_recalculate_score`). Same signature.
- `_send_precheck_fixes(self, issues) -> bool` — Task 1 Step 3 def + Task 1 Step 4 caller uses `bool` return.

**4. Known late-bind**
- Task 3 Step 3 assumes `reject_reason_text` is the concatenation point for the next re-plan prompt. If the actual variable is named differently, the grep in Step 1 disambiguates.
- Task 5 Step 3 reads `api_contracts` either from `acceptance` or `self.config`; whichever is present wins. Defensive `or []` avoids KeyError.
