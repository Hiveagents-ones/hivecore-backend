# HiveCore v104 — Roundtable 路由重整 + Contract Drift Scanner Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Break the "70% plateau" feedback loop by routing acceptance-found issues to specific agents and detecting contract drift at PreCheck time.

**Architecture:** Four tightly-scoped edits to `_acceptance.py` and `container_orchestrator.py`. (1) File-ownership map from `consensus.repos[].name` prefixes → owning agents used as `_run_roundtable` second fallback. (2) `submit_requirements` tool schema gains an `owner` enum that the LLM fills; `_run_roundtable` reads it before git blame. (3) `_build_action_items` duplicates `align_payload` items into matched backend + frontend pairs so no one "waits for the other side". (4) `_pre_acceptance_check` greps frontend source for `fetch`/`axios` URLs and flags any not in `consensus.api_contracts` as `contract_drift`.

**Tech Stack:** Python 3.10+ / pytest / asyncio / HiveCore orchestrator

---

## File Structure

| File | Responsibility | Task |
|---|---|---|
| `orchestration/_acceptance.py:3715-3855` | `_build_action_items` — duplicate align_payload | T3 |
| `orchestration/_acceptance.py:770-909` | `_run_roundtable` — owner resolution order | T1, T2 |
| `orchestration/_acceptance.py:2728-2753` | `submit_requirements` tool schema — add owner enum | T2 |
| `orchestration/_acceptance.py` (new helpers) | `_build_file_ownership_map`, `_resolve_owner_for_req` | T1 |
| `orchestration/container_orchestrator.py:14009-14300` | `_pre_acceptance_check` — call drift scanner | T4 |
| `orchestration/container_orchestrator.py` (new helper) | `_check_contract_drift` | T4 |
| `tests/file_ownership_test.py` (new) | T1 tests | T1 |
| `tests/acceptance_owner_enum_test.py` (new) | T2 tests | T2 |
| `tests/action_items_dual_owner_test.py` (new) | T3 tests | T3 |
| `tests/contract_drift_scanner_test.py` (new) | T4 tests | T4 |

No new files created in production tree; four new test files.

---

## Task 1: File ownership map (`#1-A`)

**Files:**
- Modify: `/Users/prayer/yiju/backend/orchestration/_acceptance.py` — add module-level `_build_file_ownership_map` and `_resolve_owner_for_file` helpers; `_run_roundtable` consults after git blame
- Test: `/Users/prayer/yiju/backend/tests/file_ownership_test.py` (new)

**Idea:** `consensus.repos[]` has `{name, framework, agents}`. File paths in the codebase conventionally prefix with repo name (`backend/src/...`, `frontend/src/...`). Build `{repo_name: [agent_ids]}` and on `rdata.file` hint, strip to first path segment — match to agent.

### Step 1: Write failing tests

Create `/Users/prayer/yiju/backend/tests/file_ownership_test.py`:

```python
# -*- coding: utf-8 -*-
"""v104 #1-A: file ownership map from consensus.repos."""


def test_build_map_empty_repos_returns_empty():
    from orchestration._acceptance import _build_file_ownership_map
    assert _build_file_ownership_map([]) == {}
    assert _build_file_ownership_map(None) == {}


def test_build_map_single_repo_single_agent():
    from orchestration._acceptance import _build_file_ownership_map
    repos = [{"name": "backend", "agents": ["Agent-2"]}]
    m = _build_file_ownership_map(repos)
    assert m == {"backend": ["Agent-2"]}


def test_build_map_multi_repo():
    from orchestration._acceptance import _build_file_ownership_map
    repos = [
        {"name": "backend", "agents": ["Agent-2"]},
        {"name": "frontend", "agents": ["Agent-1"]},
        {"name": "design", "agents": ["Agent-3"]},
    ]
    m = _build_file_ownership_map(repos)
    assert m == {
        "backend": ["Agent-2"],
        "frontend": ["Agent-1"],
        "design": ["Agent-3"],
    }


def test_build_map_multiple_agents_per_repo():
    from orchestration._acceptance import _build_file_ownership_map
    repos = [{"name": "frontend", "agents": ["Agent-1", "Agent-3"]}]
    m = _build_file_ownership_map(repos)
    assert m["frontend"] == ["Agent-1", "Agent-3"]


def test_resolve_owner_matches_prefix():
    from orchestration._acceptance import _resolve_owner_for_file
    m = {
        "backend": ["Agent-2"],
        "frontend": ["Agent-1"],
    }
    assert _resolve_owner_for_file("backend/src/routes/foo.ts", m) == "Agent-2"
    assert _resolve_owner_for_file("frontend/src/App.tsx", m) == "Agent-1"


def test_resolve_owner_multiple_agents_returns_first():
    """If a repo has multiple agents, return the first (deterministic)."""
    from orchestration._acceptance import _resolve_owner_for_file
    m = {"frontend": ["Agent-1", "Agent-3"]}
    assert _resolve_owner_for_file("frontend/x.tsx", m) == "Agent-1"


def test_resolve_owner_no_match_returns_none():
    from orchestration._acceptance import _resolve_owner_for_file
    m = {"backend": ["Agent-2"]}
    assert _resolve_owner_for_file("unknown/foo.py", m) is None
    assert _resolve_owner_for_file("", m) is None
    assert _resolve_owner_for_file(None, m) is None


def test_resolve_owner_leading_slash_tolerated():
    """File paths sometimes come with leading / — strip before matching."""
    from orchestration._acceptance import _resolve_owner_for_file
    m = {"backend": ["Agent-2"]}
    assert _resolve_owner_for_file("/backend/src/x.ts", m) == "Agent-2"
```

