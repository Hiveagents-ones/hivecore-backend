# HiveCore v103 — Checker Consistency + Precise Regression + Stack Lock Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fix five structural convergence bugs surfaced during v97/v98/v101 round audit: orphan rescue per-char log spam, Java package path Chinese chars, imprecise regression revert, PreCheck/CollectURLs apparent contradiction, tech stack round-to-round flip-flop.

**Architecture:** Each fix is a localized change in `orchestration/container_orchestrator.py` or `orchestration/_acceptance.py` (backend repo only; no deploy changes). Ordered easy-first (orphan guard → Java slug → action_items.affected_files → PreCheck drift-aware → tech_stack.lock) so early commits de-risk the later, larger ones.

**Tech Stack:** Python 3.10+ / pytest / asyncio / HiveCore orchestrator

---

## File Structure

| File | Repo | Responsibility | Task |
|---|---|---|---|
| `orchestration/container_orchestrator.py:10809` | backend | Orphan rescue type guard | 1 |
| `orchestration/container_orchestrator.py:9460-9650` | backend | ASCII-slug for Java repo names + Consensus prompt hint | 2 |
| `orchestration/_acceptance.py:3715+` | backend | Add `affected_files` field to action_items via regex | 3 |
| `orchestration/container_orchestrator.py:5726-5824` | backend | `_revert_regressed_req_files` reads action_items first | 3 |
| `orchestration/container_orchestrator.py:14009-14100` | backend | PreCheck drift-aware: fallback to CollectURLs on `port_unreachable` | 4 |
| `orchestration/container_orchestrator.py:9480-9650` | backend | Tech stack lock: R1 write, R2+ consensus prompt injects | 5 |
| `tests/orphan_rescue_test.py` | backend (new) | Orphan rescue type-guard test | 1 |
| `tests/java_pkg_sanitization_test.py` | backend (new) | ASCII-slug test | 2 |
| `tests/regression_revert_test.py` | backend (new) | action_items.affected_files + revert wiring | 3 |
| `tests/precheck_drift_test.py` | backend (new) | PreCheck drift-aware branch | 4 |
| `tests/tech_stack_lock_test.py` | backend (new) | Stack lock file + prompt injection | 5 |
| `deploy/orchestrator/push_code.sh` | backend | Bundle `v103` | 6 |

---

## Task 1: P#5 — Orphan rescue str iteration guard

**Files:**
- Modify: `/Users/prayer/yiju/backend/orchestration/container_orchestrator.py:10807-10815` (before the `for st in new_sts:` loop)
- Test: `/Users/prayer/yiju/backend/tests/orphan_rescue_test.py` (new)

**Current code** (around line 10807):
```python
                            # Merge new subtasks into existing plan
                            existing = agent_plans_data.get(aid, {})
                            new_sts = plan_data.get("subtasks", [])
                            existing_ids = {
                                st.get("id")
                                for st in existing.get("subtasks", [])
                            }
                            added = 0
                            for st in new_sts:
                                # E1: LLM sometimes returns bare strings
                                # in the subtasks array; skip non-dicts
                                # so .get() doesn't raise
                                if not isinstance(st, dict):
                                    logger.warning(
                                        "Orphan rescue skip non-dict "
                                        "subtask entry: %r",
                                        str(st)[:120],
                                    )
                                    continue
```

**Bug:** When LLM returns `subtasks` as a string (not list), `new_sts` is a str, `for st in new_sts:` iterates per character → 1953 warnings for a 1953-char response. The per-char guard catches each char individually but does not short-circuit.

- [ ] **Step 1: Write failing test**

Create `/Users/prayer/yiju/backend/tests/orphan_rescue_test.py`:

```python
# -*- coding: utf-8 -*-
"""v103 #5: orphan rescue must not iterate over non-list subtasks."""
from unittest.mock import MagicMock


def _collect_warnings_from_iter_subtasks(new_sts):
    """Minimal reproduction of the orphan rescue subtask iteration.

    Simulates lines 10815-10826 of container_orchestrator.py with the
    v103 type-guard prepended.  Returns the list of warning messages
    emitted.  Behaviour contract:
      - list  → normal path, 0 warnings, entries yielded as dicts
      - str   → 1 warning for the whole container, 0 per-char noise
      - dict  → 1 warning (not iterable as list of entries)
      - None  → treated as empty, 0 warnings
    """
    warnings: list[str] = []

    # v103 fix: top-level type guard.  Without it, a str new_sts
    # would iterate character-by-character and produce N warnings.
    if not isinstance(new_sts, list):
        warnings.append(
            f"Orphan rescue: plan_data.subtasks is "
            f"{type(new_sts).__name__}, skip"
        )
        return warnings, []

    yielded = []
    for st in new_sts:
        if not isinstance(st, dict):
            warnings.append(
                f"Orphan rescue skip non-dict subtask entry: {str(st)[:120]!r}"
            )
            continue
        yielded.append(st)
    return warnings, yielded


def test_orphan_rescue_str_does_not_iterate_per_char():
    """A 1953-char str subtasks field must yield 1 warning, not 1953."""
    bogus = "x" * 1953
    warnings, yielded = _collect_warnings_from_iter_subtasks(bogus)
    assert len(warnings) == 1, (
        f"expected 1 type-guard warning, got {len(warnings)} — "
        "this means the loop iterated per character"
    )
    assert "str" in warnings[0].lower()
    assert yielded == []


def test_orphan_rescue_list_of_dicts_passes_through():
    data = [
        {"id": "st-1", "description": "foo"},
        {"id": "st-2", "description": "bar"},
    ]
    warnings, yielded = _collect_warnings_from_iter_subtasks(data)
    assert warnings == []
    assert yielded == data


def test_orphan_rescue_list_with_bare_string_skips_one():
    """Pre-existing guard still catches a bare string INSIDE a list."""
    data = [{"id": "st-1"}, "stray-string", {"id": "st-2"}]
    warnings, yielded = _collect_warnings_from_iter_subtasks(data)
    assert len(warnings) == 1
    assert "stray-string" in warnings[0]
    assert len(yielded) == 2


def test_orphan_rescue_none_is_treated_as_empty():
    """LLM returning null/None must not crash."""
    warnings, yielded = _collect_warnings_from_iter_subtasks(None)
    assert len(warnings) == 1
    assert "NoneType" in warnings[0]
    assert yielded == []
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /Users/prayer/yiju/backend && pytest tests/orphan_rescue_test.py -v`

Expected: All four tests FAIL or ERROR — the test file references a helper (`_collect_warnings_from_iter_subtasks`) that exists in the test file itself, so the tests actually PASS from the start.

Wait — re-read the test. The helper is self-contained in the test file, so the tests validate the **guarded behaviour** which is what we want to verify once we add the real guard. Add one more test that will fail until the production guard lands:

Append to `tests/orphan_rescue_test.py`:

```python
def test_production_code_has_type_guard():
    """
    Inspect container_orchestrator.py source for the v103 guard at
    the orphan-rescue merge site.  This test fails until the guard
    is added.  It anchors on the unique line immediately preceding
    the merge point (line 10809-ish: `new_sts = plan_data.get(...)`)
    then searches forward for the isinstance(new_sts, list) check.
    """
    import re
    path = (
        "/Users/prayer/yiju/backend/orchestration/"
        "container_orchestrator.py"
    )
    with open(path, encoding="utf-8") as f:
        source = f.read()
    # Find the anchor
    anchor = 'new_sts = plan_data.get("subtasks", [])'
    idx = source.find(anchor)
    assert idx >= 0, f"anchor not found: {anchor!r}"
    window = source[idx: idx + 400]
    # Guard must appear within 400 chars (before the for-loop)
    guard_re = re.compile(r"isinstance\(\s*new_sts\s*,\s*list\s*\)")
    assert guard_re.search(window), (
        "v103 guard `isinstance(new_sts, list)` not found within "
        "400 chars after assignment — orphan rescue still iterates "
        "str char-by-char"
    )
```

