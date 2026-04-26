# Fix Round Plan Review Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add Round 4.5a (LLM fast reject) and Round 4.5b (contracts auto-validation) between plan generation and fine-grained deps to prevent fix round regressions.

**Architecture:** Two new steps inserted in `_run_consensus()` after plan retry/orphan rescue and before Round 5. 4.5a uses one LLM call to check 3 fatal categories. 4.5b is pure Python checking plan files against api_contracts. Contract warnings are injected into subtask metadata and surfaced in the agent's execution context.

**Tech Stack:** Python, asyncio, anthropic SDK (DashScope), existing ContainerOrchestrator

---

### File Map

| File | Action | Responsibility |
|------|--------|----------------|
| `orchestration/container_orchestrator.py` | Modify | Add Round 4.5a + 4.5b in `_run_consensus()`, inject warnings in task push |
| `tests/test_plan_review.py` | Create | Unit tests for fast reject + contracts validation |

---

### Task 1: Round 4.5a — Fast Reject (LLM check)

**Files:**
- Modify: `orchestration/container_orchestrator.py` — insert after line ~9108 (after plan retry OK) and before line ~9109 (Local plan validation)

- [ ] **Step 1: Write failing test for fast reject**

```python
# tests/test_plan_review.py
import pytest
import json
from unittest.mock import AsyncMock, MagicMock

@pytest.fixture
def consensus_with_contracts():
    return {
        "repos": [
            {"name": "frontend", "framework": "React+Vite", "agents": ["agent-fe"]},
            {"name": "backend", "framework": "Express", "agents": ["agent-be"]},
        ],
        "api_contracts": [
            {"path": "/api/apps", "method": "GET", "provider": "backend", "consumer": "frontend"},
            {"path": "/api/auth/login", "method": "POST", "provider": "backend", "consumer": "frontend"},
        ],
    }

@pytest.fixture
def agent_plans_boundary_violation():
    """Backend agent modifies frontend file — should be rejected."""
    return {
        "agent-fe": {
            "subtasks": [
                {"id": "t1", "description": "Fix MD5", "files": ["frontend/src/utils/md5.ts"], "parent_requirements": ["req-1"]},
            ],
            "estimated_files": ["frontend/src/utils/md5.ts"],
        },
        "agent-be": {
            "subtasks": [
                {"id": "t1", "description": "Fix CDN", "files": ["backend/src/services/cdn.ts", "frontend/src/utils/cdn.ts"], "parent_requirements": ["req-2"]},
            ],
            "estimated_files": ["backend/src/services/cdn.ts", "frontend/src/utils/cdn.ts"],
        },
    }

class TestFastReject:
    def test_detects_boundary_violation(self, consensus_with_contracts, agent_plans_boundary_violation):
        """Backend agent editing frontend/ file should be caught."""
        from orchestration.container_orchestrator import _fast_reject_check
        issues = _fast_reject_check(
            agent_plans_boundary_violation,
            consensus_with_contracts,
            config_map={
                "agent-fe": {"role": "前端工程师"},
                "agent-be": {"role": "后端工程师"},
            },
        )
        assert len(issues) > 0
        assert any("frontend/src/utils/cdn.ts" in i for i in issues)

    def test_clean_plan_passes(self, consensus_with_contracts):
        """Plan where agents stay in their repos should pass."""
        from orchestration.container_orchestrator import _fast_reject_check
        clean_plans = {
            "agent-fe": {
                "subtasks": [{"id": "t1", "files": ["frontend/src/utils/md5.ts"], "parent_requirements": ["req-1"], "description": "x"}],
                "estimated_files": ["frontend/src/utils/md5.ts"],
            },
            "agent-be": {
                "subtasks": [{"id": "t1", "files": ["backend/src/services/cdn.ts"], "parent_requirements": ["req-2"], "description": "x"}],
                "estimated_files": ["backend/src/services/cdn.ts"],
            },
        }
        issues = _fast_reject_check(clean_plans, consensus_with_contracts, config_map={
            "agent-fe": {"role": "前端工程师"},
            "agent-be": {"role": "后端工程师"},
        })
        assert len(issues) == 0
```

- [ ] **Step 2: Run test to verify it fails**

```bash
python -m pytest tests/test_plan_review.py::TestFastReject -v
```
Expected: FAIL with `ImportError: cannot import name '_fast_reject_check'`

- [ ] **Step 3: Implement `_fast_reject_check` as a module-level function**

Add before `_unwrap_tool_input` (near line 12790) in `container_orchestrator.py`:

```python
def _fast_reject_check(
    agent_plans: dict[str, dict],
    consensus: dict,
    config_map: dict[str, dict],
) -> list[str]:
    """Check agent plans for fatal issues (no LLM needed for boundary check).

    Returns list of fatal issue descriptions. Empty = pass.
    """
    issues: list[str] = []
    repos = consensus.get("repos", [])

    # Build agent_id -> repo_names mapping
    agent_repos: dict[str, set[str]] = {}
    for repo in repos:
        for aid in repo.get("agents", []):
            agent_repos.setdefault(aid, set()).add(repo.get("name", ""))

    # Check 1: File boundary violations
    for aid, plan in agent_plans.items():
        my_repos = agent_repos.get(aid, set())
        for st in plan.get("subtasks", []):
            for f in st.get("files", []):
                # Extract repo name from file path (first directory component)
                parts = f.strip("/").split("/")
                file_repo = parts[0] if parts else ""
                if file_repo and my_repos and file_repo not in my_repos:
                    role = config_map.get(aid, {}).get("role", aid)
                    issues.append(
                        f"{role} ({aid}) 越界修改 {f} "
                        f"(属于 {file_repo}, 该 agent 只负责 "
                        f"{', '.join(my_repos)})"
                    )

    return issues
```

- [ ] **Step 4: Run test to verify it passes**

```bash
python -m pytest tests/test_plan_review.py::TestFastReject -v
```
Expected: 2 PASS

- [ ] **Step 5: Add LLM fast reject in `_run_consensus`**

Insert after line ~9108 (`plan retry OK` log), before `# ── Local plan validation`:

```python
        # ── Round 4.5a: Fast reject (LLM) ──────────────────────
        # Quick sanity check on plans before proceeding.
        # Checks: boundary violations, interface breaks, tech stack swaps.
        if is_fix_round and agent_plans_data and len(agent_plans_data) >= 2:
            _code_issues = _fast_reject_check(
                agent_plans_data, consensus, config_map,
            )
            if _code_issues:
                # Code-level check already found boundary violations
                logger.warning(
                    "[Consensus R4.5a] Code check found %d issue(s): %s",
                    len(_code_issues), "; ".join(_code_issues),
                )

            # LLM check for subtler issues (interface changes, tech swaps)
            _contracts_text = json.dumps(
                consensus.get("api_contracts", []),
                ensure_ascii=False,
            )
            _plans_summary = []
            for _aid, _plan in agent_plans_data.items():
                _role = config_map.get(_aid, {}).get("role", _aid)
                _lines = [f"### {_role}"]
                for _st in _plan.get("subtasks", []):
                    _f = ", ".join(_st.get("files", []))
                    _lines.append(f"- {_st.get('id','?')}: {_st.get('description','')} [{_f}]")
                _plans_summary.append("\n".join(_lines))

            _passed = self.config.get("_passed_reqs", [])
            _reject_prompt = (
                f"## API 契约\n{_contracts_text}\n\n"
                f"## 已通过需求\n{', '.join(_passed) if _passed else '(首轮)'}\n\n"
                f"## 各 Agent 修复计划\n\n" + "\n\n".join(_plans_summary) + "\n\n"
                "## 检查 3 类致命问题\n"
                "1. 接口破坏: 计划是否修改了 API 契约中的路径或方法?\n"
                "2. 技术栈变更: 是否引入了 consensus 中没有的框架?\n"
                "3. 文件越界: agent 是否修改不属于自己仓库的文件?\n\n"
                '无致命问题输出 {"pass": true}\n'
                '有致命问题输出 {"pass": false, "fatal": ["问题描述"]}\n'
            )

            for _reject_attempt in range(3):
                _reject_resp = await _call_llm(
                    _reject_prompt,
                    system="你是代码审查员。只检查致命问题。输出纯 JSON。",
                )
                if '"pass": true' in _reject_resp.lower():
                    logger.info("[Consensus R4.5a] Fast reject: PASS")
                    break

                logger.warning(
                    "[Consensus R4.5a] Fast reject round %d: %s",
                    _reject_attempt + 1, _reject_resp[:500],
                )
                if _reject_attempt >= 2:
                    logger.warning(
                        "[Consensus R4.5a] 3 rounds failed, proceeding with warning"
                    )
                    break

                # Feed fatal issues back to agents and re-plan
                _reject_feedback = (
                    f"⚠️ 计划审查发现致命问题:\n{_reject_resp[:1000]}\n"
                    + ("\n".join(f"- {i}" for i in _code_issues) if _code_issues else "")
                    + "\n请修订你的计划，避免上述问题。"
                )
                # Append to acceptance_feedback for re-planning
                _orig_feedback = acceptance_feedback or []
                _aug_feedback = _orig_feedback + [_reject_feedback]

                _replan_results = await asyncio.gather(
                    *[_agent_plan(info) for info in unique_agents
                      if info["agent_id"] in agent_plans_data],
                    return_exceptions=True,
                )
                for _ri2, _rr2 in enumerate(_replan_results):
                    if isinstance(_rr2, BaseException):
                        continue
                    _aid2, _role2, _pd2 = _rr2
                    if _pd2 and _pd2.get("subtasks"):
                        agent_plans_data[_aid2] = _pd2
                        logger.info(
                            "[Consensus R4.5a] %s re-planned: %d subtasks",
                            _aid2, len(_pd2.get("subtasks", [])),
                        )
                # Re-run code check
                _code_issues = _fast_reject_check(
                    agent_plans_data, consensus, config_map,
                )
```

