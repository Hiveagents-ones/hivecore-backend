# HiveCore v105 — Bug Sweep Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close six independent, localized convergence gaps — agent port discipline (via prompt + svc-start FAIL), acceptance-prep cross-round reuse, tool_use merge/retry resilience, warning-audit upgrade, LLM stream chunk-idle watchdog, and R5.5 cowrite strategy.

**Architecture:** Six tightly-scoped edits across backend + deploy repos. Tasks are independent; can land one-by-one. No packaging/deploy per user direction — commit only.

**Tech Stack:** Python 3.10+ / pytest / asyncio / bash / HiveCore orchestrator

---

## File Structure

| File | Repo | Responsibility | Task |
|---|---|---|---|
| `deploy/orchestrator/agent-config/CLAUDE.md` | deploy | services.json port 硬约束 prompt | T1 |
| `deploy/orchestrator/agent-config/bashrc-extra.sh` | deploy | svc-start WARN → FAIL upgrade | T1 |
| `orchestration/_acceptance.py:1260-1360` | backend | acceptance-prep tooling cache | T2 |
| `orchestration/_acceptance.py:2955-2975` | backend | tool_use merge + retry | T3 |
| `docs/superpowers/audits/2026-04-19-warning-audit.md` | backend (new) | WARN-proceed inventory | T4 |
| `orchestration/_acceptance.py` (+ `container_orchestrator.py`) | backend | LLM stream chunk-idle guard | T5 |
| `orchestration/container_orchestrator.py:10681-10980` | backend | R5.5 cowrite strategy | T6 |
| `tests/*` | backend | Per-task test files | T1-T6 |

**Scope not implemented here (per spec)**: P5.15 Agent business knowledge retrieval → deferred to v106+ (placeholder in spec).

---

## Task 1: NEW — Agent 对 services.json 失聪（prompt 硬约束 + svc-start FAIL）

**Files:**
- Modify: `/Users/prayer/yiju/deploy/orchestrator/agent-config/CLAUDE.md` — append strong port contract section
- Modify: `/Users/prayer/yiju/deploy/orchestrator/agent-config/bashrc-extra.sh` — svc-start FAIL when no --port reference
- Test: `/Users/prayer/yiju/deploy/orchestrator/agent-config/README-v105-test.sh` (one-shot shell smoke test)

### Step 1: Write failing smoke test

Create `/Users/prayer/yiju/deploy/orchestrator/agent-config/README-v105-test.sh`:

```bash
#!/bin/bash
# v105 T1 smoke: svc-start must REJECT commands without --port
# and ACCEPT commands with --port / $MY_SERVICE_PORT.

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Mock supervisord so svc-start does not fail at write time
_svc_ensure_supervisord() { return 0; }
supervisorctl() { echo "mock: $*"; }
export -f _svc_ensure_supervisord supervisorctl

source "$SCRIPT_DIR/bashrc-extra.sh"

# Case 1: no port reference → FAIL (exit 1)
set +e
output=$(svc-start fail-no-port 1234 /tmp 'node server.js' 2>&1)
rc=$?
set -e
if [ "$rc" -eq 0 ]; then
    echo "FAIL: svc-start with bare 'node server.js' should have rejected (rc=$rc)"
    echo "$output"
    exit 2
fi
if ! echo "$output" | grep -qE "\[svc\] (FAIL|ERROR|REJECT)"; then
    echo "FAIL: expected FAIL/ERROR/REJECT message, got: $output"
    exit 2
fi

# Case 2: --port $MY_SERVICE_PORT → OK (rc=0, no FAIL message)
set +e
output=$(svc-start ok-explicit 1234 /tmp 'node server.js --port $MY_SERVICE_PORT' 2>&1)
rc=$?
set -e
if [ "$rc" -ne 0 ]; then
    echo "FAIL: svc-start with explicit --port should succeed (rc=$rc)"
    exit 2
fi

# Case 3: -p 3000 → OK
set +e
output=$(svc-start ok-dashp 3000 /tmp 'python -m app -p 3000' 2>&1)
rc=$?
set -e
if [ "$rc" -ne 0 ]; then
    echo "FAIL: svc-start with '-p 3000' should succeed (rc=$rc)"
    exit 2
fi

echo "ALL PASS"
```

Make executable: `chmod +x /Users/prayer/yiju/deploy/orchestrator/agent-config/README-v105-test.sh`

### Step 2: Run test to verify FAIL

Run: `bash /Users/prayer/yiju/deploy/orchestrator/agent-config/README-v105-test.sh`
Expected: FAIL on Case 1 — current code only WARNs, returns success. Test's `rc -ne 0` check fails.

### Step 3: Upgrade svc-start: WARN → FAIL

In `/Users/prayer/yiju/deploy/orchestrator/agent-config/bashrc-extra.sh`, locate the v102 P3.10 WARN block (inserted after `fuser -k "${port}/tcp"` / `sleep 0.3`):

```bash
    # v102 P3.10: warn if command does not reference the port env.
    if ! echo "$cmd" | grep -qE '(\$port|\$MY_SERVICE_PORT|--port|-p[[:space:]])'; then
        echo "[svc] WARN: command does not reference \$port/\$MY_SERVICE_PORT/--port/-p" >&2
        echo "[svc]   command: $cmd" >&2
        echo "[svc]   service: $name (expected port $port)" >&2
        echo "[svc]   if the service binds to a different port, it will drift from services.json" >&2
    fi
```