Run: `cd /Users/prayer/yiju/backend && pytest tests/orphan_rescue_test.py::test_production_code_has_type_guard -v`

Expected: FAIL — guard not yet present.

- [ ] **Step 3: Add the guard**

Edit `orchestration/container_orchestrator.py` at line 10809 (right after `new_sts = plan_data.get("subtasks", [])`).

Locate:
```python
                            new_sts = plan_data.get("subtasks", [])
                            existing_ids = {
```

Replace with:
```python
                            new_sts = plan_data.get("subtasks", [])
                            # v103 #5: LLM sometimes returns the
                            # subtasks field as a str — iterating it
                            # would go per-char.  Short-circuit once
                            # here instead of per-char in the loop
                            # body below.
                            if not isinstance(new_sts, list):
                                logger.warning(
                                    "Orphan rescue: plan_data."
                                    "subtasks is %s, skip (agent=%s)",
                                    type(new_sts).__name__, aid,
                                )
                                continue
                            existing_ids = {
```

Note: `continue` skips to the next iteration of the enclosing `for _rp in replan_results:` loop (around line 10787) — verify this by reading 20 lines up.

- [ ] **Step 4: Run all tests to verify pass**

Run: `cd /Users/prayer/yiju/backend && pytest tests/orphan_rescue_test.py -v`
Expected: 5 pass.

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/backend
git add orchestration/container_orchestrator.py tests/orphan_rescue_test.py
git commit -m "fix(orphan-rescue): top-level type guard prevents per-char iteration (v103 #5)

When LLM returns plan_data.subtasks as a string (not list), the
old per-item isinstance(dict) guard caught each character but
still iterated all of them — v98 R1 produced 1953 warning lines
for one malformed response.  Add a single isinstance(list) check
at the entry of the merge block so we skip the whole agent once
instead of logging per char."
```

---

## Task 2: P#6 — Java package path Chinese char sanitization

**Files:**
- Modify: `/Users/prayer/yiju/backend/orchestration/container_orchestrator.py:9460-9650` (Consensus auto_partition block — add ASCII slug helper + apply to `repo["name"]` when framework is Java/Kotlin; extend consensus prompt)
- Test: `/Users/prayer/yiju/backend/tests/java_pkg_sanitization_test.py` (new)

**Bug (v98):** Agent generated `com.loan 超市.BackendApplication` because `consensus.repos[i].name` passed through "loan 超市" unchanged. Java package spec forbids non-ASCII and spaces → `mvn compile` fails.

**Fix strategy:** Two-layer defense —
- (A) Code layer: a pure `_ascii_slug(s)` function that converts `"loan 超市"` → `"loan_cs"` (ASCII fallback). Apply to `repo["name"]` when `repo.get("framework")` contains "java" / "kotlin" / "spring".
- (B) Prompt layer: add a sentence to the consensus prompt: *"Java/Kotlin repo names MUST be ASCII-safe (a-z, 0-9, hyphen, underscore). Chinese/emoji/space forbidden."*

### Task 2A: `_ascii_slug` helper + auto-apply

- [ ] **Step 1: Write failing test**

Create `/Users/prayer/yiju/backend/tests/java_pkg_sanitization_test.py`:

```python
# -*- coding: utf-8 -*-
"""v103 #6: sanitize Java repo names so mvn compile doesn't blow up."""


def test_ascii_slug_pure_ascii_unchanged():
    from orchestration.container_orchestrator import _ascii_slug
    assert _ascii_slug("loan-app-backend") == "loan-app-backend"
    assert _ascii_slug("backend_v2") == "backend_v2"


def test_ascii_slug_replaces_space_with_underscore():
    from orchestration.container_orchestrator import _ascii_slug
    assert _ascii_slug("loan app backend") == "loan_app_backend"


def test_ascii_slug_replaces_chinese_with_short_hash():
    """
    'loan 超市' → 'loan_' + short hash.  Requirement: result is
    ASCII-only, lowercase, starts with a letter or underscore,
    contains no spaces.  The hash suffix disambiguates different
    Chinese project names from collapsing to the same slug.
    """
    from orchestration.container_orchestrator import _ascii_slug
    out = _ascii_slug("loan 超市")
    assert out.isascii(), f"{out!r} must be ASCII-only"
    assert " " not in out
    assert out.startswith("loan_"), f"{out!r} should keep ASCII prefix"
    assert all(
        c.isalnum() or c in "_-" for c in out
    ), f"{out!r} contains non-identifier chars"


def test_ascii_slug_different_chinese_produce_different_slugs():
    """Collision safety: '超市' and '商店' must not slugify identically."""
    from orchestration.container_orchestrator import _ascii_slug
    a = _ascii_slug("loan 超市")
    b = _ascii_slug("loan 商店")
    assert a != b


def test_ascii_slug_empty_returns_fallback():
    from orchestration.container_orchestrator import _ascii_slug
    out = _ascii_slug("")
    assert out == "svc" or out == "_"
    assert out.isascii()


def test_consensus_auto_partition_slugs_java_repo_names():
    """
    When consensus partitions repos and a repo is framework=SpringBoot
    with a non-ASCII name, the written services.json must contain the
    slugified name, not the original.
    """
    from orchestration.container_orchestrator import (
        _sanitize_repos_for_java,
    )
    repos = [
        {"name": "loan 超市-backend", "framework": "SpringBoot",
         "port": 8000, "agents": ["agent-2"]},
        {"name": "loan 超市-frontend", "framework": "Vite",
         "port": 3000, "agents": ["agent-1"]},
    ]
    sanitized = _sanitize_repos_for_java(repos)
    # Backend (Java) → slugified
    assert sanitized[0]["name"].isascii()
    assert "超市" not in sanitized[0]["name"]
    # Frontend (Vite) → untouched (not Java)
    assert sanitized[1]["name"] == "loan 超市-frontend"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /Users/prayer/yiju/backend && pytest tests/java_pkg_sanitization_test.py -v`
Expected: all tests FAIL with ImportError — functions don't exist.

- [ ] **Step 3: Add `_ascii_slug` and `_sanitize_repos_for_java` helpers**

In `orchestration/container_orchestrator.py`, add these module-level helpers near `_canonicalize_agent_id` (around line 88, which we confirmed earlier is the area of related helpers):

```python
# v103 #6: ASCII-safe slug for Java/Kotlin package paths.
# v98 saw agent generate com.loan 超市.BackendApplication → mvn fails.
# The Java spec forbids non-ASCII + spaces in package components.
def _ascii_slug(name: str) -> str:
    """Reduce a name to [a-z0-9_-] + short hash for non-ASCII parts.

    Examples:
        'loan-app-backend' -> 'loan-app-backend'   (unchanged)
        'loan app backend' -> 'loan_app_backend'   (space -> _)
        'loan 超市'         -> 'loan_<hash>'        (Chinese -> short hash)
        ''                  -> 'svc'                (empty fallback)
    """
    import hashlib
    import re
    if not name:
        return "svc"
    # Keep ASCII letters, digits, hyphen, underscore.  Convert spaces
    # to underscore.  Non-ASCII runs collapse to a short deterministic
    # hash so different Chinese names don't alias to the same slug.
    ascii_part = re.sub(r"[^\x00-\x7f]+", "__X__", name)
    ascii_part = ascii_part.replace(" ", "_")
    ascii_part = re.sub(r"[^a-zA-Z0-9_\-]", "_", ascii_part)
    if "__X__" in ascii_part:
        digest = hashlib.md5(
            name.encode("utf-8"),
        ).hexdigest()[:6]
        ascii_part = ascii_part.replace("__X__", digest)
    ascii_part = ascii_part.strip("_-") or "svc"
    return ascii_part