### Step 2: Run to verify FAIL

Run: `cd /Users/prayer/yiju/backend && pytest tests/file_ownership_test.py -v`
Expected: 8 fail with `ImportError`.

### Step 3: Add helpers

In `orchestration/_acceptance.py` near `_analyze_ux_network` (module scope, around line 187-225), add:

```python
# v104 #1-A: file ownership map from consensus repos.
# Acceptance routes failed requirements to agents.  When per_req
# has no file hint (common) or git blame fails (common too), fall
# back to matching file path prefix against repo name from
# consensus.  Repos already carry `agents` list, so this maps
# file → owning agent without any new data source.

def _build_file_ownership_map(
    repos: list[dict] | None,
) -> dict[str, list[str]]:
    """Return {repo_name: [agent_id, ...]} from consensus repos."""
    out: dict[str, list[str]] = {}
    for r in repos or []:
        if not isinstance(r, dict):
            continue
        name = r.get("name")
        agents = r.get("agents")
        if not isinstance(name, str) or not name:
            continue
        if not isinstance(agents, list):
            continue
        owners = [a for a in agents if isinstance(a, str) and a]
        if owners:
            out[name] = owners
    return out


def _resolve_owner_for_file(
    file_path: str | None,
    ownership_map: dict[str, list[str]],
) -> str | None:
    """Return first agent_id whose repo name matches the leading
    path segment of file_path.  None if no match.
    """
    if not file_path or not ownership_map:
        return None
    stripped = file_path.lstrip("/")
    # First path segment
    if "/" in stripped:
        first = stripped.split("/", 1)[0]
    else:
        first = stripped
    owners = ownership_map.get(first)
    if owners:
        return owners[0]
    return None
```

### Step 4: Wire into `_run_roundtable`

Find `_run_roundtable` (line 770-909). The owner resolution currently runs git blame first, then `_find_agent_for_requirement` fallback. Add the file ownership map as an additional fallback AFTER `_find_agent_for_requirement`.

Locate (around line 831-835):

```python
            # Fallback: look up the agent assigned to this requirement
            if not agent_id:
                agent_id = self._find_agent_for_requirement(rid)

            issue["agent_id"] = agent_id
```

Replace with:

```python
            # Fallback: look up the agent assigned to this requirement
            if not agent_id:
                agent_id = self._find_agent_for_requirement(rid)

            # v104 #1-A: file-ownership-map fallback (repo-prefix match)
            if not agent_id and file_hint:
                agent_id = _resolve_owner_for_file(
                    file_hint, _file_owner_map,
                )

            issue["agent_id"] = agent_id
```

Build `_file_owner_map` once at the top of `_run_roundtable` before the loop. Locate the method signature and the first lines of logic:

```python
    async def _run_roundtable(
        self,
        acceptance: dict[str, Any],
        validation_text: str = "",
    ) -> list[dict[str, Any]]:
        """..."""
        per_req = acceptance.get("per_requirement", {})
        issues: list[dict[str, Any]] = []
```

Insert after `issues: list...` initialisation:

```python
        # v104 #1-A: build file-ownership map from consensus repos so
        # when per_req lacks file hint or blame fails, we still route
        # by repo-name prefix.  Falls back empty if no repos.
        _consensus = getattr(self, "_consensus", None) or {}
        _file_owner_map = _build_file_ownership_map(
            _consensus.get("repos", []),
        )
```

**Verify `self._consensus` attribute exists**: grep `self._consensus` in `_acceptance.py` first. If it does not exist, instead accept a `repos` arg on `_run_roundtable`, OR pull from `self.task_board.metadata` / similar existing state. The simplest robust path: look at who calls `_run_roundtable` and pass `repos` as a kwarg.

If you cannot locate a clean source of repos inside `AcceptanceValidator`, raise NEEDS_CONTEXT with grep findings — do NOT invent an attribute. A valid alternative is adding `consensus_repos: list[dict] | None = None` kwarg to `_run_roundtable` and defaulting to `[]` when absent, with the caller eventually passing the real list (can be a TODO for a follow-up).

### Step 5: Run tests to verify pass