Replace with:

```bash
    # v105 T1 (was v102 P3.10): REJECT commands without explicit
    # port reference.  agents must pass --port / -p / $MY_SERVICE_PORT
    # or $port explicitly.  WARN was insufficient — Supervisor
    # observed agents ignore warnings (v97 R4 / v98 R5 / v101 R3
    # all had Supervisor reporting port drift and agent not reacting).
    if ! echo "$cmd" | grep -qE '(\$port|\$MY_SERVICE_PORT|--port|-p[[:space:]])'; then
        echo "[svc] FAIL: command refuses to start — no explicit port argument" >&2
        echo "[svc]   command: $cmd" >&2
        echo "[svc]   service: $name (services.json port $port)" >&2
        echo "[svc]   required: add --port \$MY_SERVICE_PORT or -p \$MY_SERVICE_PORT" >&2
        echo "[svc]   framework defaults (3000/5173/8080) drift from consensus and cause port-drift failures" >&2
        return 1
    fi
```

### Step 4: Append prompt hard-constraint to CLAUDE.md

In `/Users/prayer/yiju/deploy/orchestrator/agent-config/CLAUDE.md`, append at the end:

```markdown

### 服务端口约束 — services.json 是合同（v105 T1，硬约束）

`/workspace/shared/services.json` 里每个 service 的 `port` 字段是 **consensus-agreed 硬合同**。启动服务时必须：

1. **命令里显式传 port 参数**：
   - Node/Express：`node server.js --port $MY_SERVICE_PORT`
   - Vite：`vite --port $MY_SERVICE_PORT --host 0.0.0.0`
   - uvicorn：`uvicorn app:main --port $MY_SERVICE_PORT`
   - mvn/SpringBoot：`mvn spring-boot:run -Dspring-boot.run.arguments=--server.port=$MY_SERVICE_PORT`
2. **启动后 curl 自己的端口验证**：`curl -sf http://localhost:$MY_SERVICE_PORT/`（一次性验证，非 loop）
3. **绝对禁止**：
   - `npm run dev` 不带 `-- --port $MY_SERVICE_PORT` 参数（Vite 会降级到默认 5173）
   - `mvn spring-boot:run` 不带 port 参数（降级到 8080）
   - 依赖 framework 默认端口

**如果 svc-start 拒绝你的命令（exit 1）**，说明命令没带 port 参数。修改命令再 svc-start，不要绕过。v102 之前只 WARN，agent 经常忽略；v105 起硬性拒绝启动。
```

### Step 5: Run test to verify pass

Run: `bash /Users/prayer/yiju/deploy/orchestrator/agent-config/README-v105-test.sh`
Expected: `ALL PASS`

### Step 6: Commit in deploy repo

```bash
cd /Users/prayer/yiju/deploy
git add orchestrator/agent-config/CLAUDE.md orchestrator/agent-config/bashrc-extra.sh orchestrator/agent-config/README-v105-test.sh
git commit -m "fix(svc-start): reject commands without explicit port (v105 T1)

v102 P3.10 only WARNed when svc-start saw no --port / -p /
\$MY_SERVICE_PORT / \$port reference.  Live runs showed agents
ignore the warning: v97 R4 had 10 fullstack deferred port-drift
items, v98 R5 had 10, v101 R1/R2/R3 all env_failed.  WARN was
not enough; the agents bind to framework defaults (npm run dev
→ 5173, mvn → 8080) and services.json drifts silently.

Now svc-start returns 1 for non-conforming commands, forcing
the agent to fix the command before the service starts.
CLAUDE.md gains a hard-constraint section that enumerates the
correct port-argument form for each framework."
```

No AI footer, no Co-Authored-By, no emojis.

---

## Task 2: P4.13 — acceptance-prep 复用

**Files:**
- Modify: `/Users/prayer/yiju/backend/orchestration/_acceptance.py:1260-1360` — acceptance-prep phase
- Test: `/Users/prayer/yiju/backend/tests/acceptance_prep_reuse_test.py` (new)

**Idea:** First round's acceptance-prep LLM output (PREP_COMPLETE summary + environment facts) is saved to `<shared_dir>/acceptance_tooling.json`. Rounds 2+ read this file and skip the LLM call (prep_rc = 0, prep_text = cached_summary).

### Step 1: Write failing test

Create `/Users/prayer/yiju/backend/tests/acceptance_prep_reuse_test.py`:

```python
# -*- coding: utf-8 -*-
"""v105 P4.13: acceptance-prep cache reused across rounds."""
import json
import os
import tempfile


def test_prep_cache_write_and_read():
    from orchestration._acceptance import (
        _write_prep_cache, _read_prep_cache,
    )
    with tempfile.TemporaryDirectory() as shared_dir:
        summary = "PREP_COMPLETE\n- project: Vue + Node\n- playwright: ok"
        usage = {"input_tokens": 500, "output_tokens": 200}
        _write_prep_cache(shared_dir, summary, usage)
        cached = _read_prep_cache(shared_dir)
        assert cached is not None
        assert cached["summary"] == summary
        assert cached["usage"] == usage