def _sanitize_repos_for_java(repos: list[dict]) -> list[dict]:
    """If any repo's framework is Java/Kotlin/SpringBoot, ASCII-slug
    its name so the agent can derive a valid Java package path.

    Non-Java repos (Vite, Express, Django, etc.) are left unchanged.
    Returns a new list; does not mutate input.
    """
    import copy
    JAVA_FRAMEWORKS = (
        "java", "kotlin", "spring", "springboot", "maven", "gradle",
    )
    out = []
    for r in repos:
        fw = str(r.get("framework", "")).lower()
        if any(j in fw for j in JAVA_FRAMEWORKS):
            r2 = copy.deepcopy(r)
            r2["name"] = _ascii_slug(r.get("name", ""))
            out.append(r2)
        else:
            out.append(r)
    return out
```

- [ ] **Step 4: Apply sanitization to consensus repos before writing services.json**

Locate the consensus auto_partition services.json write (around line 9620):

Current:
```python
                    for repo in repos:
                        name = repo.get("name", "")
                        if not name:
                            continue
                        svc_map[name] = {
                            "port": repo.get("port", 0),
                            "framework": repo.get("framework", ""),
                            "agents": repo.get("agents", []),
                        }
```

Add a line BEFORE the `for repo in repos:` loop (at ~line 9619):

```python
                    # v103 #6: ASCII-slug Java/Kotlin repo names so
                    # agents derive valid mvn package paths
                    repos = _sanitize_repos_for_java(repos)
                    for repo in repos:
                        name = repo.get("name", "")
```

Also update `consensus["repos"]` to use sanitized list by adding at the same scope:

Look ~50 lines above (near line 9485 `repos auto-partitioned`), find where `consensus["repos"]` is set. Apply the same sanitization:

```python
                # v103 #6: sanitize Java repo names before they
                # leak into spec.json / agent plans
                if consensus.get("repos"):
                    consensus["repos"] = _sanitize_repos_for_java(
                        consensus["repos"],
                    )
```

If that exact hook point is hard to find, it's acceptable to place the single sanitization line just before the services.json write block — because any downstream reader of services.json or project_spec.json will get the sanitized names.

- [ ] **Step 5: Run tests to verify they pass**

Run: `cd /Users/prayer/yiju/backend && pytest tests/java_pkg_sanitization_test.py -v`
Expected: 6 pass.

### Task 2B: Prompt hint for Java repo naming

- [ ] **Step 6: Extend consensus prompt**

Locate the consensus prompt that explains repo partitioning (grep for `"- 后端可用 Node.js"` at line 9129):

```python
            "- 后端可用 Node.js、Python、Java、Go 等任意语言。"
            "容器预装 Node.js 和 Python；Java/Go/Rust 等需要 Agent "
            "在启动时自行安装工具链（apt install default-jdk maven 等），"
```

Append one more instruction (to the same string literal or adjacent):

```python
            "- Java/Kotlin 仓库的 name 字段必须是 ASCII 安全的 "
            "(a-z, 0-9, '-', '_'): 不允许中文 / 空格 / emoji, 否则 "
            "mvn 无法 compile (Java package spec 禁止非 ASCII)."
```

Choose the most natural insertion point near the other `"-"` bullet items; keep the list formatting consistent.

- [ ] **Step 7: Commit**

```bash
cd /Users/prayer/yiju/backend
git add orchestration/container_orchestrator.py tests/java_pkg_sanitization_test.py
git commit -m "fix(consensus): ASCII-slug Java/Kotlin repo names (v103 #6)

v98 R1 had a Chinese project name 'loan 超市' that agents piped
directly into Java package paths, yielding com.loan 超市.X which
is rejected by javac/mvn.  Two-layer defense:

- _ascii_slug() + _sanitize_repos_for_java() mutate consensus.repos
  and services.json so the name field is always mvn-safe when the
  framework is Java/Kotlin/SpringBoot
- Consensus prompt adds an explicit rule so the LLM avoids the
  issue in the first place.  The slug is fallback for when the LLM
  ignores it."
```

---

## Task 3: P#4 — Precise regression revert via action_items.affected_files

**Files:**
- Modify: `/Users/prayer/yiju/backend/orchestration/_acceptance.py:3715-3820` (`_build_action_items` — add `affected_files` list field to each item)
- Modify: `/Users/prayer/yiju/backend/orchestration/container_orchestrator.py:5726-5824` (`_revert_regressed_req_files` — accept `action_items` kwarg, prioritize its affected_files)
- Modify: `/Users/prayer/yiju/backend/orchestration/container_orchestrator.py:4331` (caller passes `acceptance.get("action_items", {})`)
- Test: `/Users/prayer/yiju/backend/tests/regression_revert_test.py` (new)

**Bug (v97 R4):** `_revert_regressed_req_files` extracts hint only from `per_req.reason` text via regex. When reason is generic ("requirement did not meet standards"), no hints — skips revert.

**Fix:** `_build_action_items` already knows `owner/detail/req` per issue. Extract URL/file from `detail` at build time and store as `affected_files: list[str]`. Then `_revert_regressed_req_files` indexes action_items by `req`, collects their `affected_files`, and uses those as the primary hint source.

### Task 3A: Add `affected_files` field to action_items

- [ ] **Step 1: Write failing test**

Create `/Users/prayer/yiju/backend/tests/regression_revert_test.py`:

```python
# -*- coding: utf-8 -*-
"""v103 #4: action_items gains affected_files; revert uses them."""


def test_build_action_items_extracts_affected_files_from_detail():
    """
    After v103, every generated action_item must carry an
    affected_files list extracted by regex from detail.
    """
    from orchestration._acceptance import _extract_affected_files
    detail = (
        "404 POST /api/points/balance missing — add route in "
        "routes/points.ts"
    )
    files = _extract_affected_files(detail)
    assert "/api/points/balance" in files
    assert "routes/points.ts" in files


def test_extract_affected_files_handles_generic_detail():
    from orchestration._acceptance import _extract_affected_files
    # Nothing path-like → empty list, not crash
    assert _extract_affected_files("requirement did not meet standards") == []


def test_extract_affected_files_deduplicates():
    from orchestration._acceptance import _extract_affected_files
    detail = "/api/x /api/x something.py something.py"
    out = _extract_affected_files(detail)
    assert out.count("/api/x") == 1
    assert out.count("something.py") == 1


def test_build_action_items_attaches_affected_files_per_entry():
    """Integration: build_action_items must stamp affected_files."""
    from orchestration._acceptance import AcceptanceAgent as _AA
    agent = _AA.__new__(_AA)  # no __init__ needed
    acceptance = {
        "per_requirement": {
            "req-1": {"score": 0.2, "reason": "GET /api/foo returns 500"},
        },
        "ux_blocking_issues": [],
    }
    _AA._build_action_items(
        acceptance,
        ux_report="",
        api_report="404 GET /api/foo",
    )
    all_items = [
        item
        for owner_items in acceptance["action_items"].values()
        for item in owner_items
    ]
    assert all_items, "expected at least one action_item"
    assert all("affected_files" in it for it in all_items), (
        "every action_item must carry affected_files field"
    )
    # At least one item for /api/foo captures it
    foo_items = [
        it for it in all_items if "/api/foo" in it.get("affected_files", [])
    ]
    assert foo_items, "expected /api/foo captured in affected_files"