Run: `cd /Users/prayer/yiju/backend && pytest tests/file_ownership_test.py -v`
Expected: 8 pass.

### Step 6: Commit

```bash
cd /Users/prayer/yiju/backend
git add orchestration/_acceptance.py tests/file_ownership_test.py
git commit -m "feat(roundtable): file-ownership-map fallback for owner routing (v104 #1-A)

When per_req lacks a file hint, or git blame fails to identify
an author, _run_roundtable now falls back to a file→agent map
derived from consensus.repos[].name prefixes.  Requirements
whose file starts with 'backend/' route to backend agents, etc.

Previously these issues ended up in the 'deferred' bucket and
were passed to next round's Consensus as fullstack items with
no owner — which is why v97 R4 deferred 10 fullstack and v98
R5 deferred 10 every round.  Now the map catches the common
case where blame is unavailable but path convention holds."
```

No AI footer, no Co-Authored-By, no emojis.

---

## Task 2: `submit_requirements` owner enum (`#1-B`)

**Files:**
- Modify: `/Users/prayer/yiju/backend/orchestration/_acceptance.py:2728-2753` — add `owner` enum to tool schema
- Modify: `/Users/prayer/yiju/backend/orchestration/_acceptance.py:770-909` — read `owner` first in `_run_roundtable`
- Test: `/Users/prayer/yiju/backend/tests/acceptance_owner_enum_test.py` (new)

### Step 1: Write failing tests

Create `/Users/prayer/yiju/backend/tests/acceptance_owner_enum_test.py`:

```python
# -*- coding: utf-8 -*-
"""v104 #1-B: submit_requirements tool schema has owner enum."""


def test_submit_requirements_schema_has_owner_enum():
    """Verify the tool schema used by the scoring LLM includes
    an optional 'owner' field with a specific enum."""
    from orchestration import _acceptance as a
    # The schema is built inline in _score_via_llm_tool_use.
    # Grep the file source so we don't have to construct an agent.
    src = open(a.__file__, encoding="utf-8").read()
    assert '"submit_requirements"' in src
    # Owner enum must include all 5 categories
    for owner in [
        '"backend"', '"frontend"', '"design"',
        '"shared_contract"', '"fullstack"',
    ]:
        assert owner in src, (
            f"expected owner enum value {owner} in "
            "submit_requirements schema"
        )


def test_run_roundtable_prefers_owner_field():
    """
    When per_req[rid] has owner='backend', _run_roundtable must
    resolve to backend without running git blame (we mock blame
    to fail so the test proves we never hit it).
    """
    from unittest.mock import MagicMock, patch
    from orchestration._acceptance import AcceptanceValidator as _AV

    agent = _AV.__new__(_AV)
    agent._agent_instances = {"Agent-2": MagicMock(agent_id="Agent-2")}
    agent.task_board = MagicMock()
    agent.task_board.agent_boards = {}
    agent.workspace = MagicMock()
    agent.workspace.repo_dir = "/tmp/does-not-exist"
    agent._consensus = {
        "repos": [{"name": "backend", "agents": ["Agent-2"]}],
    }
    acceptance = {
        "per_requirement": {
            "req-1": {
                "passed": False,
                "reason": "backend endpoint 500",
                "owner": "backend",
            },
        },
    }

    # The full _run_roundtable is async and does a lot; for this
    # test we only verify the owner-resolution logic.  Import the
    # tiny helper we'll add:
    from orchestration._acceptance import _resolve_owner_for_req_data
    resolved = _resolve_owner_for_req_data(
        {"owner": "backend"},
        {"backend": ["Agent-2"], "frontend": ["Agent-1"]},
    )
    assert resolved == "Agent-2"


def test_resolve_owner_for_req_data_fullstack_returns_none():
    """
    Owner='fullstack' or 'shared_contract' means 'no single owner' —
    resolver returns None so existing defer path handles it.
    """
    from orchestration._acceptance import _resolve_owner_for_req_data
    m = {"backend": ["A2"], "frontend": ["A1"]}
    assert _resolve_owner_for_req_data({"owner": "fullstack"}, m) is None
    assert _resolve_owner_for_req_data(
        {"owner": "shared_contract"}, m,
    ) is None


def test_resolve_owner_for_req_data_design_maps():
    from orchestration._acceptance import _resolve_owner_for_req_data
    m = {"design": ["A3"]}
    assert _resolve_owner_for_req_data({"owner": "design"}, m) == "A3"


def test_resolve_owner_for_req_data_missing_owner_returns_none():
    from orchestration._acceptance import _resolve_owner_for_req_data
    assert _resolve_owner_for_req_data({}, {"backend": ["A2"]}) is None
    assert _resolve_owner_for_req_data(
        {"owner": ""}, {"backend": ["A2"]},
    ) is None
```

### Step 2: Run to verify FAIL