def test_prep_cache_read_missing_returns_none():
    from orchestration._acceptance import _read_prep_cache
    with tempfile.TemporaryDirectory() as shared_dir:
        assert _read_prep_cache(shared_dir) is None


def test_prep_cache_empty_shared_dir_is_noop():
    from orchestration._acceptance import (
        _read_prep_cache, _write_prep_cache,
    )
    assert _read_prep_cache(None) is None
    assert _read_prep_cache("") is None
    _write_prep_cache(None, "x", {})  # must not raise
    _write_prep_cache("", "x", {})


def test_prep_cache_corrupt_file_returns_none():
    from orchestration._acceptance import _read_prep_cache
    with tempfile.TemporaryDirectory() as shared_dir:
        path = os.path.join(shared_dir, "acceptance_tooling.json")
        with open(path, "w") as f:
            f.write("not json {{{")
        assert _read_prep_cache(shared_dir) is None


def test_prep_cache_file_shape():
    """Expected JSON keys: summary, usage, written_at."""
    from orchestration._acceptance import _write_prep_cache
    with tempfile.TemporaryDirectory() as shared_dir:
        _write_prep_cache(
            shared_dir, "PREP_COMPLETE x",
            {"input_tokens": 100},
        )
        path = os.path.join(shared_dir, "acceptance_tooling.json")
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        assert "summary" in data
        assert "usage" in data
        assert "written_at" in data
```

### Step 2: Run to verify FAIL

Run: `cd /Users/prayer/yiju/backend && pytest tests/acceptance_prep_reuse_test.py -v`
Expected: 5 fail with ImportError.

### Step 3: Add cache helpers

In `orchestration/_acceptance.py`, near the other v103/v104 module-level helpers (around `_analyze_ux_network`), add:

```python
# v105 P4.13: acceptance-prep cross-round cache.  Prep phase does
# an LLM call costing ~$0.30 and ~30s per round.  Once the project
# layout is stable, the prep output is essentially identical across
# rounds — reuse the first round's summary.

_PREP_CACHE_FILE = "acceptance_tooling.json"