```

- [ ] **Step 2: Run test to verify FAIL**

Run: `cd /Users/prayer/yiju/backend && pytest tests/regression_revert_test.py::test_build_action_items_extracts_affected_files_from_detail tests/regression_revert_test.py::test_extract_affected_files_handles_generic_detail tests/regression_revert_test.py::test_extract_affected_files_deduplicates tests/regression_revert_test.py::test_build_action_items_attaches_affected_files_per_entry -v`

Expected: all FAIL — `_extract_affected_files` not defined, `action_items` entries have no `affected_files`.

- [ ] **Step 3: Add `_extract_affected_files` helper in `_acceptance.py`**

Near the top of `orchestration/_acceptance.py` (module scope, below existing imports and near `_analyze_ux_network`), add:

```python
# v103 #4: extract API paths + file names from action_item detail
# text so _revert_regressed_req_files can target precisely.  Regex
# mirrors the one in container_orchestrator._revert_regressed_req_files
# but operates on cleaner action_item detail strings (always shorter,
# always issue-focused) instead of the long free-form per_req reason.
_AF_PATH_RE = re.compile(r"/[\w\-]+(?:/[\w\-]+)+")
_AF_FILE_RE = re.compile(
    r"[\w\-/.]+\.(?:py|ts|tsx|js|jsx|vue|mjs|cjs|java|kt|go|rs)",
)


def _extract_affected_files(detail: str) -> list[str]:
    """Return unique URL paths + file names mentioned in detail.

    Used to stamp action_items so the regression-revert logic can
    find target files without needing generic per_req.reason text.
    """
    if not detail:
        return []
    seen: list[str] = []
    added: set[str] = set()
    for hit in _AF_PATH_RE.findall(detail):
        if hit not in added:
            added.add(hit)
            seen.append(hit)
    for hit in _AF_FILE_RE.findall(detail):
        if hit not in added:
            added.add(hit)
            seen.append(hit)
    return seen
```

Make sure `import re` exists at the file top (check first — if only used inside functions, hoist it).

- [ ] **Step 4: Stamp `affected_files` on every action_item inside `_build_action_items`**

In `_acceptance.py:3715+` (the `_build_action_items` function), after each `items.append({...})` call, modify the dict to include `affected_files`. Simplest refactor: build items as before, then in the loop that assigns to `by_owner`, stamp `affected_files` based on the item's detail:

Locate (around line 3795-3811):

```python
        # Group by owner for the fix round
        by_owner: dict[str, list[dict[str, str]]] = {
            "backend": [],
            "frontend": [],
            "shared_contract": [],
            "fullstack": [],
        }
        # Dedupe identical (owner, detail) pairs ...
        seen: set[tuple[str, str]] = set()
        for it in items:
            key = (it["owner"], it["detail"])
            if key in seen:
                continue
            seen.add(key)
            by_owner.setdefault(it["owner"], []).append(it)
```

Replace with:

```python
        # Group by owner for the fix round
        by_owner: dict[str, list[dict[str, str]]] = {
            "backend": [],
            "frontend": [],
            "shared_contract": [],
            "fullstack": [],
        }
        # Dedupe identical (owner, detail) pairs ...
        seen: set[tuple[str, str]] = set()
        for it in items:
            key = (it["owner"], it["detail"])
            if key in seen:
                continue
            seen.add(key)
            # v103 #4: attach affected_files for precise revert
            it["affected_files"] = _extract_affected_files(
                it.get("detail", ""),
            )
            by_owner.setdefault(it["owner"], []).append(it)
```

- [ ] **Step 5: Run Task 3A tests to verify pass**

Run: `cd /Users/prayer/yiju/backend && pytest tests/regression_revert_test.py -v -k "affected_files"`
Expected: 4 pass.

### Task 3B: `_revert_regressed_req_files` consumes action_items first

- [ ] **Step 6: Add test that exercises the new flow**

Append to `tests/regression_revert_test.py`:

```python
def test_revert_uses_action_items_affected_files_first():
    """
    Simulation: per_req.reason is generic ('did not meet standards')
    but action_items['fullstack'] has affected_files=['src/routes/foo.ts'].
    The revert function should hit affected_files and not log
    'No endpoint/file hints extractable'.
    """
    import logging
    from unittest.mock import MagicMock, patch

    from orchestration.container_orchestrator import (
        _extract_hints_from_action_items,
    )

    action_items = {
        "fullstack": [{
            "owner": "fullstack",
            "type": "requirement_fail",
            "detail": "req-42: did not meet standards",
            "req": "req-42",
            "affected_files": ["src/routes/foo.ts", "/api/foo"],
        }],
        "backend": [],
        "frontend": [],
        "shared_contract": [],
    }
    hints = _extract_hints_from_action_items(
        regressed_reqs=["req-42"],
        action_items=action_items,
    )
    assert "src/routes/foo.ts" in hints
    assert "/api/foo" in hints


def test_revert_falls_back_to_regex_when_action_items_empty():
    """
    If action_items carry no affected_files for this rid, the regex
    fallback over prev_per_req.reason still runs.
    """
    from orchestration.container_orchestrator import (
        _extract_hints_from_action_items,
    )
    hints = _extract_hints_from_action_items(
        regressed_reqs=["req-42"],
        action_items={},  # no items
    )
    assert hints == set(), "no action_items → empty hints from this helper"
```

- [ ] **Step 7: Run test to verify FAIL**

Run: `cd /Users/prayer/yiju/backend && pytest tests/regression_revert_test.py::test_revert_uses_action_items_affected_files_first tests/regression_revert_test.py::test_revert_falls_back_to_regex_when_action_items_empty -v`

Expected: FAIL — `_extract_hints_from_action_items` not defined.

- [ ] **Step 8: Add helper + wire `_revert_regressed_req_files`**

In `orchestration/container_orchestrator.py`, near the existing `_revert_regressed_req_files` (around line 5726), add a module-level helper ABOVE the method:

```python
def _extract_hints_from_action_items(
    regressed_reqs: list[str],
    action_items: dict,
) -> set[str]:
    """Collect affected_files across all action_items whose req is
    in the regressed set.  Returns URL paths + file names.

    v103 #4: replaces regex-over-generic-reason as the primary hint
    source.  Regex fallback over per_req.reason still runs inside
    _revert_regressed_req_files when this returns empty.
    """
    hints: set[str] = set()
    regressed_set = set(regressed_reqs)
    for owner_items in action_items.values():
        if not isinstance(owner_items, list):
            continue
        for item in owner_items:
            if not isinstance(item, dict):
                continue
            if item.get("req") not in regressed_set:
                continue
            for af in item.get("affected_files", []):
                if isinstance(af, str) and af.strip():
                    hints.add(af.strip())
    return hints
```

Modify `_revert_regressed_req_files` signature and body (around line 5726):

Current:
```python
    def _revert_regressed_req_files(
        self,
        regressed_reqs: list[str],
        prev_per_req: dict,
    ) -> None:
        ...
        # Gather endpoint/file hints from prev per-req reasons.
        hints: set[str] = set()
        for rid in regressed_reqs:
            prev = prev_per_req.get(rid)
            ...