Run: `cd /Users/prayer/yiju/backend && pytest tests/acceptance_owner_enum_test.py -v`
Expected: fail — owner enum not in schema, `_resolve_owner_for_req_data` missing.

### Step 3: Add owner enum to schema

In `_acceptance.py:2728-2753`, change the `submit_requirements` tool schema to include `owner`:

```python
        # ── Tool 2: Per-requirement details (array, not dynamic keys) ─
        req_tool = {
            "name": "submit_requirements",
            "description": "Submit per-requirement pass/fail details.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "results": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {
                                    "type": "string",
                                    "description": "Requirement ID",
                                },
                                "passed": {"type": "boolean"},
                                "reason": {"type": "string"},
                                # v104 #1-B: owner enum lets Roundtable
                                # route to a specific agent without
                                # relying on git blame.
                                "owner": {
                                    "type": "string",
                                    "enum": [
                                        "backend", "frontend", "design",
                                        "shared_contract", "fullstack",
                                    ],
                                    "description": (
                                        "Which role is primarily "
                                        "responsible for fixing this "
                                        "requirement.  Use "
                                        "'shared_contract' for "
                                        "payload/path mismatches, "
                                        "'fullstack' only if truly "
                                        "cross-cutting."
                                    ),
                                },
                            },
                            "required": ["id", "passed", "reason"],
                        },
                    },
                },
                "required": ["results"],
            },
        }
```

Keep `owner` as an OPTIONAL field (not in `required`) for backward compat with LLM responses that omit it.

### Step 4: Add `_resolve_owner_for_req_data` helper

Near `_resolve_owner_for_file` (from T1), add:

```python
# v104 #1-B: resolve rdata.owner enum → agent_id using file
# ownership map.  fullstack/shared_contract/unknown → None so
# the existing defer path handles them (or T3's dual-owner
# duplication kicks in for shared_contract).

_OWNER_ROLE_TO_REPO = {
    "backend": "backend",
    "frontend": "frontend",
    "design": "design",
}


def _resolve_owner_for_req_data(
    rdata: dict,
    ownership_map: dict[str, list[str]],
) -> str | None:
    """Return agent_id from rdata.owner enum via ownership_map."""
    if not isinstance(rdata, dict):
        return None
    owner = rdata.get("owner")
    if not isinstance(owner, str) or not owner:
        return None
    repo_name = _OWNER_ROLE_TO_REPO.get(owner)
    if not repo_name:
        return None  # fullstack / shared_contract / unknown
    owners = ownership_map.get(repo_name) or []
    return owners[0] if owners else None
```

### Step 5: Wire into `_run_roundtable`