def _write_prep_cache(
    shared_dir: str | None,
    summary: str,
    usage: dict | None,
) -> None:
    """Persist first round's prep output for later reuse."""
    import datetime as _dt
    import json as _json
    import os as _os

    if not shared_dir:
        return
    path = _os.path.join(shared_dir, _PREP_CACHE_FILE)
    payload = {
        "summary": summary,
        "usage": usage or {},
        "written_at": _dt.datetime.now(
            _dt.timezone.utc,
        ).isoformat(),
    }
    try:
        _os.makedirs(shared_dir, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            _json.dump(payload, f, ensure_ascii=False, indent=2)
    except OSError:
        logger.warning(
            "Failed to write acceptance_tooling.json at %s", path,
        )


def _read_prep_cache(shared_dir: str | None) -> dict | None:
    """Return {summary, usage, written_at} or None."""
    import json as _json
    import os as _os

    if not shared_dir:
        return None
    path = _os.path.join(shared_dir, _PREP_CACHE_FILE)
    if not _os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            return _json.load(f)
    except (OSError, ValueError):
        return None
```

### Step 4: Wire cache into prep phase

Locate `_acceptance_prep` (grep for `"acceptance-prep"` — around line 1283). At the top of the method (after prep_prompt is built, before the `try: from claude_runner import ClaudeRunner` block), check cache:

```python
        # v105 P4.13: reuse prep summary across rounds when present
        _cached = _read_prep_cache(
            getattr(self, "_shared_dir", None),
        )
        if _cached and _cached.get("summary"):
            logger.info(
                "Acceptance prep: reusing cached summary "
                "(written_at=%s)",
                _cached.get("written_at", "?"),
            )
            return {
                "success": True,
                "summary": _cached["summary"],
                "usage": _cached.get("usage", {}),
            }
```

After successful prep (in the "Prep succeeded" branch, around line 1335-1339 where `PREP_COMPLETE` is detected), add cache write:

Locate:

```python
        if prep_text and "PREP_COMPLETE" in prep_text:
            idx = prep_text.index("PREP_COMPLETE")
            summary = prep_text[idx:idx + 500]
            logger.info("Acceptance prep OK: %s", summary[:200])
            return {"success": True, "summary": summary, "usage": result.usage}
```

Change to:

```python
        if prep_text and "PREP_COMPLETE" in prep_text:
            idx = prep_text.index("PREP_COMPLETE")
            summary = prep_text[idx:idx + 500]
            logger.info("Acceptance prep OK: %s", summary[:200])
            # v105 P4.13: cache first-round prep for reuse
            _write_prep_cache(
                getattr(self, "_shared_dir", None),
                summary, result.usage,
            )
            return {"success": True, "summary": summary, "usage": result.usage}
```

### Step 5: Run tests

Run: `cd /Users/prayer/yiju/backend && pytest tests/acceptance_prep_reuse_test.py -v`
Expected: 5 pass.

Broader regression: `cd /Users/prayer/yiju/backend && pytest tests/ -k "acceptance or ux_network or precheck" --tb=short 2>&1 | tail -15`
Expected: all pass.

### Step 6: Commit

```bash
cd /Users/prayer/yiju/backend
git add orchestration/_acceptance.py tests/acceptance_prep_reuse_test.py
git commit -m "feat(acceptance): cross-round prep cache (v105 P4.13)

acceptance-prep was a fresh LLM call every round (~\$0.30,
~30s).  Project layout is stable across rounds; reuse the
first round's PREP_COMPLETE summary.

_write_prep_cache stamps <shared_dir>/acceptance_tooling.json
on the first successful prep.  Subsequent rounds check the
cache at method entry — hit ⇒ skip the LLM call entirely
and return the cached summary/usage."
```

---

## Task 3: P2.9 — tool_use 合并 + retry

**Files:**
- Modify: `/Users/prayer/yiju/backend/orchestration/_acceptance.py:2955-2975` — scoring tool_use extraction
- Test: `/Users/prayer/yiju/backend/tests/tool_use_merge_test.py` (new)

**Idea:** Sometimes the LLM emits multiple `tool_use` blocks for `submit_score` — current code takes the FIRST only, discarding later ones (which may contain corrected values). Merge all blocks (later keys override earlier — this is what LLMs mean when they emit multi-block), and if final result is empty / missing required fields, retry once.

### Step 1: Write failing test

Create `/Users/prayer/yiju/backend/tests/tool_use_merge_test.py`:

```python
# -*- coding: utf-8 -*-
"""v105 P2.9: tool_use block merge + empty-retry."""


def test_merge_single_tool_use_block():
    from orchestration._acceptance import _merge_tool_use_blocks
    blocks = [
        type("B", (), {"type": "tool_use", "name": "submit_score",
                       "input": {"score": 80, "status": "partial"}})(),
    ]
    merged = _merge_tool_use_blocks(blocks, "submit_score")
    assert merged == {"score": 80, "status": "partial"}


def test_merge_multiple_tool_use_blocks_last_wins():
    """LLM emits two submit_score — merge with later values winning."""
    from orchestration._acceptance import _merge_tool_use_blocks
    blocks = [
        type("B", (), {"type": "tool_use", "name": "submit_score",
                       "input": {"score": 50, "status": "failed"}})(),
        type("B", (), {"type": "tool_use", "name": "submit_score",
                       "input": {"score": 80, "status": "partial"}})(),
    ]
    merged = _merge_tool_use_blocks(blocks, "submit_score")
    assert merged == {"score": 80, "status": "partial"}


def test_merge_ignores_other_tool_names():
    from orchestration._acceptance import _merge_tool_use_blocks
    blocks = [
        type("B", (), {"type": "tool_use", "name": "other",
                       "input": {"x": 1}})(),
        type("B", (), {"type": "tool_use", "name": "submit_score",
                       "input": {"score": 60}})(),
    ]
    merged = _merge_tool_use_blocks(blocks, "submit_score")
    assert merged == {"score": 60}


def test_merge_ignores_text_blocks():
    from orchestration._acceptance import _merge_tool_use_blocks
    blocks = [
        type("B", (), {"type": "text", "text": "thinking..."})(),
        type("B", (), {"type": "tool_use", "name": "submit_score",
                       "input": {"score": 75}})(),
    ]
    merged = _merge_tool_use_blocks(blocks, "submit_score")
    assert merged == {"score": 75}


def test_merge_no_matching_block_returns_none():
    from orchestration._acceptance import _merge_tool_use_blocks
    blocks = [
        type("B", (), {"type": "text", "text": "x"})(),
    ]
    assert _merge_tool_use_blocks(blocks, "submit_score") is None


def test_merge_empty_blocks_returns_none():
    from orchestration._acceptance import _merge_tool_use_blocks
    assert _merge_tool_use_blocks([], "submit_score") is None


def test_merge_fields_union_across_blocks():
    """Two blocks with disjoint keys — merged output has both."""
    from orchestration._acceptance import _merge_tool_use_blocks
    blocks = [
        type("B", (), {"type": "tool_use", "name": "submit_score",
                       "input": {"score": 60}})(),
        type("B", (), {"type": "tool_use", "name": "submit_score",
                       "input": {"ux_score": 40}})(),
    ]
    merged = _merge_tool_use_blocks(blocks, "submit_score")
    assert merged == {"score": 60, "ux_score": 40}
```

### Step 2: Run to verify FAIL

Run: `cd /Users/prayer/yiju/backend && pytest tests/tool_use_merge_test.py -v`
Expected: 7 fail with ImportError.

### Step 3: Add `_merge_tool_use_blocks` module helper

Near the other v103/v104/v105 module helpers in `_acceptance.py`:

```python
# v105 P2.9: merge multiple tool_use blocks from a single LLM
# response.  Anthropic API occasionally emits two submit_score
# tool_use blocks (e.g. a "first pass" then "correction"); the
# legacy code took only the first.  Merging later-wins semantics
# matches LLM intent — the final block is the corrected output.

def _merge_tool_use_blocks(
    blocks: list,
    tool_name: str,
) -> dict | None:
    """Merge all tool_use blocks matching tool_name.  Later block
    keys override earlier ones.  Returns None if no matching block.
    """
    merged: dict = {}
    found = False
    for b in blocks or []:
        if getattr(b, "type", None) != "tool_use":
            continue
        if getattr(b, "name", None) != tool_name:
            continue
        inp = getattr(b, "input", None)
        if isinstance(inp, dict):
            merged.update(inp)
            found = True
    return merged if found else None
```

### Step 4: Wire into the scoring path

Locate `_score_via_tool_call` (line 2762). The extraction block (line 2955-2960):

```python
            # Extract tool_use block from response content
            tool_input = None
            for block in response.content:
                if block.type == "tool_use" and block.name == "submit_score":
                    tool_input = block.input
                    break
```

Replace with:

```python
            # v105 P2.9: merge all submit_score tool_use blocks
            # (LLM sometimes emits multiple; later-wins).
            tool_input = _merge_tool_use_blocks(
                response.content, "submit_score",
            )
```

Then the downstream `if not tool_input:` branch already handles the empty case — that's the retry fallback.

Also apply the same pattern to the per-requirement scoring path. Grep for `submit_requirements` (line 3041 and 3071 area) and look for a similar `for block in response.content` loop. Replace with `_merge_tool_use_blocks(response.content, "submit_requirements")`.

Confirm the LLM response has a `.content` list with objects having `.type` and `.name` / `.input` / `.text` attrs — this is Anthropic SDK's response shape.

### Step 5: Run tests

Run: `cd /Users/prayer/yiju/backend && pytest tests/tool_use_merge_test.py -v`
Expected: 7 pass.

Regression: `cd /Users/prayer/yiju/backend && pytest tests/ -k "acceptance" --tb=short 2>&1 | tail -15`
Expected: all pass.

### Step 6: Commit

```bash
cd /Users/prayer/yiju/backend
git add orchestration/_acceptance.py tests/tool_use_merge_test.py
git commit -m "fix(acceptance): merge multi tool_use blocks (v105 P2.9)

Anthropic API occasionally emits multiple submit_score /
submit_requirements tool_use blocks for a single turn (first
pass then correction).  The old code took only the first
block, discarding later corrections.

_merge_tool_use_blocks walks all matching blocks and applies
later-wins merge semantics, so corrections land.  Empty-match
still returns None, so the existing fallback-to-parse path
fires unchanged when no tool_use is emitted at all."
```

---

## Task 4: P5.14 — proceed-with-warning audit

**Files:**
- Create: `/Users/prayer/yiju/backend/docs/superpowers/audits/2026-04-19-warning-audit.md` — inventory + classification
- Modify (after audit): 1-3 callers identified as "should fail-fast"
- Test: manual review of the audit doc; at least one regression test for any behavior change

### Step 1: Run the grep-audit

```bash
cd /Users/prayer/yiju/backend
grep -n "logger\.warning" orchestration/*.py | \
    grep -vE "^.*_acceptance\.py.*raise" | wc -l
# Get total warning log sites
grep -n "logger\.warning" orchestration/*.py > /tmp/v105-warnings.txt
# For each, check if it's followed by 'continue' or returns error vs. silently proceeds
wc -l /tmp/v105-warnings.txt
```

Expected: a few hundred hits. Not all need upgrading.

### Step 2: Write the audit doc

Create `/Users/prayer/yiju/backend/docs/superpowers/audits/2026-04-19-warning-audit.md`:

```markdown
# WARN-Proceed Audit (v105 P5.14)

Goal: every `logger.warning(...)` followed by silent continuation is a
potential "symptom hidden, round keeps running" bug.  Inventory every
such site and classify:

- **KEEP**: benign — warning is sufficient signal for humans, behavior is correct
- **UPGRADE_ERROR**: should be `logger.error` + raise (stop the round, fail cleanly)
- **UPGRADE_HARD_STOP**: should short-circuit round: `return {"status": "failed", ...}`

## Inventory (generated by grep)

| file:line | warning text (first 60 chars) | Classification | Notes |
|---|---|---|---|
| ... | ... | ... | ... |

(Filled in during audit — NOT a placeholder in the plan.  The
implementer fills this during Step 3.)

## Upgrade candidates

List each site that warrants UPGRADE_*.  For each:
- Before: current code
- After: proposed change
- Rationale

## Non-goals

Sites marked KEEP stay as-is.  Do not mass-refactor.
```

### Step 3: Populate the audit

Manually walk through `grep -n "logger\.warning" orchestration/*.py` output. For each:

- If the warning is in an exception handler that returns an error dict or raises → **KEEP** (behavior is already correct)
- If the warning is followed by `continue` in a loop that skips one bad item but processes others → **KEEP** (skip-and-continue is intentional)
- If the warning is followed by `return` that returns degraded result (e.g. `return None`, `return []`, `return {"success": False, ...}`) but the caller doesn't check → **UPGRADE_ERROR candidate**
- If the warning hides a config / bundle / consensus level failure but the round keeps running → **UPGRADE_HARD_STOP candidate**

Fill the table in the audit doc.

### Step 4: Fix the top 1-3 UPGRADE_HARD_STOP sites

For each, modify the code AND add a failing→passing test.

Example pattern (1-2 representative cases; do not over-refactor):

```python
# Before (example):
try:
    cfg = json.loads(raw)
except Exception:
    logger.warning("config parse failed, using empty dict")
    cfg = {}

# After:
try:
    cfg = json.loads(raw)
except Exception as exc:
    logger.error("config parse failed: %s", exc)
    raise RuntimeError(f"invalid config: {exc}") from exc
```

Constraint: only upgrade sites where the silent degradation has demonstrably hidden real bugs (search git history / audit log for references).  Do NOT upgrade speculatively.

If the audit finds 0 clear UPGRADE_HARD_STOP candidates, that's also valid — commit the audit doc alone as a no-op inventory for future reference.

### Step 5: Commit

```bash
cd /Users/prayer/yiju/backend
git add docs/superpowers/audits/2026-04-19-warning-audit.md
# If any code changes land, include them:
# git add orchestration/*.py tests/v105_warning_upgrade_test.py
git commit -m "docs(audit): WARN-proceed inventory + upgrades (v105 P5.14)

grep'd all logger.warning sites in orchestration/ and
classified each as KEEP / UPGRADE_ERROR / UPGRADE_HARD_STOP.
Upgraded <N> sites where silent degradation was masking
real failures (documented in audit doc)."
```

Update `<N>` with actual count. If 0 upgrades, change message to "v105 P5.14 inventory only".

---

## Task 5: P1.5 — LLM stream chunk-idle watchdog

**Files:**
- Modify: `/Users/prayer/yiju/backend/orchestration/_acceptance.py` — wrap DashScope / anthropic `messages.create(stream=True)` calls
- Create: `/Users/prayer/yiju/backend/tests/llm_chunk_idle_test.py`

**Idea:** When DashScope returns `stream=False` it's atomic (already covered by `asyncio.wait_for` elsewhere). When `stream=True`, the SDK yields chunks; if no chunk arrives for >60s but the connection stays open, the caller hangs.

### Step 1: Write failing tests

Create `/Users/prayer/yiju/backend/tests/llm_chunk_idle_test.py`:

```python
# -*- coding: utf-8 -*-
"""v105 P1.5: chunk-idle detection around async iteration."""
import asyncio


async def _slow_chunks(n: int, delay: float):
    """Generator that yields n chunks, delay seconds apart."""
    for i in range(n):
        await asyncio.sleep(delay)
        yield f"chunk-{i}"


def test_chunk_idle_guard_completes_when_chunks_fast():
    from orchestration._acceptance import _iter_with_chunk_idle_guard

    async def _main():
        chunks = []
        async for c in _iter_with_chunk_idle_guard(
            _slow_chunks(3, 0.05), idle_limit=2.0,
        ):
            chunks.append(c)
        return chunks

    result = asyncio.run(_main())
    assert result == ["chunk-0", "chunk-1", "chunk-2"]


def test_chunk_idle_guard_raises_when_gap_exceeds_limit():
    import pytest
    from orchestration._acceptance import (
        _iter_with_chunk_idle_guard, LLMStreamStalled,
    )

    async def _main():
        async for _ in _iter_with_chunk_idle_guard(
            _slow_chunks(3, 1.0), idle_limit=0.2,
        ):
            pass

    with pytest.raises(LLMStreamStalled):
        asyncio.run(_main())


def test_chunk_idle_guard_empty_iterator_ok():
    from orchestration._acceptance import _iter_with_chunk_idle_guard

    async def _empty():
        if False:
            yield None

    async def _main():
        return [x async for x in _iter_with_chunk_idle_guard(
            _empty(), idle_limit=1.0,
        )]

    result = asyncio.run(_main())
    assert result == []
```

### Step 2: Run to verify FAIL

Run: `cd /Users/prayer/yiju/backend && pytest tests/llm_chunk_idle_test.py -v`
Expected: 3 fail with ImportError.

### Step 3: Add `_iter_with_chunk_idle_guard` + `LLMStreamStalled`

Near the other helpers in `_acceptance.py`:

```python
# v105 P1.5: chunk-idle guard for streaming LLM responses.  Wraps
# an async iterator; if more than idle_limit seconds pass between
# successive chunks, raises LLMStreamStalled.  Upstream catches
# this and retries the call.

class LLMStreamStalled(Exception):
    """Raised when LLM stream yields no new chunk within idle_limit."""


async def _iter_with_chunk_idle_guard(aiter, idle_limit: float = 60.0):
    """Yield from aiter, raising LLMStreamStalled if inter-chunk gap
    exceeds idle_limit seconds.  Empty iterators complete normally.
    """
    while True:
        try:
            chunk = await asyncio.wait_for(
                aiter.__anext__(), timeout=idle_limit,
            )
        except StopAsyncIteration:
            return
        except asyncio.TimeoutError as exc:
            raise LLMStreamStalled(
                f"no chunk for >{idle_limit}s"
            ) from exc
        yield chunk
```

**Wiring note**: this is a PRIMITIVE. Actual stream call sites (where `client.messages.create(stream=True)` is called) need to be wrapped when they iterate. Since those sites may be in `_acceptance.py` / `container_orchestrator.py` / inside ClaudeRunner, a thorough wiring is out of scope for this plan — **ship the primitive + tests** and leave a TODO at each discovered stream site pointing to this helper. Subsequent ad-hoc patches can adopt.

Grep known stream sites:
```bash
cd /Users/prayer/yiju/backend && grep -n "stream=True\|messages.stream" orchestration/*.py | head -20
```

At each site, leave a `# TODO(v105 P1.5): wrap with _iter_with_chunk_idle_guard(...)` comment.

### Step 4: Run tests

Run: `cd /Users/prayer/yiju/backend && pytest tests/llm_chunk_idle_test.py -v`
Expected: 3 pass.

### Step 5: Commit

```bash
cd /Users/prayer/yiju/backend
git add orchestration/_acceptance.py tests/llm_chunk_idle_test.py
git commit -m "feat(acceptance): chunk-idle guard primitive (v105 P1.5)

Streaming LLM calls can hang when the server stops sending
chunks without closing the connection.  qwen3.5 has been
observed to truncate mid-stream with no error.

_iter_with_chunk_idle_guard wraps an async iterator and raises
LLMStreamStalled if more than idle_limit (default 60s) passes
between successive chunks.  Upstream catches and retries.

Helper shipped with tests; wiring at each call site left as
follow-up TODOs (grep 'v105 P1.5' after this commit)."
```

---

## Task 6: P4.12 — R5.5 cowrite strategy

**Files:**
- Modify: `/Users/prayer/yiju/backend/orchestration/container_orchestrator.py:10681-10980` — R5.5 file conflict handling
- Create: `/Users/prayer/yiju/backend/tests/r55_cowrite_test.py`

**Idea:** R5.5 currently detects file conflicts and asks all involved agents to revise plans (splitting strategy). Some files are small and co-writing is natural. Add a strategy decision: `strategy ∈ {"split", "cowrite"}` per conflict, based on file size + historical conflict frequency. cowrite means: one agent adds their component, the other adds theirs, no owner change needed.

### Step 1: Write failing test

Create `/Users/prayer/yiju/backend/tests/r55_cowrite_test.py`:

```python
# -*- coding: utf-8 -*-
"""v105 P4.12: R5.5 cowrite vs split strategy."""
import os
import tempfile


def test_decide_conflict_strategy_small_file_cowrite():
    """Small file (<100 lines) → cowrite is fine."""
    from orchestration.container_orchestrator import (
        _decide_file_conflict_strategy,
    )
    with tempfile.TemporaryDirectory() as repo:
        fpath = os.path.join(repo, "app.tsx")
        with open(fpath, "w") as f:
            f.write("x\n" * 30)
        strategy = _decide_file_conflict_strategy(
            repo, "app.tsx", conflict_count_so_far=0,
        )
        assert strategy == "cowrite"


def test_decide_conflict_strategy_large_file_split():
    """Large file (>=300 lines) → force split."""
    from orchestration.container_orchestrator import (
        _decide_file_conflict_strategy,
    )
    with tempfile.TemporaryDirectory() as repo:
        fpath = os.path.join(repo, "big.tsx")
        with open(fpath, "w") as f:
            f.write("x\n" * 500)
        strategy = _decide_file_conflict_strategy(
            repo, "big.tsx", conflict_count_so_far=0,
        )
        assert strategy == "split"


def test_decide_conflict_strategy_high_conflict_frequency_splits():
    """Same file re-conflicted ≥3 times → force split regardless of size."""
    from orchestration.container_orchestrator import (
        _decide_file_conflict_strategy,
    )
    with tempfile.TemporaryDirectory() as repo:
        fpath = os.path.join(repo, "small.tsx")
        with open(fpath, "w") as f:
            f.write("x\n" * 30)
        strategy = _decide_file_conflict_strategy(
            repo, "small.tsx", conflict_count_so_far=3,
        )
        assert strategy == "split"


def test_decide_conflict_strategy_missing_file_defaults_cowrite():
    """File doesn't exist yet (new file conflict) → cowrite default."""
    from orchestration.container_orchestrator import (
        _decide_file_conflict_strategy,
    )
    with tempfile.TemporaryDirectory() as repo:
        strategy = _decide_file_conflict_strategy(
            repo, "does-not-exist.tsx", conflict_count_so_far=0,
        )
        assert strategy == "cowrite"
```

### Step 2: Run to verify FAIL

Run: `cd /Users/prayer/yiju/backend && pytest tests/r55_cowrite_test.py -v`
Expected: 4 fail with ImportError.

### Step 3: Add `_decide_file_conflict_strategy` helper

Near the v103/v104 helpers in `container_orchestrator.py`:

```python
# v105 P4.12: R5.5 conflict strategy — cowrite vs split.
# Some file conflicts are natural (e.g. App.tsx with multiple
# components added concurrently).  Splitting forces an owner
# decision that makes no sense.  Use file size + conflict
# history to decide.

_COWRITE_SIZE_THRESHOLD = 300  # lines; above this → split
_COWRITE_FREQ_THRESHOLD = 3    # prev conflicts; at/above → split


def _decide_file_conflict_strategy(
    repo_dir: str,
    file_path: str,
    conflict_count_so_far: int,
) -> str:
    """Return "cowrite" or "split" based on file size + history."""
    import os as _os

    full = _os.path.join(repo_dir, file_path)
    if not _os.path.isfile(full):
        # File doesn't exist yet — cowrite default (they're both
        # creating it; one adds part A, one adds part B)
        return "cowrite"
    try:
        with open(full, encoding="utf-8", errors="ignore") as f:
            line_count = sum(1 for _ in f)
    except OSError:
        return "cowrite"
    if line_count >= _COWRITE_SIZE_THRESHOLD:
        return "split"
    if conflict_count_so_far >= _COWRITE_FREQ_THRESHOLD:
        return "split"
    return "cowrite"
```

### Step 4: Integrate into R5.5 review prompt

Locate the R5.5 review block (around line 10729-10980). The prompt construction for reviewing conflicts builds messages per agent. Add strategy annotation to the per-file conflict description passed to agents.

Find where file conflicts are formatted for the review prompt (grep `file_conflicts` near line 10757 onwards). Near:

```python
                for _f, _agents in list(file_conflicts.items())[:15]:
```

Compute and include strategy:

```python
                # v105 P4.12: decide cowrite vs split per file
                _conflict_history = getattr(
                    self, "_r55_conflict_counts", {},
                )
                for _f, _agents in list(file_conflicts.items())[:15]:
                    _strategy = _decide_file_conflict_strategy(
                        getattr(self.workspace, "repo_dir", ".") or ".",
                        _f,
                        _conflict_history.get(_f, 0),
                    )
                    _strategy_hint = (
                        "cowrite: each agent adds their part, "
                        "no owner change needed"
                        if _strategy == "cowrite"
                        else "split: Manager decides single owner"
                    )
                    # ... existing message formatting ...
                    # append _strategy_hint to the text shown to agents
                    # (find the existing string-building line and include it)
```

After R5.5 concludes, increment `self._r55_conflict_counts[f] += 1` so next-round revisits decide based on accumulated history.

Full prompt integration depends on the existing string-building pattern in your file — read lines 10745-10800 carefully and add `strategy=X` as a bullet next to the other per-file bullets.

### Step 5: Run tests

Run: `cd /Users/prayer/yiju/backend && pytest tests/r55_cowrite_test.py -v`
Expected: 4 pass.

### Step 6: Commit

```bash
cd /Users/prayer/yiju/backend
git add orchestration/container_orchestrator.py tests/r55_cowrite_test.py
git commit -m "feat(consensus): R5.5 cowrite vs split strategy (v105 P4.12)

R5.5 file-conflict resolution previously asked Manager to pick
a single owner for every conflict (split strategy).  Small
files with natural concurrent edits (App.tsx add component A,
add component B) waste a round.

_decide_file_conflict_strategy now returns 'cowrite' or 'split'
based on file size (<300 lines → cowrite) and conflict history
(≥3 prior conflicts → force split).  R5.5 review prompt carries
the strategy hint so agents know whether to wait or proceed
concurrently."
```

---

## Self-Review

**Spec coverage** (all 6 + explicit skip):
- NEW Agent services.json 失聪 → T1 ✅ (prompt + svc-start FAIL)
- P4.13 acceptance-prep cache → T2 ✅
- P2.9 tool_use merge → T3 ✅
- P5.14 warning audit → T4 ✅
- P1.5 chunk-idle watchdog → T5 ✅ (primitive + TODOs; full wiring follow-up)
- P4.12 R5.5 cowrite → T6 ✅
- P5.15 biz knowledge → intentionally skipped (spec placeholder)

**Placeholder scan**: Task 4's audit doc contains a "filled in during audit" line — this is explicit guidance to the implementer, not a plan placeholder. No other TBDs.

**Type consistency**:
- `_write_prep_cache` / `_read_prep_cache` — T2
- `_merge_tool_use_blocks(blocks, tool_name)` — T3
- `_iter_with_chunk_idle_guard(aiter, idle_limit)` + `LLMStreamStalled` — T5
- `_decide_file_conflict_strategy(repo_dir, file_path, conflict_count_so_far)` — T6
- `_PREP_CACHE_FILE` / `_COWRITE_SIZE_THRESHOLD` / `_COWRITE_FREQ_THRESHOLD` — constants

All consistent across tasks.

**Repo boundaries**:
- T1 touches **deploy repo** (`/Users/prayer/yiju/deploy`): `orchestrator/agent-config/CLAUDE.md` + `orchestrator/agent-config/bashrc-extra.sh` + `orchestrator/agent-config/README-v105-test.sh`
- T2-T6 touch **backend repo** (`/Users/prayer/yiju/backend`)
- No packaging, no deployment — commits only per user direction

**Known follow-ups** (noted but NOT in this plan):
- T5 stream-guard wiring at each DashScope call site (adopt helper incrementally)
- T4 may surface UPGRADE_* candidates beyond this plan's budget — log in audit doc for v106

---

Plan saved to `/Users/prayer/yiju/backend/docs/superpowers/plans/2026-04-19-hivecore-v105-bug-sweep.md`.

**Two execution options:**

**1. Subagent-Driven (recommended)** — fresh subagent per task, two-stage review.

**2. Inline Execution** — batch with checkpoints.

**Which approach?**