- [ ] **Step 6: Run full test suite**

```bash
python -m pytest tests/test_consensus.py tests/test_plan_review.py -v
```

- [ ] **Step 7: Commit**

```bash
git add orchestration/container_orchestrator.py tests/test_plan_review.py
git commit -m "feat(consensus): add Round 4.5a fast reject for fix round plans"
```

---

### Task 2: Round 4.5b — Contracts Auto-Validation

**Files:**
- Modify: `orchestration/container_orchestrator.py` — insert after Round 4.5a, before Local plan validation
- Modify: `tests/test_plan_review.py` — add tests

- [ ] **Step 1: Write failing test for contracts validation**

```python
# Add to tests/test_plan_review.py
class TestContractsValidation:
    def test_annotates_route_file(self, consensus_with_contracts):
        """File matching a contract route should get a warning."""
        from orchestration.container_orchestrator import _contracts_validate
        plans = {
            "agent-be": {
                "subtasks": [
                    {
                        "id": "t1",
                        "description": "Fix APK API",
                        "files": ["backend/src/routes/api.ts"],
                        "parent_requirements": ["req-1"],
                    },
                ],
            },
        }
        _contracts_validate(plans, consensus_with_contracts)
        warnings = plans["agent-be"]["subtasks"][0].get("_contract_warnings", [])
        assert len(warnings) > 0
        assert "/api/apps" in warnings[0]

    def test_no_warning_for_unrelated_file(self, consensus_with_contracts):
        """File not related to any contract should have no warning."""
        from orchestration.container_orchestrator import _contracts_validate
        plans = {
            "agent-fe": {
                "subtasks": [
                    {
                        "id": "t1",
                        "description": "Fix styles",
                        "files": ["frontend/src/styles/global.css"],
                        "parent_requirements": ["req-1"],
                    },
                ],
            },
        }
        _contracts_validate(plans, consensus_with_contracts)
        warnings = plans["agent-fe"]["subtasks"][0].get("_contract_warnings", [])
        assert len(warnings) == 0

    def test_removes_boundary_violation_files(self, consensus_with_contracts):
        """Files outside agent's repo should be removed from subtask."""
        from orchestration.container_orchestrator import _contracts_validate
        plans = {
            "agent-be": {
                "subtasks": [
                    {
                        "id": "t1",
                        "description": "Fix stuff",
                        "files": ["backend/src/services/cdn.ts", "frontend/src/utils/cdn.ts"],
                        "parent_requirements": ["req-1"],
                    },
                ],
            },
        }
        _contracts_validate(plans, consensus_with_contracts)
        files = plans["agent-be"]["subtasks"][0]["files"]
        assert "frontend/src/utils/cdn.ts" not in files
        assert "backend/src/services/cdn.ts" in files
```

- [ ] **Step 2: Run test to verify it fails**

```bash
python -m pytest tests/test_plan_review.py::TestContractsValidation -v
```
Expected: FAIL with `ImportError: cannot import name '_contracts_validate'`

- [ ] **Step 3: Implement `_contracts_validate`**

Add next to `_fast_reject_check` in `container_orchestrator.py`:

```python
def _contracts_validate(
    agent_plans: dict[str, dict],
    consensus: dict,
) -> None:
    """Annotate subtasks with contract warnings and remove boundary files.

    Mutates agent_plans in-place:
    - Adds _contract_warnings to subtasks touching contract-related files
    - Removes files outside agent's repos from subtask file lists
    """
    repos = consensus.get("repos", [])
    contracts = consensus.get("api_contracts", [])
    if not contracts:
        return

    # Build agent_id -> repo_names
    agent_repos: dict[str, set[str]] = {}
    for repo in repos:
        for aid in repo.get("agents", []):
            agent_repos.setdefault(aid, set()).add(repo.get("name", ""))

    # Route-related path patterns
    _route_patterns = ("routes/", "controllers/", "router/", "api/")
    # API client patterns
    _client_patterns = ("api/client", "api/admin", "services/api", "utils/api", "lib/api")

    for aid, plan in agent_plans.items():
        my_repos = agent_repos.get(aid, set())
        for st in plan.get("subtasks", []):
            warnings: list[str] = []
            clean_files: list[str] = []

            for f in st.get("files", []):
                # Boundary check: remove files outside agent's repos
                parts = f.strip("/").split("/")
                file_repo = parts[0] if parts else ""
                if file_repo and my_repos and file_repo not in my_repos:
                    logger.info(
                        "[R4.5b] Removed %s from %s/%s (outside repos %s)",
                        f, aid, st.get("id", "?"), my_repos,
                    )
                    continue
                clean_files.append(f)

                # Contract matching
                f_lower = f.lower()
                is_route = any(p in f_lower for p in _route_patterns)
                is_client = any(p in f_lower for p in _client_patterns)

                if is_route or is_client:
                    for c in contracts:
                        path = c.get("path", "")
                        method = c.get("method", "")
                        provider = c.get("provider", "")
                        consumer = c.get("consumer", "")
                        if is_route:
                            warnings.append(
                                f"{f} 提供接口 {method} {path} "
                                f"(被 {consumer} 消费)，"
                                "修改时保持路径和响应结构不变"
                            )
                        elif is_client:
                            warnings.append(
                                f"{f} 消费接口 {method} {path} "
                                f"(由 {provider} 提供)，"
                                "修改时保持请求路径和参数格式不变"
                            )

            st["files"] = clean_files
            if warnings:
                st["_contract_warnings"] = warnings
```

- [ ] **Step 4: Run test to verify it passes**

```bash
python -m pytest tests/test_plan_review.py::TestContractsValidation -v
```
Expected: 3 PASS

- [ ] **Step 5: Wire into `_run_consensus` after Round 4.5a**

Insert after the Round 4.5a block, before `# ── Local plan validation`:

```python
        # ── Round 4.5b: Contracts auto-validation (code) ───────
        if agent_plans_data and consensus.get("api_contracts"):
            _contracts_validate(agent_plans_data, consensus)
            _warned = sum(
                1 for p in agent_plans_data.values()
                for st in p.get("subtasks", [])
                if st.get("_contract_warnings")
            )
            if _warned:
                logger.info(
                    "[Consensus R4.5b] %d subtask(s) annotated "
                    "with contract warnings",
                    _warned,
                )
```

- [ ] **Step 6: Run full test suite**

```bash
python -m pytest tests/test_consensus.py tests/test_plan_review.py -v
```

- [ ] **Step 7: Commit**

```bash
git add orchestration/container_orchestrator.py tests/test_plan_review.py
git commit -m "feat(consensus): add Round 4.5b contracts auto-validation"
```

---

### Task 3: Inject Contract Warnings into Agent Execution Context

**Files:**
- Modify: `orchestration/container_orchestrator.py` — task push logic

- [ ] **Step 1: Find task push location and add warning injection**

The subtask description is built when pushing to the agent board. Find where `_expand_graph_with_subtasks` builds task descriptions from plan subtasks and append `_contract_warnings`:

```python
# In the section that builds task descriptions from subtasks
# (around the TaskItem creation in _expand_graph_with_subtasks or
#  the board push logic)

# After building the task description:
_cw = st.get("_contract_warnings", [])
if _cw:
    description += (
        "\n\n## 接口约束\n"
        + "\n".join(f"- {w}" for w in _cw)
    )
```

- [ ] **Step 2: Verify by reading the actual task push code**

Find the exact line where subtask descriptions are built:

```bash
grep -n "_expand_graph_with_subtasks\|TaskItem.*description.*subtask\|description.*st\.get" orchestration/container_orchestrator.py | head -20
```

Update the correct location to append `_contract_warnings` to the task description.

- [ ] **Step 3: Run full test suite**

```bash
python -m pytest tests/test_consensus.py tests/test_plan_review.py -v
```

- [ ] **Step 4: Commit**

```bash
git add orchestration/container_orchestrator.py
git commit -m "feat(execution): inject contract warnings into agent task context"
```

---

### Task 4: Clean up test file and final verification

**Files:**
- Remove: `tests/test_plan_review_loop.py` (v1/v2 exploration test, no longer needed)
- Verify: `tests/test_plan_review.py` passes

- [ ] **Step 1: Remove exploration test**

```bash
rm tests/test_plan_review_loop.py
```

- [ ] **Step 2: Run all tests**

```bash
python -m pytest tests/test_consensus.py tests/test_plan_review.py -v
```

- [ ] **Step 3: Import check**

```bash
python -c "from orchestration.container_orchestrator import ContainerOrchestrator, _fast_reject_check, _contracts_validate; print('OK')"
```

- [ ] **Step 4: Commit**

```bash
git add -A
git commit -m "chore: clean up exploration tests, finalize plan review"
```