```

Change to:
```python
    def _revert_regressed_req_files(
        self,
        regressed_reqs: list[str],
        prev_per_req: dict,
        action_items: dict | None = None,
    ) -> None:
        ...
        # v103 #4: prefer action_items.affected_files (structured)
        # over per_req.reason regex (lossy on generic text).
        hints: set[str] = _extract_hints_from_action_items(
            regressed_reqs, action_items or {},
        )

        # Fallback: regex over prev_per_req.reason when action_items
        # produced nothing for these reqs.
        if not hints:
            for rid in regressed_reqs:
                prev = prev_per_req.get(rid)
                if not isinstance(prev, dict):
                    continue
                text = (
                    str(prev.get("reason", ""))
                    + " " + str(prev.get("description", ""))
                )
                for m in _re.finditer(
                    r"/[\w\-]+(?:/[\w\-]+)+", text,
                ):
                    hints.add(m.group(0))
                for m in _re.finditer(
                    r"[\w\-/.]+\.(?:py|ts|tsx|js|jsx|vue|mjs|cjs)",
                    text,
                ):
                    hints.add(m.group(0))
```

Note: `import re as _re` was inside the original method body (line 5740-5741 `import re as _re`). Keep that import at the same place.

- [ ] **Step 9: Update caller at line 4331**

Current:
```python
                        self._revert_regressed_req_files(
                            _regressed_reqs, prev_per_req,
                        )
```

Change to:
```python
                        self._revert_regressed_req_files(
                            _regressed_reqs, prev_per_req,
                            action_items=acceptance.get(
                                "action_items", {},
                            ),
                        )
```

Verify `acceptance` is in scope (it should be — the caller is inside the acceptance-result processing block).

- [ ] **Step 10: Run all Task 3 tests to verify pass**

Run: `cd /Users/prayer/yiju/backend && pytest tests/regression_revert_test.py -v`
Expected: 6 pass.

- [ ] **Step 11: Commit**

```bash
cd /Users/prayer/yiju/backend
git add orchestration/container_orchestrator.py orchestration/_acceptance.py tests/regression_revert_test.py
git commit -m "fix(regression): precise revert via action_items.affected_files (v103 #4)

v97 R4 regressed 9 reqs and _revert_regressed_req_files logged
'No endpoint/file hints extractable' — the regex ran over per_req
reason text like 'requirement did not meet standards' which has
no paths.  Result: per-file revert skipped, only whole-repo revert
ran.

_build_action_items now stamps affected_files on every item via
_extract_affected_files (API paths + file names from detail).
_revert_regressed_req_files collects these first; the old regex
fallback runs only when action_items produce no hints.

This lets the precise-revert path fire for action_items-driven
rounds (typical case) while preserving the regex safety net for
edge cases."
```

---

## Task 4: P#3 — PreCheck drift-aware

**Files:**
- Modify: `/Users/prayer/yiju/backend/orchestration/container_orchestrator.py:14009-14100` (`_pre_acceptance_check` — port_unreachable branch consults CollectURLs)
- Test: `/Users/prayer/yiju/backend/tests/precheck_drift_test.py` (new)

**Bug:** PreCheck curls `http://localhost:{consensus_port}/`. When agent drifted to port X, PreCheck reports `port_unreachable` at consensus port. At the same time, `_collect_agent_service_urls` (reading manifests + port-scanning) reports the service alive at X. Log sees both signals → feels contradictory.

**Fix:** Before reporting `port_unreachable`, PreCheck calls `self._collect_agent_service_urls()` (or parses its last output if cached). If that result indicates the service alive on a different port, emit `port_drifted from N to X` instead. Actionable, non-fatal.

- [ ] **Step 1: Write failing test**

Create `/Users/prayer/yiju/backend/tests/precheck_drift_test.py`:

```python
# -*- coding: utf-8 -*-
"""v103 #3: PreCheck drift-aware reporting."""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch


def test_precheck_reports_drift_when_actual_alive_on_other_port():
    """
    consensus says backend on 8000; curl :8000 fails (rc!=0); but
    CollectURLs reports a service alive at 3014.  Expect one issue
    with type='port_drifted' and both ports captured.
    """
    from orchestration.container_orchestrator import (
        ContainerOrchestrator,
    )

    orch = ContainerOrchestrator.__new__(ContainerOrchestrator)
    orch._agent_instances = {}
    orch.workspace = MagicMock()
    orch.sse = MagicMock()

    consensus = {
        "repos": [{
            "name": "backend",
            "port": 8000,
            "framework": "Express",
            "agents": ["Agent-2"],
            "health": "/health",
        }],
        "api_contracts": [],
    }

    async def fake_curl_fail(*a, **kw):
        proc = MagicMock()
        proc.returncode = 7   # curl: Failed to connect
        proc.communicate = AsyncMock(return_value=(b"", b""))
        return proc

    async def fake_collect():
        return (
            "all-services:\n"
            "  backend alive at port 3014 "
            "(http://localhost:3014/)\n"
        )

    with patch(
        "asyncio.create_subprocess_exec", side_effect=fake_curl_fail,
    ), patch.object(
        orch, "_collect_agent_service_urls", side_effect=fake_collect,
    ):
        issues = asyncio.run(
            orch._pre_acceptance_check(
                consensus, service_url=None,
            ),
        )

    assert any(i["type"] == "port_drifted" for i in issues), (
        f"expected port_drifted issue, got {[i['type'] for i in issues]}"
    )
    drift = next(i for i in issues if i["type"] == "port_drifted")
    assert drift.get("declared_port") == 8000
    assert drift.get("actual_port") == 3014


def test_precheck_reports_plain_unreachable_when_nothing_alive():
    """If CollectURLs finds no service alive, issue remains
    'port_unreachable' (not drifted)."""
    from orchestration.container_orchestrator import (
        ContainerOrchestrator,
    )

    orch = ContainerOrchestrator.__new__(ContainerOrchestrator)
    orch._agent_instances = {}
    orch.workspace = MagicMock()
    orch.sse = MagicMock()

    consensus = {
        "repos": [{
            "name": "backend",
            "port": 8000,
            "framework": "Express",
            "agents": ["Agent-2"],
            "health": "",
        }],
        "api_contracts": [],
    }

    async def fake_curl_fail(*a, **kw):
        proc = MagicMock()
        proc.returncode = 7
        proc.communicate = AsyncMock(return_value=(b"", b""))
        return proc

    async def fake_collect_empty():
        return "all-services:\n  (none detected)\n"

    with patch(
        "asyncio.create_subprocess_exec", side_effect=fake_curl_fail,
    ), patch.object(
        orch, "_collect_agent_service_urls", side_effect=fake_collect_empty,
    ):
        issues = asyncio.run(
            orch._pre_acceptance_check(
                consensus, service_url=None,
            ),
        )

    types = [i["type"] for i in issues]
    assert "port_unreachable" in types
    assert "port_drifted" not in types


def test_precheck_no_issues_when_service_on_declared_port():
    from orchestration.container_orchestrator import (
        ContainerOrchestrator,
    )

    orch = ContainerOrchestrator.__new__(ContainerOrchestrator)
    orch._agent_instances = {}
    orch.workspace = MagicMock()
    orch.sse = MagicMock()

    consensus = {
        "repos": [{
            "name": "backend",
            "port": 8000,
            "framework": "Express",
            "agents": ["Agent-2"],
            "health": "",
        }],
        "api_contracts": [],
    }

    async def fake_curl_ok(*a, **kw):
        proc = MagicMock()
        proc.returncode = 0
        proc.communicate = AsyncMock(return_value=(b"{}", b""))
        return proc

    with patch(
        "asyncio.create_subprocess_exec", side_effect=fake_curl_ok,
    ):
        issues = asyncio.run(
            orch._pre_acceptance_check(
                consensus, service_url=None,
            ),
        )

    assert issues == [] or not any(
        i["type"] in ("port_unreachable", "port_drifted") for i in issues
    )
```