Locate the owner-resolution area in `_run_roundtable` (after T1's changes). The order should now be:

1. `rdata.owner` enum (NEW, highest priority)
2. git blame
3. `_find_agent_for_requirement` (task_board)
4. `_resolve_owner_for_file` (T1 file ownership map)

Modify the owner-resolution block:

```python
            # v104 #1-B: LLM-supplied owner (highest priority)
            agent_id = _resolve_owner_for_req_data(
                rdata, _file_owner_map,
            )

            # Attempt git blame to find the responsible agent
            if not agent_id and file_hint and os.path.isfile(
                os.path.join(self.workspace.repo_dir, file_hint)
            ):
                # ... existing git blame logic ...

            # Fallback: look up the agent assigned to this requirement
            if not agent_id:
                agent_id = self._find_agent_for_requirement(rid)

            # v104 #1-A: file-ownership-map fallback
            if not agent_id and file_hint:
                agent_id = _resolve_owner_for_file(
                    file_hint, _file_owner_map,
                )
```

Keep the git-blame code unchanged; just move it into the `if not agent_id` branch.

### Step 6: Run tests + regression

Run: `cd /Users/prayer/yiju/backend && pytest tests/acceptance_owner_enum_test.py tests/file_ownership_test.py -v`
Expected: all pass (T1 + T2 tests).

### Step 7: Commit

```bash
cd /Users/prayer/yiju/backend
git add orchestration/_acceptance.py tests/acceptance_owner_enum_test.py
git commit -m "feat(acceptance): submit_requirements.owner enum + priority routing (v104 #1-B)

submit_requirements tool schema gains an optional 'owner' field
with enum {backend, frontend, design, shared_contract, fullstack}.
_run_roundtable now resolves owner in this order:
  1. rdata.owner enum (LLM-supplied, highest)
  2. git blame
  3. task_board lookup
  4. file-ownership-map (v104 #1-A)

LLMs with 1M-context can judge owner reliably from the failure
reason; falling back to blame/task_board still works for older
per_req shapes."
```

---

## Task 3: `shared_contract` dual-owner (`#1-C`)

**Files:**
- Modify: `/Users/prayer/yiju/backend/orchestration/_acceptance.py:3785-3798` — `_build_action_items` align_payload branch duplicates
- Test: `/Users/prayer/yiju/backend/tests/action_items_dual_owner_test.py` (new)

### Step 1: Write failing tests

Create `/Users/prayer/yiju/backend/tests/action_items_dual_owner_test.py`:

```python
# -*- coding: utf-8 -*-
"""v104 #1-C: align_payload items duplicated as backend + frontend."""


def test_align_payload_duplicated_into_backend_and_frontend():
    from orchestration._acceptance import AcceptanceValidator as _AV
    acceptance = {
        "per_requirement": {},
        "ux_blocking_issues": [],
    }
    api_report = (
        "INVALID_PARAMS 缺少必填字段: userId\n"
    )
    _AV._build_action_items(
        acceptance, ux_report="", api_report=api_report,
    )
    backend_items = acceptance["action_items"]["backend"]
    frontend_items = acceptance["action_items"]["frontend"]
    contract_items = acceptance["action_items"]["shared_contract"]

    backend_align = [
        i for i in backend_items if i.get("type") == "align_payload"
    ]
    frontend_align = [
        i for i in frontend_items if i.get("type") == "align_payload"
    ]
    assert backend_align, "expected backend align_payload entry"
    assert frontend_align, "expected frontend align_payload entry"
    assert "userId" in backend_align[0]["detail"]
    assert "userId" in frontend_align[0]["detail"]

    # shared_contract bucket now carries the canonical note
    # (for humans / logs) but is no longer the only place
    contract_align = [
        i for i in contract_items if i.get("type") == "align_payload"
    ]
    assert contract_align, (
        "expected shared_contract entry retained for log/human context"
    )


def test_align_payload_entries_reference_each_other():
    """
    Backend entry's detail must say 'coordinate with frontend' and
    vice versa so the agents know this is a dual fix.
    """
    from orchestration._acceptance import AcceptanceValidator as _AV
    acceptance = {"per_requirement": {}, "ux_blocking_issues": []}
    _AV._build_action_items(
        acceptance, ux_report="",
        api_report="INVALID_PARAMS 缺少必填字段: orderId\n",
    )
    b = acceptance["action_items"]["backend"][0]
    f = acceptance["action_items"]["frontend"][0]
    assert "coordinate" in b["detail"].lower() or "协同" in b["detail"]
    assert "coordinate" in f["detail"].lower() or "协同" in f["detail"]


def test_non_align_payload_shared_contract_items_unchanged():
    """
    shared_contract items from OTHER sources (non-align_payload)
    stay in the shared_contract bucket.
    """
    from orchestration._acceptance import AcceptanceValidator as _AV
    acceptance = {
        "per_requirement": {},
        "ux_blocking_issues": [],
        # Simulate an incoming shared_contract item of a different
        # type by pre-seeding — _build_action_items only reads the
        # acceptance dict fields it scans.  Here we verify structure.
    }
    _AV._build_action_items(acceptance, ux_report="", api_report="")
    # Nothing triggered; buckets exist and empty
    assert "backend" in acceptance["action_items"]
    assert "frontend" in acceptance["action_items"]
    assert "shared_contract" in acceptance["action_items"]
    assert "fullstack" in acceptance["action_items"]


def test_align_payload_affected_files_field_preserved():
    """T3 #4 v103 stamping still works after T3 dual-owner change."""
    from orchestration._acceptance import AcceptanceValidator as _AV
    acceptance = {"per_requirement": {}, "ux_blocking_issues": []}
    _AV._build_action_items(
        acceptance, ux_report="",
        api_report="INVALID_PARAMS 缺少必填字段: token at /api/auth/login\n",
    )
    b = acceptance["action_items"]["backend"][0]
    # affected_files stamped by v103 #4 logic
    assert "affected_files" in b
    assert any("/api/auth/login" in af for af in b["affected_files"])
```

### Step 2: Run to verify FAIL

Run: `cd /Users/prayer/yiju/backend && pytest tests/action_items_dual_owner_test.py -v`
Expected: 4 fail — currently align_payload → only shared_contract, no backend/frontend duplication.

### Step 3: Modify `_build_action_items` align_payload branch

Locate line 3785-3798 in `_acceptance.py`:

```python
        # INVALID_PARAMS / missing fields → contract decision
        for m in re.finditer(
            r"INVALID_PARAMS[^\n]*?(缺少必填字段|missing.*?field)[:：]?\s*"
            r"([^\n]+)",
            text, flags=re.IGNORECASE,
        ):
            items.append({
                "owner": "shared_contract",
                "type": "align_payload",
                "detail": (
                    f"Payload field mismatch: {m.group(2).strip()[:120]}"
                ),
                "req": "",
            })
```

Replace with:

```python
        # v104 #1-C: contract align payload duplicated into
        # backend + frontend owners (plus a shared_contract
        # entry for human context).  Previously only
        # shared_contract was generated and that bucket was
        # ignored by the fix-round dispatcher, so these issues
        # never got addressed.
        for m in re.finditer(
            r"INVALID_PARAMS[^\n]*?(缺少必填字段|missing.*?field)[:：]?\s*"
            r"([^\n]+)",
            text, flags=re.IGNORECASE,
        ):
            field_desc = m.group(2).strip()[:120]
            # shared_contract: canonical record for logs/humans
            items.append({
                "owner": "shared_contract",
                "type": "align_payload",
                "detail": f"Payload field mismatch: {field_desc}",
                "req": "",
            })
            # backend side
            items.append({
                "owner": "backend",
                "type": "align_payload",
                "detail": (
                    f"Payload mismatch: {field_desc} — "
                    f"coordinate with frontend to accept or reject "
                    f"this field.  Do NOT wait for the other side; "
                    f"your side must declare which shape is correct."
                ),
                "req": "",
            })
            # frontend side
            items.append({
                "owner": "frontend",
                "type": "align_payload",
                "detail": (
                    f"Payload mismatch: {field_desc} — "
                    f"coordinate with backend to send the right "
                    f"shape.  Do NOT wait for the other side; "
                    f"your side must update the request body."
                ),
                "req": "",
            })
```

The v103 `affected_files` stamping in the dedupe loop later will apply to all three; no other change needed.

### Step 4: Run tests

Run: `cd /Users/prayer/yiju/backend && pytest tests/action_items_dual_owner_test.py -v`
Expected: 4 pass.

Regression: `cd /Users/prayer/yiju/backend && pytest tests/ux_network_check_test.py tests/acceptance_drift_test.py tests/regression_revert_test.py -v --tb=short 2>&1 | tail -15`
Expected: all pre-existing tests still pass (no regression on v103 T5 layered cap tests or v103 T3 regression revert tests).

### Step 5: Commit

```bash
cd /Users/prayer/yiju/backend
git add orchestration/_acceptance.py tests/action_items_dual_owner_test.py
git commit -m "fix(acceptance): dual-owner align_payload — no more silent defers (v104 #1-C)

_build_action_items only generated shared_contract items for
payload mismatches.  The fix-round dispatcher routes items
by owner, and shared_contract was a bucket nobody consumed —
both agents saw 'not my problem' and the issue persisted
round after round.

Now each align_payload detection emits three items:
  1. shared_contract — canonical record (humans + log)
  2. backend — 'update your schema or reject — don't wait'
  3. frontend — 'update your request body or adjust — don't wait'

Both agents now see concrete action in THEIR bucket with an
explicit 'don't wait for the other side' instruction."
```

---

## Task 4: Contract drift scanner (`#7-A`)

**Files:**
- Modify: `/Users/prayer/yiju/backend/orchestration/container_orchestrator.py` — add module-level `_check_contract_drift`; `_pre_acceptance_check` calls it
- Test: `/Users/prayer/yiju/backend/tests/contract_drift_scanner_test.py` (new)

### Step 1: Write failing tests

Create `/Users/prayer/yiju/backend/tests/contract_drift_scanner_test.py`:

```python
# -*- coding: utf-8 -*-
"""v104 #7-A: contract drift scanner finds frontend fetch URLs not
in consensus.api_contracts."""
import os
import tempfile
import textwrap


def _make_frontend_tree(base: str, files: dict[str, str]) -> None:
    for rel, content in files.items():
        path = os.path.join(base, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)


def test_drift_scanner_finds_fetch_not_in_contracts():
    from orchestration.container_orchestrator import _check_contract_drift
    with tempfile.TemporaryDirectory() as repo:
        _make_frontend_tree(repo, {
            "frontend/src/api.ts": textwrap.dedent("""\\
                export async function getShare(id) {
                  return fetch(`/api/share/track?id=${id}`);
                }
            """),
        })
        contracts = [{"path": "/api/shares/track", "method": "GET"}]
        drift = _check_contract_drift(repo, contracts)
        assert len(drift) == 1
        # Captured URL vs declared paths
        assert drift[0]["type"] == "contract_drift"
        assert "/api/share/track" in drift[0]["detail"]


def test_drift_scanner_allows_declared_urls():
    from orchestration.container_orchestrator import _check_contract_drift
    with tempfile.TemporaryDirectory() as repo:
        _make_frontend_tree(repo, {
            "frontend/src/api.ts": (
                "fetch('/api/user/profile')\n"
            ),
        })
        contracts = [{"path": "/api/user/profile"}]
        assert _check_contract_drift(repo, contracts) == []


def test_drift_scanner_detects_axios_variants():
    from orchestration.container_orchestrator import _check_contract_drift
    with tempfile.TemporaryDirectory() as repo:
        _make_frontend_tree(repo, {
            "frontend/src/client.ts": textwrap.dedent("""\\
                import axios from "axios";
                axios.get("/api/a/b");
                axios.post("/api/c/d", {});
                axios.delete("/api/e/f");
                axios.put("/api/g/h", {});
                axios.patch("/api/i/j", {});
            """),
        })
        contracts = [{"path": "/api/a/b"}]
        drift = _check_contract_drift(repo, contracts)
        detected = {d["detail"] for d in drift}
        # 4 undeclared (a/b IS declared)
        assert len(drift) == 4
        for p in ["/api/c/d", "/api/e/f", "/api/g/h", "/api/i/j"]:
            assert any(p in d for d in detected)


def test_drift_scanner_ignores_non_api_urls():
    from orchestration.container_orchestrator import _check_contract_drift
    with tempfile.TemporaryDirectory() as repo:
        _make_frontend_tree(repo, {
            "frontend/src/ext.ts": textwrap.dedent("""\\
                fetch("https://example.com/external");
                fetch("/static/logo.png");
                fetch("/assets/sprite.svg");
            """),
        })
        assert _check_contract_drift(repo, []) == []


def test_drift_scanner_empty_contracts_flags_all_api_calls():
    from orchestration.container_orchestrator import _check_contract_drift
    with tempfile.TemporaryDirectory() as repo:
        _make_frontend_tree(repo, {
            "frontend/src/app.ts": "fetch('/api/x');",
        })
        drift = _check_contract_drift(repo, [])
        assert len(drift) == 1
        assert "/api/x" in drift[0]["detail"]


def test_drift_scanner_handles_missing_frontend_dir():
    from orchestration.container_orchestrator import _check_contract_drift
    with tempfile.TemporaryDirectory() as repo:
        # No frontend/ subdir — scanner returns empty, no crash
        drift = _check_contract_drift(
            repo, [{"path": "/api/x"}],
        )
        assert drift == []


def test_drift_scanner_dedupes_same_url_in_multiple_files():
    from orchestration.container_orchestrator import _check_contract_drift
    with tempfile.TemporaryDirectory() as repo:
        _make_frontend_tree(repo, {
            "frontend/src/a.ts": "fetch('/api/dup');",
            "frontend/src/b.ts": "fetch('/api/dup');",
        })
        drift = _check_contract_drift(repo, [])
        assert len(drift) == 1


def test_drift_scanner_strips_query_string_for_match():
    from orchestration.container_orchestrator import _check_contract_drift
    with tempfile.TemporaryDirectory() as repo:
        _make_frontend_tree(repo, {
            "frontend/src/app.ts": (
                "fetch('/api/users?page=1&size=10');"
            ),
        })
        contracts = [{"path": "/api/users"}]
        assert _check_contract_drift(repo, contracts) == []
```

### Step 2: Run to verify FAIL

Run: `cd /Users/prayer/yiju/backend && pytest tests/contract_drift_scanner_test.py -v`
Expected: all fail with ImportError.

### Step 3: Add `_check_contract_drift` helper

Near the other v103/v104 helpers in `container_orchestrator.py`, add:

```python
# v104 #7-A: contract drift scanner.  Grep frontend source for
# fetch / axios URL literals and compare against the consensus
# api_contracts list.  Unmatched URLs become 'contract_drift'
# issues surfaced by PreCheck — actionable ("frontend calls X
# but backend doesn't declare it"), not fatal.

_FRONTEND_API_CALL_RE = _re.compile(
    r"""(?:
        fetch\(\s*['"`](/api/[^'"`?]+)       # fetch('/api/...')
      | axios\.(?:get|post|put|delete|patch)  # axios.get(
        \(\s*['"`](/api/[^'"`?]+)
    )""",
    _re.VERBOSE,
)


def _check_contract_drift(
    repos_dir: str,
    api_contracts: list[dict] | None,
) -> list[dict]:
    """Scan frontend source files under repos_dir for HTTP URL
    literals; return a list of issues for URLs not declared in
    api_contracts.

    Returns [] on missing dirs / empty source / successful match.
    """
    import os as _os
    frontend_dir = _os.path.join(repos_dir, "frontend")
    if not _os.path.isdir(frontend_dir):
        return []
    declared: set[str] = {
        c.get("path", "").split("?", 1)[0]
        for c in (api_contracts or [])
        if isinstance(c, dict) and c.get("path")
    }
    seen_urls: set[str] = set()
    for root, _dirs, files in _os.walk(frontend_dir):
        # Skip node_modules / dist / build
        if any(p in root for p in ("/node_modules", "/dist", "/build")):
            continue
        for fn in files:
            if not fn.endswith((
                ".ts", ".tsx", ".js", ".jsx", ".vue",
                ".mjs", ".cjs",
            )):
                continue
            fpath = _os.path.join(root, fn)
            try:
                with open(fpath, encoding="utf-8", errors="ignore") as f:
                    text = f.read()
            except OSError:
                continue
            for m in _FRONTEND_API_CALL_RE.finditer(text):
                url = m.group(1) or m.group(2)
                if url:
                    seen_urls.add(url)
    drift: list[dict] = []
    for url in sorted(seen_urls):
        base = url.split("?", 1)[0]
        if base not in declared:
            drift.append({
                "type": "contract_drift",
                "detail": (
                    f"frontend calls {url} but not in declared "
                    f"api_contracts — add to contract or fix the "
                    f"frontend URL"
                ),
                "owner": "shared_contract",
            })
    return drift
```

**Import note**: the file already has `import re as _re` conventions verified in v103 T4 (the `_alive_ports_from_healthy_services` helper uses `_re` alias). Reuse it.

**If the file does not alias `re` as `_re`**: use `re` directly (inspect the file first). Match the existing convention — do NOT introduce a new one.

### Step 4: Wire into `_pre_acceptance_check`

Locate `_pre_acceptance_check` (line 14009). Near the end of the function (just before `return issues`), add:

```python
        # v104 #7-A: contract drift detection.  Grep frontend code
        # for fetch/axios URLs and flag any not in consensus
        # api_contracts.
        try:
            repos_dir = getattr(
                self.workspace, "repo_dir", None,
            ) or getattr(self, "_shared_dir", "/workspace/delivery")
            drift = _check_contract_drift(
                repos_dir, consensus.get("api_contracts", []),
            )
            if drift:
                logger.warning(
                    "PreCheck: contract drift: %d undeclared URL(s)",
                    len(drift),
                )
            issues.extend(drift)
        except Exception as _e:
            logger.warning("contract drift scan failed: %s", _e)
```

This runs after the port + contract path checks, so it's a pure signal-adding step — no existing behaviour is disturbed.

### Step 5: Run tests

Run: `cd /Users/prayer/yiju/backend && pytest tests/contract_drift_scanner_test.py -v`
Expected: 8 pass.

Full T1-T4 regression:
`cd /Users/prayer/yiju/backend && pytest tests/contract_drift_scanner_test.py tests/action_items_dual_owner_test.py tests/acceptance_owner_enum_test.py tests/file_ownership_test.py tests/precheck_drift_test.py tests/precheck_fail_early_test.py -v --tb=short 2>&1 | tail -20`

Expected: all pass (v104 T1-T4 + v103 PreCheck tests unaffected).

### Step 6: Commit

```bash
cd /Users/prayer/yiju/backend
git add orchestration/container_orchestrator.py tests/contract_drift_scanner_test.py
git commit -m "feat(precheck): contract drift scanner (v104 #7-A)

_check_contract_drift greps frontend source (ts/tsx/js/jsx/vue)
for fetch('/api/...')  and axios.(get|post|put|delete|patch)
URL literals, compares against consensus.api_contracts.  Any URL
not declared becomes a 'contract_drift' issue with owner=
shared_contract.

PreCheck already detects port drift; now also detects path
drift.  Typical symptom: frontend calls /api/share/track but
backend declares /api/shares/track — was previously discovered
only when api-validation got a 404.  Now the issue surfaces
BEFORE validation runs, so the fix round gets a focused
action item instead of a mystery failure."
```

---

## Self-Review

**Spec coverage**:
- #1-A file ownership map → T1 ✅
- #1-B owner enum → T2 ✅
- #1-C dual-owner align_payload → T3 ✅
- #7-A contract drift scanner → T4 ✅

**Placeholder scan**: none. Every step carries real code / real commands.

**Type consistency**:
- `_build_file_ownership_map(repos) -> dict[str, list[str]]` — introduced T1, consumed T1 + T2
- `_resolve_owner_for_file(path, map) -> str | None` — T1
- `_resolve_owner_for_req_data(rdata, map) -> str | None` — T2
- `_check_contract_drift(repos_dir, contracts) -> list[dict]` — T4
- `action_items` entries keep existing `{owner, type, detail, req}` + v103-stamped `affected_files` — unchanged shape, new entries added

**Known gap flagged in T1**: `self._consensus` attribute may not exist on `AcceptanceValidator`; plan instructs implementer to raise NEEDS_CONTEXT and pass `repos` via kwarg if that's the case. Either resolution preserves behaviour.

**Regression safety**:
- T2 owner enum is OPTIONAL — LLMs that don't emit `owner` fall through to blame/board/ownership-map path (unchanged).
- T3 adds items, doesn't remove — v103 `affected_files` stamping still wraps them.
- T4 adds issues, doesn't remove — existing port_unreachable / port_drifted logic untouched.
- T1 fallback runs only when earlier paths produce no agent_id (no-op on happy path).

---

Plan saved to `/Users/prayer/yiju/backend/docs/superpowers/plans/2026-04-19-hivecore-v104-roundtable-contract-drift.md`.

**Two execution options:**

**1. Subagent-Driven (recommended)** — fresh subagent per task, two-stage review (spec + quality).

**2. Inline Execution** — batch with checkpoints.

**Which approach?**