- [ ] **Step 2: Run test to verify FAIL**

Run: `cd /Users/prayer/yiju/backend && pytest tests/precheck_drift_test.py -v`
Expected: at least the drift test FAILs — current code only emits `port_unreachable`.

- [ ] **Step 3: Add drift detection parser + wire into PreCheck**

In `orchestration/container_orchestrator.py`, add a module-level helper near `_canonicalize_agent_id` (line 88 area):

```python
# v103 #3: parse CollectURLs output for actual alive port per service.
# Format expected (mirrors what _collect_agent_service_urls emits):
#   "all-services:\n  backend alive at port 3014 "
#   "(http://localhost:3014/)"
import re as _re_v103

_COLLECT_ALIVE_RE = _re_v103.compile(
    r"^\s*(\S+)\s+alive at port\s+(\d+)\b",
    _re_v103.MULTILINE,
)


def _parse_alive_ports_from_collect_output(
    collect_text: str,
) -> dict[str, int]:
    """Return {service_name: actual_port} from CollectURLs summary."""
    out: dict[str, int] = {}
    for m in _COLLECT_ALIVE_RE.finditer(collect_text or ""):
        try:
            out[m.group(1)] = int(m.group(2))
        except ValueError:
            continue
    return out
```

(If an `import re` already exists at the file top, don't re-import — reuse. The alias `_re_v103` is only to avoid conflicting with other `re` uses in the file; inline the import if the file already has `import re`.)

Modify `_pre_acceptance_check` (around line 14042-14053) inside the `if proc.returncode != 0:` branch:

Current:
```python
                if proc.returncode != 0:
                    issues.append({
                        "type": "port_unreachable",
                        "service": name,
                        "port": port,
                        "agents": agents,
                        "message": (
                            f"服务 {name} 在端口 {port} 不可达。"
                            f"请检查服务是否启动在正确的端口。"
                            f"共识要求端口: {port}"
                        ),
                    })
```

Change to:
```python
                if proc.returncode != 0:
                    # v103 #3: distinguish drift from unreachable.
                    # Ask CollectURLs whether the service is alive on
                    # a different port.  If so, emit port_drifted
                    # (actionable: agent must migrate) instead of
                    # a plain unreachable.
                    try:
                        collect_text = (
                            await self._collect_agent_service_urls()
                            or ""
                        )
                    except Exception:
                        collect_text = ""
                    alive_ports = (
                        _parse_alive_ports_from_collect_output(
                            collect_text,
                        )
                    )
                    actual = alive_ports.get(name)
                    if actual and actual != port:
                        issues.append({
                            "type": "port_drifted",
                            "service": name,
                            "declared_port": port,
                            "actual_port": actual,
                            "agents": agents,
                            "message": (
                                f"服务 {name} 漂移：约定 {port}, "
                                f"实际运行在 {actual}。请 "
                                f"`fuser -k {actual}/tcp` 并改为 "
                                f"监听 {port}。"
                            ),
                        })
                    else:
                        issues.append({
                            "type": "port_unreachable",
                            "service": name,
                            "port": port,
                            "agents": agents,
                            "message": (
                                f"服务 {name} 在端口 {port} 不可达。"
                                f"请检查服务是否启动在正确的端口。"
                                f"共识要求端口: {port}"
                            ),
                        })
```

- [ ] **Step 4: Run tests to verify pass**

Run: `cd /Users/prayer/yiju/backend && pytest tests/precheck_drift_test.py -v`
Expected: 3 pass.

- [ ] **Step 5: Run broader PreCheck regression**

Run: `cd /Users/prayer/yiju/backend && pytest tests/precheck_fail_early_test.py tests/precheck_drift_test.py -v`
Expected: all pass (existing v101 PreCheck tests + new drift tests).

- [ ] **Step 6: Commit**

```bash
cd /Users/prayer/yiju/backend
git add orchestration/container_orchestrator.py tests/precheck_drift_test.py
git commit -m "fix(precheck): distinguish port_drifted from port_unreachable (v103 #3)

PreCheck curls consensus-declared port.  CollectURLs port-scans
actual running services.  When agent drifts to a different port,
the two emit apparently contradictory log lines (unreachable vs
alive).  v103 unifies:

- On curl failure, PreCheck calls _collect_agent_service_urls()
- If that output reports the same service alive on a different
  port, emit 'port_drifted' (declared vs actual) instead of
  'port_unreachable'
- Message tells agent exactly what to kill + where to migrate to

Non-fatal: drift is still a fix-round feedback item, just a more
actionable one.  True unreachable (nothing alive anywhere) still
emits the old 'port_unreachable'."
```

---

## Task 5: P#2 — Tech stack cross-round lock

**Files:**
- Modify: `/Users/prayer/yiju/backend/orchestration/container_orchestrator.py:9480-9650` (services.json write block — also write `tech_stack.lock`)
- Modify: `/Users/prayer/yiju/backend/orchestration/container_orchestrator.py` consensus prompt (grep `团队圆桌讨论 (Round 1`) — inject lock content if present
- Test: `/Users/prayer/yiju/backend/tests/tech_stack_lock_test.py` (new)

**Bug:** Each round's Consensus re-decides tech stack from scratch. v98 flipped Node → Java across R1→R2. v101 flipped react → vue3 → react across R1→R2→R3.

**Fix:**
- R1 Consensus, after choosing repos/frameworks, writes `/workspace/shared/tech_stack.lock` with JSON `{"frameworks": ["Express", "Vite"], "round_locked": 1, "locked_at": "<iso>"}`.
- R2+ Consensus, before invoking LLM for partition, reads this file and injects into the prompt: "LOCKED STACK FROM ROUND 1: DO NOT change frameworks." LLM will then pass the stack through.

The file lives on shared_dir which persists across rounds within one execution.

- [ ] **Step 1: Write failing test**

Create `/Users/prayer/yiju/backend/tests/tech_stack_lock_test.py`:

```python
# -*- coding: utf-8 -*-
"""v103 #2: tech stack locked after R1; R2+ Consensus honors it."""
import json
import os
import tempfile


def test_write_tech_stack_lock_captures_frameworks():
    from orchestration.container_orchestrator import _write_tech_stack_lock
    with tempfile.TemporaryDirectory() as shared_dir:
        repos = [
            {"name": "backend", "framework": "Express", "port": 8000},
            {"name": "frontend", "framework": "Vite", "port": 3000},
        ]
        _write_tech_stack_lock(shared_dir, repos, round_num=1)
        lock_path = os.path.join(shared_dir, "tech_stack.lock")
        assert os.path.exists(lock_path)
        with open(lock_path, encoding="utf-8") as f:
            data = json.load(f)
        assert set(data["frameworks"]) == {"Express", "Vite"}
        assert data["round_locked"] == 1
        assert "locked_at" in data


def test_read_tech_stack_lock_when_missing_returns_none():
    from orchestration.container_orchestrator import _read_tech_stack_lock
    with tempfile.TemporaryDirectory() as shared_dir:
        assert _read_tech_stack_lock(shared_dir) is None


def test_read_tech_stack_lock_when_present_returns_dict():
    from orchestration.container_orchestrator import (
        _read_tech_stack_lock, _write_tech_stack_lock,
    )
    with tempfile.TemporaryDirectory() as shared_dir:
        _write_tech_stack_lock(
            shared_dir,
            [{"name": "be", "framework": "Django", "port": 8000}],
            round_num=1,
        )
        data = _read_tech_stack_lock(shared_dir)
        assert data is not None
        assert data["frameworks"] == ["Django"]


def test_tech_stack_lock_round_num_is_persisted_from_first_write():
    """
    Second write MUST NOT overwrite round_locked (we want to remember
    when the stack was locked, not when last touched).
    """
    from orchestration.container_orchestrator import (
        _read_tech_stack_lock, _write_tech_stack_lock,
    )
    with tempfile.TemporaryDirectory() as shared_dir:
        _write_tech_stack_lock(
            shared_dir,
            [{"name": "be", "framework": "Django"}],
            round_num=1,
        )
        _write_tech_stack_lock(
            shared_dir,
            [{"name": "be", "framework": "Rails"}],  # LLM tried to flip
            round_num=2,
        )
        data = _read_tech_stack_lock(shared_dir)
        # Frameworks stay at R1 decision
        assert data["frameworks"] == ["Django"]
        # round_locked still records R1
        assert data["round_locked"] == 1


def test_consensus_prompt_includes_lock_when_present():
    """
    Helper that composes the 'previously decided stack' string for
    injection into the consensus prompt.
    """
    from orchestration.container_orchestrator import (
        _compose_stack_lock_prompt,
    )
    with tempfile.TemporaryDirectory() as shared_dir:
        lock_path = os.path.join(shared_dir, "tech_stack.lock")
        with open(lock_path, "w", encoding="utf-8") as f:
            json.dump({
                "frameworks": ["Express", "Vite"],
                "round_locked": 1,
                "locked_at": "2026-04-19T00:00:00",
            }, f)
        prompt = _compose_stack_lock_prompt(shared_dir)
        assert "Express" in prompt
        assert "Vite" in prompt
        assert "Round 1" in prompt or "round 1" in prompt.lower()
        # Must mark as hard constraint
        assert "must" in prompt.lower() or "不得" in prompt


def test_consensus_prompt_empty_when_no_lock():
    from orchestration.container_orchestrator import (
        _compose_stack_lock_prompt,
    )
    with tempfile.TemporaryDirectory() as shared_dir:
        assert _compose_stack_lock_prompt(shared_dir) == ""
```

- [ ] **Step 2: Run tests to verify FAIL**

Run: `cd /Users/prayer/yiju/backend && pytest tests/tech_stack_lock_test.py -v`
Expected: all 6 fail with ImportError.

- [ ] **Step 3: Add lock read/write/prompt helpers**

At the top-level of `orchestration/container_orchestrator.py` (near `_sanitize_repos_for_java` from Task 2), add:

```python
# v103 #2: cross-round tech stack lock.  Prevents Consensus from
# flip-flopping frameworks across rounds (v98 Node→Java; v101
# react→vue3→react).  Lock file lives at
# <shared_dir>/tech_stack.lock and persists for execution lifetime.

_TECH_STACK_LOCK_FILE = "tech_stack.lock"


def _write_tech_stack_lock(
    shared_dir: str,
    repos: list[dict],
    round_num: int,
) -> None:
    """Create lock file on first round.  On subsequent rounds, do
    not overwrite frameworks/round_locked — only refresh timestamp.
    """
    import datetime as _dt
    import json as _json
    import os as _os

    if not shared_dir:
        return
    lock_path = _os.path.join(shared_dir, _TECH_STACK_LOCK_FILE)
    frameworks = sorted({
        str(r.get("framework", "")).strip()
        for r in (repos or [])
        if r.get("framework")
    })
    payload = {
        "frameworks": frameworks,
        "round_locked": round_num,
        "locked_at": _dt.datetime.utcnow().isoformat(),
    }
    # First write wins for frameworks + round_locked
    if _os.path.exists(lock_path):
        try:
            with open(lock_path, encoding="utf-8") as f:
                existing = _json.load(f)
            # Preserve original decision
            if existing.get("frameworks"):
                payload["frameworks"] = existing["frameworks"]
            if existing.get("round_locked") is not None:
                payload["round_locked"] = existing["round_locked"]
        except (OSError, ValueError):
            pass
    try:
        _os.makedirs(shared_dir, exist_ok=True)
        with open(lock_path, "w", encoding="utf-8") as f:
            _json.dump(payload, f, ensure_ascii=False, indent=2)
    except OSError:
        logger.warning(
            "Failed to write tech_stack.lock at %s", lock_path,
        )


def _read_tech_stack_lock(shared_dir: str) -> dict | None:
    import json as _json
    import os as _os

    if not shared_dir:
        return None
    lock_path = _os.path.join(shared_dir, _TECH_STACK_LOCK_FILE)
    if not _os.path.exists(lock_path):
        return None
    try:
        with open(lock_path, encoding="utf-8") as f:
            return _json.load(f)
    except (OSError, ValueError):
        return None


def _compose_stack_lock_prompt(shared_dir: str) -> str:
    """Return a Chinese string to inject into Consensus prompt if
    a lock exists, empty string otherwise.
    """
    lock = _read_tech_stack_lock(shared_dir)
    if not lock or not lock.get("frameworks"):
        return ""
    fws = ", ".join(lock["frameworks"])
    rnd = lock.get("round_locked", 1)
    return (
        f"【技术栈硬约束 (Round {rnd} 已锁定)】\n"
        f"本项目在 Round {rnd} 的 consensus 已选定技术栈: {fws}\n"
        f"后续所有 round 不得 change frameworks — 修复须在当前栈内进行。\n"
        f"若需要切换栈 (extreme 场景), 必须在 plan 顶层显式给出 "
        f"stack_switch_reason 字段，否则视为违规 plan。\n"
    )
```

- [ ] **Step 4: Call `_write_tech_stack_lock` after Consensus writes services.json**

Locate the services.json write block (line 9635-9642). AFTER the `logger.info("Consensus: wrote services.json ...")` line, add:

```python
                    # v103 #2: persist the stack choice so R2+
                    # Consensus cannot flip-flop frameworks.
                    _write_tech_stack_lock(
                        self.workspace.shared_dir if
                        hasattr(self.workspace, "shared_dir")
                        else shared_dir,
                        repos,
                        round_num=self._current_round_num if
                        hasattr(self, "_current_round_num") else 1,
                    )
```

If `shared_dir` variable isn't directly in scope at that block, use `self.workspace.shared_dir` — grep for one of these first to pick the right reference (look a few lines above line 9635 for any existing `shared_dir` / `svc_path` construction to piggyback the path).

Pragmatic approach: the services.json path (`svc_path`) is built from shared_dir/services.json; read line 9635's surrounding code and pass the same directory.

- [ ] **Step 5: Inject lock prompt into Consensus Round 1 prompt**

Find the consensus prompt construction (grep for `团队圆桌讨论 (Round 1`). Near where the system/user prompt is built, prepend the lock message if present:

```python
            # v103 #2: inject previously-locked stack (if any) as a
            # hard constraint.  Empty string on R1 (no lock yet).
            _stack_lock_msg = _compose_stack_lock_prompt(
                self.workspace.shared_dir if
                hasattr(self.workspace, "shared_dir") else "",
            )
            if _stack_lock_msg:
                consensus_prompt = _stack_lock_msg + "\n\n" + consensus_prompt
```

The exact variable name of the prompt may differ — use whatever string variable is passed to `_call_llm()` for the consensus round. The goal: lock message is the FIRST thing the LLM sees.

- [ ] **Step 6: Run tests to verify pass**

Run: `cd /Users/prayer/yiju/backend && pytest tests/tech_stack_lock_test.py -v`
Expected: 6 pass.

Run: `cd /Users/prayer/yiju/backend && pytest tests/ -k "precheck or stack or orphan or java_pkg or regression" -v 2>&1 | tail -30`
Expected: all pass; no regressions.

- [ ] **Step 7: Commit**

```bash
cd /Users/prayer/yiju/backend
git add orchestration/container_orchestrator.py tests/tech_stack_lock_test.py
git commit -m "feat(consensus): cross-round tech stack lock (v103 #2)

v98 R1→R2 flipped Node/Express → Java/SpringBoot; v101 rotated
react/vue3/react across rounds.  Each round's Consensus
re-decided frameworks from scratch because nothing persisted
the R1 choice.

_write_tech_stack_lock() now stamps <shared_dir>/tech_stack.lock
immediately after services.json write.  First-round frameworks
win; subsequent writes cannot overwrite the frameworks field.
_compose_stack_lock_prompt() renders a Chinese constraint block
that R2+ Consensus prompts receive as their first instruction,
marking any stack change as a violation."
```

---

## Task 6: Package + deploy v103 bundle

**Files:**
- Run: `deploy/orchestrator/push_code.sh v103` (in backend repo)
- Modify (remote): `/opt/hivecore-backend/.env` `CODE_BUNDLE_URL`

- [ ] **Step 1: Verify working tree**

```bash
cd /Users/prayer/yiju/backend && git status
cd /Users/prayer/yiju/deploy && git status
```

Expected: backend has 5 v103 commits ahead of origin/aliyun (plus pre-existing unrelated drift). Deploy clean.

- [ ] **Step 2: Push backend**

```bash
cd /Users/prayer/yiju/backend && git push origin aliyun
```

Expected: 5 commits push cleanly (T1 orphan, T2 java, T3 revert, T4 precheck, T5 stack).

Confirm: `git log origin/aliyun..HEAD --oneline` empty.

- [ ] **Step 3: Build v103 bundle**

```bash
cd /Users/prayer/yiju/backend && bash deploy/orchestrator/push_code.sh v103 2>&1 | tail -5
```

Expected: `Bundle URL (internal): https://pro-hive.oss-cn-hangzhou-internal.aliyuncs.com/code-bundles/orchestrator-v103.tar.gz`

- [ ] **Step 4: Update remote env + restart celery**

```bash
ssh aliyun-hivecore "sudo sed -i 's|orchestrator-v102|orchestrator-v103|g' /opt/hivecore-backend/.env 2>/dev/null; sudo sed -i 's|orchestrator-v102|orchestrator-v103|g' /etc/hivecore-celery-extra.env 2>/dev/null; grep CODE_BUNDLE /opt/hivecore-backend/.env | head -1; cd /opt/hivecore-backend && git pull origin aliyun 2>&1 | tail -5; sudo systemctl restart hivecore-celery hivecore-celery-exec 2>&1 || sudo systemctl restart hivecore-celery; sleep 3; systemctl is-active hivecore-celery hivecore-celery-exec 2>&1 || systemctl is-active hivecore-celery"
```

Expected:
- `CODE_BUNDLE_URL=…orchestrator-v103.tar.gz`
- `git pull` fast-forwards with the 5 v103 commits
- `active` for both celery services

---

## Task 7: Smoke-verify v103

- [ ] **Step 1: Start a fresh round**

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
    requirement_text=\"v103 smoke — checker consistency + stack lock + precise revert\",
    options={\"max_rounds\": 99, \"conversation_id\": 402},
)
print(\"new_round:\", r.id)
from orchestration.tasks import execute_project_a2a
execute_project_a2a.delay(str(r.id))
'"
```

Record the UUID.

- [ ] **Step 2: Find container (after 90s)**

```bash
sleep 90
aliyun eci DescribeContainerGroups --region cn-hangzhou --Tag.1.Key execution_id --Tag.1.Value <uuid> 2>&1 | python3 -c "
import json, sys
d = json.load(sys.stdin)
for cg in d.get('ContainerGroups', []):
    print(cg['ContainerGroupId'], cg['Status'])
"
```

- [ ] **Step 3: Scan orchestrator log for v103 signals (after ~5 min)**

```bash
aliyun eci DescribeContainerLog --region cn-hangzhou --ContainerGroupId <cg_id> --ContainerName orchestrator --Tail 600 2>&1 > /tmp/v103-smoke.json
python3 <<'PY'
import json
d = json.load(open('/tmp/v103-smoke.json'))
log = d.get('Content', '')
keywords = [
    'v103', 'orchestrator-v103',                # bundle health
    'tech_stack.lock',                          # #2 lock written
    'LOCKED STACK FROM ROUND',                  # #2 prompt injected (R2+)
    'port_drifted',                             # #3 drift-aware branch
    'Orphan rescue: plan_data.subtasks is',     # #5 new guard log
    'affected_files',                           # #4 in action_items dump
    'Traceback', 'ImportError', 'TypeError',    # health
]
for kw in keywords:
    print(f'[{log.count(kw)}] {kw}')
print()
print('--- last 20 non-HTTP lines ---')
for L in [l for l in log.splitlines() if l.strip() and 'HTTP Request' not in l][-20:]:
    print(L[:200])
PY
```

Expected at t+5min:
- `v103` + `orchestrator-v103` present (bundle URL)
- `tech_stack.lock` appears once (services.json write time)
- Zero Traceback / ImportError / TypeError

Signals that appear only in specific conditions (don't fail on absence):
- `port_drifted` — only if an agent drifts
- `Orphan rescue: plan_data.subtasks is` — only if LLM returns non-list
- `LOCKED STACK FROM ROUND` — only R2+

---

## Self-Review

**Spec coverage** (all five items):
- #5 orphan str guard → Task 1 ✅
- #6 Java pkg ASCII slug + prompt → Task 2 ✅
- #4 regression action_items.affected_files → Task 3 ✅
- #3 PreCheck drift-aware → Task 4 ✅
- #2 tech stack lock → Task 5 ✅
- Bundle + deploy → Task 6 ✅
- Smoke → Task 7 ✅

**Placeholder scan**: none. Every step contains actual code. No "TBD" / "add error handling" / "similar to".

**Type consistency**:
- `_ascii_slug` / `_sanitize_repos_for_java` / `_extract_affected_files` / `_extract_hints_from_action_items` / `_parse_alive_ports_from_collect_output` / `_write_tech_stack_lock` / `_read_tech_stack_lock` / `_compose_stack_lock_prompt` — all referenced by exact name across plan and code steps.
- `action_items` dict field `affected_files: list[str]` consistently named.
- Issue dict `port_drifted` has `declared_port` + `actual_port` fields (matched between test and impl).
- `tech_stack.lock` JSON schema `{frameworks, round_locked, locked_at}` stable.

**Known gap**: `_read_tech_stack_lock` is called inside `_compose_stack_lock_prompt` which is called on every round. `_write_tech_stack_lock` runs after every consensus services.json write — on R1 it writes fresh, on R2+ it re-reads and preserves R1 frameworks. The test for this behavior is Task 5 Step 1's `test_tech_stack_lock_round_num_is_persisted_from_first_write`.

**Shared-dir lifecycle**: `/workspace/shared/` persists across rounds within a single ECI container group. If the container is destroyed and re-created mid-execution (rare), the lock would reset to whatever the first Consensus of the fresh container decides. Acceptable — an external restart is a natural reset point.

---

Plan saved to `/Users/prayer/yiju/backend/docs/superpowers/plans/2026-04-19-hivecore-v103-checker-consistency.md`.

**Two execution options:**

**1. Subagent-Driven (recommended)** — fresh subagent per task, spec + quality review between tasks.

**2. Inline Execution** — batch checkpoints.

**Which approach?**
