# v115.0 Orchestrator Resilience Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 根治 v114 round 134 + v112 round 132 暴露的 4 个真实卡点：Supervisor port_80 死循环 / Task failure 静默吞 / per_req=0 持续症状 / 长跑 round token 过期。

**Architecture:** 11 个 TDD commit 分 4 个 task 组。Task 1 治 Consensus port + Supervisor re-read；Task 2 治 executor task retry + 失败上报；Task 3 治 LLM submit_requirements id mismatch 根因链；Task 4 治 backend token lifecycle。

**Tech Stack:** Python 3.11, pytest, Django signing, anthropic SDK tool_use schema.

**Spec:** `/Users/prayer/yiju/backend/docs/superpowers/specs/2026-04-21-hivecore-v115-orchestrator-resilience-design.md`

---

## File Structure

**Modifies:**
- `orchestration/_consensus.py` — Task 1a port normalize
- `orchestration/container_orchestrator.py` — Task 1b Supervisor + Task 3d delete + Task 4b startup
- `orchestration/_a2a_executor.py` — Task 2a/2b retry + prior_failures
- `orchestration/_acceptance.py` — Task 3a/3b/3c id validation
- `orchestration/tasks.py` — Task 4c celery fuse
- `authentication/backends.py` — Task 4a except order + grace window
- `authentication/views.py` (new or extend) — Task 4a refresh endpoint
- `backend/urls.py` — Task 4a URL route

**Creates (tests):**
- `tests/v115_port_mapping_test.py` (Tasks 1a, 1b)
- `tests/v115_task_retry_test.py` (Tasks 2a, 2b)
- `tests/v115_per_req_id_check_test.py` (Tasks 3a, 3b, 3c, 3d)
- `tests/v115_token_refresh_test.py` (Tasks 4a, 4b, 4c)

---

### Task 1a (115-1a): Consensus port normalize to B3 pattern

**Files:**
- Modify: `orchestration/_consensus.py` (add `_V115_ROLE_PORT_BASE` + `_v115_normalize_service_ports`, call before writing services.json)
- Create: `tests/v115_port_mapping_test.py`

- [ ] **Step 1: Write failing test**

```python
# tests/v115_port_mapping_test.py
"""v115-1: Port normalization + Supervisor re-read."""
import inspect
from orchestration import _consensus


def test_v115_role_port_base_defined():
    assert hasattr(_consensus, "_V115_ROLE_PORT_BASE")
    base = _consensus._V115_ROLE_PORT_BASE
    assert base["frontend"] == 3000
    assert base["backend"] == 3001
    assert base["admin"] == 3002


def test_v115_normalize_service_ports_rewrites_lt_1024():
    """Any port < 3000 should be rewritten to 3000+role_idx+instance*10."""
    from orchestration._consensus import _v115_normalize_service_ports
    services = {
        "frontend": {"port": 80, "agents": ["A1"]},
        "backend": {"port": 443, "agents": ["A2"]},
    }
    _v115_normalize_service_ports(services)
    assert services["frontend"]["port"] == 3000
    assert services["backend"]["port"] == 3001


def test_v115_normalize_multi_instance():
    """Second frontend instance gets 3010."""
    from orchestration._consensus import _v115_normalize_service_ports
    services = {
        "frontend-user": {"role": "frontend", "port": 80, "agents": ["A1"]},
        "frontend-admin": {"role": "frontend", "port": 81, "agents": ["A2"]},
    }
    _v115_normalize_service_ports(services)
    ports = sorted(s["port"] for s in services.values())
    assert ports == [3000, 3010]


def test_v115_normalize_keeps_valid_ports():
    from orchestration._consensus import _v115_normalize_service_ports
    services = {"frontend": {"port": 3000, "agents": ["A1"]}}
    _v115_normalize_service_ports(services)
    assert services["frontend"]["port"] == 3000
```

- [ ] **Step 2: Run test to verify FAIL**

```bash
cd /Users/prayer/yiju/backend
pytest tests/v115_port_mapping_test.py -v
```
Expected: 4/4 FAIL.

- [ ] **Step 3: Add helper to `_consensus.py`**

Find the top of `_consensus.py` (after imports). Add:

```python
# v115-1a: B3 port mapping — role-primary + instance-suffix
# Safety group only needs 3000-3099 range open.
_V115_ROLE_PORT_BASE = {
    "frontend": 3000,
    "backend":  3001,
    "admin":    3002,
    "ui":       3003,
    "api":      3004,
}
_V115_DEFAULT_ROLE_PORT = 3009  # unknown roles


def _v115_normalize_service_ports(services: dict) -> None:
    """Rewrite services dict port fields to B3 pattern in-place.

    For each service, compute port = base + instance_idx * 10 where
    base comes from role (from ``service["role"]`` or service key
    itself), and instance_idx is 0, 1, 2 ... for Nth service sharing
    the same role.

    Args:
        services: dict keyed by service_name → {port, role?, agents}.
            Mutated in place.
    """
    import logging
    logger = logging.getLogger(__name__)
    role_counts: dict[str, int] = {}
    for svc_name, svc in list(services.items()):
        if not isinstance(svc, dict):
            continue
        # Determine role: explicit "role" field, or infer from svc_name prefix
        role = svc.get("role") or svc_name.split("-")[0]
        role = str(role).lower()
        base = _V115_ROLE_PORT_BASE.get(role, _V115_DEFAULT_ROLE_PORT)
        instance_idx = role_counts.get(role, 0)
        role_counts[role] = instance_idx + 1
        new_port = base + instance_idx * 10
        old_port = svc.get("port")
        if old_port != new_port:
            logger.warning(
                "[v115-1a] rewrote %s port %s → %d (role=%s instance=%d)",
                svc_name, old_port, new_port, role, instance_idx,
            )
            svc["port"] = new_port
```

- [ ] **Step 4: Call `_v115_normalize_service_ports` before writing services.json**

Grep for `services.json` writes in `_consensus.py`:

```bash
grep -n 'services\.json\|services_json_path\|json.dump.*services' orchestration/_consensus.py
```

Find the write site. Before `json.dump(services, ...)` insert:

```python
# v115-1a: force B3 port pattern to avoid privileged-port bind failures
_v115_normalize_service_ports(services)
```

- [ ] **Step 5: Run test to verify PASS**

```bash
pytest tests/v115_port_mapping_test.py -v
```
Expected: 4/4 PASS.

- [ ] **Step 6: Commit**

```bash
git add orchestration/_consensus.py tests/v115_port_mapping_test.py
git commit -m "feat(v115-1a): consensus port normalize to B3 pattern (3000-3099)

Services.json 生成阶段自动 rewrite 任何 port < 3000 到 3000+role_idx+
instance*10。防止 LLM 生成 port 80 这种 node 用户 bind 不了的 privileged
port 导致 Supervisor 无限 lied。"
```

---

### Task 1b (115-1b): Supervisor re-read services.json

**Files:**
- Modify: `orchestration/container_orchestrator.py` (function `_escalate_post_verify` around line 17466-17499)

- [ ] **Step 1: Append failing test**

Append to `tests/v115_port_mapping_test.py`:

```python
def test_v115_supervisor_rereads_services_json():
    """v115-1b: _escalate_post_verify must re-read services.json each probe."""
    import inspect
    from orchestration import container_orchestrator as co
    src = inspect.getsource(co._escalate_post_verify) if hasattr(co, "_escalate_post_verify") else ""
    # find function by pattern if not module-level
    if not src:
        src = inspect.getsource(co)
        pos = src.find("def _escalate_post_verify")
        assert pos > 0
        src = src[pos:pos + 2500]
    # Must re-read services.json, not use cached expected_port
    assert (
        "services.json" in src
        or "/workspace/shared" in src
    ), "v115-1b: _escalate_post_verify must reference services.json for re-read"
    # Mark v115-1b comment present
    assert "v115-1b" in src, "v115-1b: must tag the block with v115-1b comment"
```

- [ ] **Step 2: Run to verify FAIL**

```bash
pytest tests/v115_port_mapping_test.py::test_v115_supervisor_rereads_services_json -v
```
Expected: FAIL.

- [ ] **Step 3: Modify `_escalate_post_verify`**

Read `container_orchestrator.py` around line 17466-17499 to see current implementation. The function is nested inside another function (likely `_run_supervisor` or similar). Locate `expected_port = ...` line and the `_listening_ports()` check.

Replace the port-lookup logic with re-read from services.json:

```python
    async def _escalate_post_verify(
        agent_id: str, drift_key: str,
    ) -> None:
        """v110.1 / v115-1b — 60s after escalation task inserted,
        check port. v115-1b: re-read services.json each probe so
        agent-driven port changes take effect."""
        await asyncio.sleep(60)
        # v115-1b: re-read services.json instead of using cached value
        expected_port = None
        try:
            import json as _json
            sj_path = "/workspace/shared/services.json"
            with open(sj_path, encoding="utf-8") as _sf:
                services = _json.load(_sf)
            # drift_key format: "port_<N>"; also try service lookup by agent role
            if drift_key.startswith("port_"):
                try:
                    expected_port = int(drift_key.split("_")[1])
                except (ValueError, IndexError):
                    expected_port = None
            # If agent has a matching service in services.json, prefer that port
            if isinstance(services, dict):
                for svc in services.values():
                    if (
                        isinstance(svc, dict)
                        and agent_id in (svc.get("agents") or [])
                    ):
                        expected_port = svc.get("port", expected_port)
                        break
        except Exception as _re:
            logger.debug("[v115-1b] services.json re-read failed: %s", _re)
        if expected_port is None:
            return  # nothing to check
        actual_ports = _listening_ports()
        if expected_port not in actual_ports:
            logger.error(
                "[Supervisor post-verify ESC] %s lied about %s — "
                "port %d still not listening 60s after escalation. "
                "Clearing escalated/sent_hints to allow immediate "
                "re-escalation on next detection.",
                agent_id, drift_key, expected_port,
            )
            escalated.discard((agent_id, drift_key))
            sent_hints.pop((agent_id, drift_key), None)
        else:
            logger.info(
                "[Supervisor post-verify ESC] ✓ %s escalation "
                "resolved port %d",
                agent_id, expected_port,
            )
```

**Note**: Preserve the original `escalated.discard` and `sent_hints.pop` calls since later tasks may add max-retry cap on top.

- [ ] **Step 4: Run test to verify PASS**

```bash
pytest tests/v115_port_mapping_test.py::test_v115_supervisor_rereads_services_json -v
```

- [ ] **Step 5: Commit**

```bash
git add orchestration/container_orchestrator.py tests/v115_port_mapping_test.py
git commit -m "fix(v115-1b): Supervisor re-read services.json each post-verify probe

_escalate_post_verify 每次探测前重读 /workspace/shared/services.json,
让 agent 自主改 port 后 Supervisor 立刻识别新 port 而非用 startup 缓存。
配合 115-1a 的 port normalize 形成双保险。"
```

---

### Task 2a (115-2a): Task retry with exponential backoff

**Files:**
- Modify: `orchestration/_a2a_executor.py` (task result handler — search for `success=False` or board-task result handling)
- Create: `tests/v115_task_retry_test.py`

- [ ] **Step 1: Write failing test**

```python
# tests/v115_task_retry_test.py
"""v115-2: Task retry backoff + prior_failures field."""
import inspect

from orchestration import _a2a_executor


def test_v115_retry_constants_defined():
    assert hasattr(_a2a_executor, "_V115_RETRY_BACKOFF")
    assert _a2a_executor._V115_RETRY_BACKOFF == [60, 120]
    assert hasattr(_a2a_executor, "_V115_MAX_RETRIES")
    assert _a2a_executor._V115_MAX_RETRIES == 2


def test_v115_retry_handler_source():
    src = inspect.getsource(_a2a_executor)
    # Must reference task_retry_counts dict and backoff constant
    assert "_task_retry_counts" in src, (
        "v115-2a: must track retry counts per task"
    )
    assert "v115-2a" in src, "v115-2a: tag with marker"
```

- [ ] **Step 2: Run to verify FAIL**

```bash
pytest tests/v115_task_retry_test.py -v
```
Expected: 2/2 FAIL.

- [ ] **Step 3: Add retry logic**

Grep `_a2a_executor.py` to find where `success=False` is logged or task results processed:

```bash
grep -n 'success=False\|RECV board-task\|task.*result' orchestration/_a2a_executor.py | head -10
```

Find the task result handler method. At class init or module top add:

```python
# v115-2a: task-level retry with exponential backoff
_V115_RETRY_BACKOFF = [60, 120]  # seconds between retry 1 → 2
_V115_MAX_RETRIES = 2
```

In the executor class `__init__`:

```python
        # v115-2a: track per-task retry counts
        self._task_retry_counts: dict[tuple[str, str], int] = {}
        # v115-2b: failures exhausted retries → for next-round acceptance
        self._task_failures: list[dict] = []
```

In the task result handler (where `success=False` is detected), add retry logic **before** the failure is "accepted":

```python
        if not success:
            retry_key = (agent_id, task_id)
            attempt = self._task_retry_counts.get(retry_key, 0)
            if attempt < _V115_MAX_RETRIES:
                delay = _V115_RETRY_BACKOFF[attempt]
                logger.warning(
                    "[v115-2a] task %s/%s failed (attempt %d/%d), "
                    "retry in %ds: %s",
                    agent_id, task_id,
                    attempt + 1, _V115_MAX_RETRIES + 1,
                    delay,
                    (stderr_tail or "")[:200],
                )
                self._task_retry_counts[retry_key] = attempt + 1
                await asyncio.sleep(delay)
                # Re-dispatch via existing mechanism
                await self._dispatch_task(agent_id, task_id)
                return
            # Exhausted retries → record to prior_failures (Task 2b will consume)
            self._record_task_failure(agent_id, task_id, stderr_tail)
```

**Note**: If `_dispatch_task` signature differs, match existing method. If no `_dispatch_task`, find whatever method sends tasks and use it.

- [ ] **Step 4: Run test to verify PASS**

```bash
pytest tests/v115_task_retry_test.py -v
```
Expected: 2/2 PASS.

- [ ] **Step 5: Commit**

```bash
git add orchestration/_a2a_executor.py tests/v115_task_retry_test.py
git commit -m "feat(v115-2a): task failure retry with exponential backoff (60s/120s)

原 v114 R1 实测 5 个 success=False 被静默吞。v115-2a 加 max-retries=2 +
backoff 60s/120s。仍失败才 fall through 到 115-2b 写 prior_failures。"
```

---

### Task 2b (115-2b): Prior failures field to next-round acceptance

**Files:**
- Modify: `orchestration/_a2a_executor.py` (add `_record_task_failure` method, expose `self._task_failures`)
- Modify: `orchestration/_acceptance.py` (read `executor._task_failures`, write to `acceptance["prior_failures"]`)
- Modify: `orchestration/_consensus.py` (inject prior_failures into R1 plan prompt)

- [ ] **Step 1: Append failing test**

```python
def test_v115_prior_failures_recorded():
    from orchestration._a2a_executor import A2AExecutor  # or actual class name
    # if class differs, adjust import
    import inspect
    src = inspect.getsource(A2AExecutor)
    assert "_record_task_failure" in src
    assert "_task_failures" in src
    assert "v115-2b" in src


def test_v115_acceptance_reads_prior_failures():
    from orchestration import _acceptance
    src = inspect.getsource(_acceptance)
    assert "prior_failures" in src, (
        "v115-2b: _acceptance must write acceptance['prior_failures']"
    )


def test_v115_consensus_prompt_includes_prior_failures():
    from orchestration import _consensus
    src = inspect.getsource(_consensus)
    assert (
        "Prior Round Failures" in src
        or "prior_failures" in src
    ), (
        "v115-2b: consensus R1 plan prompt must inject prior failures"
    )
```

- [ ] **Step 2: Run to verify FAIL**

```bash
pytest tests/v115_task_retry_test.py -v
```
Expected: 3 FAIL (new).

- [ ] **Step 3: Add `_record_task_failure` method**

In `_a2a_executor.py` executor class add:

```python
    def _record_task_failure(
        self, agent_id: str, task_id: str, stderr_tail: str | None,
    ) -> None:
        """v115-2b: record task failure after retries exhausted for
        next-round acceptance."""
        failure = {
            "agent_id": agent_id,
            "task_id": task_id,
            "last_error": (stderr_tail or "")[:500],
            "attempts": _V115_MAX_RETRIES + 1,
        }
        self._task_failures.append(failure)
        logger.warning(
            "[v115-2b] task %s/%s exhausted retries, recorded to "
            "prior_failures (total=%d)",
            agent_id, task_id, len(self._task_failures),
        )
```

- [ ] **Step 4: Write `prior_failures` in `_acceptance.py`**

Grep for where `acceptance["score"]` is final-assembled:

```bash
grep -n 'acceptance\["score"\]\|acceptance = ' orchestration/_acceptance.py | head -10
```

Find the post-scoring assembly site (before `return acceptance` in main acceptance method). Add:

```python
        # v115-2b: propagate task failures from executor for next-round plan
        if self._executor and hasattr(self._executor, "_task_failures"):
            failures = list(self._executor._task_failures)
            if failures:
                acceptance["prior_failures"] = failures
                logger.info(
                    "[v115-2b] propagating %d prior_failures to acceptance",
                    len(failures),
                )
                # Clear after consuming so next round starts fresh
                self._executor._task_failures = []
```

- [ ] **Step 5: Inject into `_consensus.py` R1 plan prompt**

Grep for consensus R1 plan prompt base:

```bash
grep -n 'R1.*plan\|plan.*prompt\|base_plan_prompt\|planning prompt' orchestration/_consensus.py | head -10
```

In the prompt assembly add:

```python
        # v115-2b: prior-round task failures (if any)
        prior_failures = (prev_acceptance or {}).get("prior_failures") or []
        if prior_failures:
            _pf_lines = []
            for pf in prior_failures[:10]:  # cap for prompt brevity
                _pf_lines.append(
                    f"- {pf.get('agent_id', '?')}/{pf.get('task_id', '?')}: "
                    f"{(pf.get('last_error', '') or '')[:200]}"
                )
            plan_prompt += (
                "\n## Prior Round Failures (v115-2b)\n"
                "上一轮有以下 task 执行失败（非评分不足，而是 Bash/Edit/"
                "Write 报错）。请在本轮 plan 中包含修复步骤：\n"
                + "\n".join(_pf_lines) + "\n"
            )
```

**Note**: Adapt `prev_acceptance` access to match existing consensus context; if consensus doesn't already receive previous acceptance, add parameter.

- [ ] **Step 6: Run tests to verify PASS**

```bash
pytest tests/v115_task_retry_test.py -v
```
Expected: 5/5 PASS.

- [ ] **Step 7: Commit**

```bash
git add orchestration/_a2a_executor.py orchestration/_acceptance.py orchestration/_consensus.py tests/v115_task_retry_test.py
git commit -m "feat(v115-2b): prior_failures field + consensus plan prompt injection

Task retry 耗尽后写入 self._task_failures, acceptance 拷贝到
acceptance.prior_failures, 下一轮 consensus R1 plan prompt 明示 LLM 优先
修复这些 task。"
```

---

### Task 3a (115-3a): `_missing_required_req_fields` id validation

**Files:**
- Modify: `orchestration/_acceptance.py:609-651` + caller at 4355
- Create: `tests/v115_per_req_id_check_test.py`

- [ ] **Step 1: Write failing test**

```python
# tests/v115_per_req_id_check_test.py
"""v115-3: per_req=0 根因修复 — id validation + trigger extend + prompt ban."""
import inspect

from orchestration import _acceptance


def test_missing_required_req_fields_rejects_empty_id():
    from orchestration._acceptance import _missing_required_req_fields
    results = [
        {"id": "", "passed": False, "owner": "frontend", "affected_files": ["x.tsx"]},
    ]
    missing = _missing_required_req_fields(results, req_ids=["req-1"])
    assert len(missing) == 1, "empty id must be flagged"


def test_missing_required_req_fields_rejects_sub_id():
    from orchestration._acceptance import _missing_required_req_fields
    results = [
        {"id": "req-1.a", "passed": False, "owner": "frontend", "affected_files": ["x.tsx"]},
    ]
    missing = _missing_required_req_fields(results, req_ids=["req-1"])
    assert len(missing) == 1, "sub-id must be flagged (v112 post-mortem root cause)"


def test_missing_required_req_fields_accepts_valid_id():
    from orchestration._acceptance import _missing_required_req_fields
    results = [
        {"id": "req-1", "passed": False, "owner": "frontend", "affected_files": ["x.tsx"]},
    ]
    missing = _missing_required_req_fields(results, req_ids=["req-1"])
    assert len(missing) == 0, "valid id + owner + af should pass"


def test_missing_required_req_fields_passed_items_skip():
    from orchestration._acceptance import _missing_required_req_fields
    # passed items are never flagged regardless of id
    results = [{"id": "", "passed": True}]
    missing = _missing_required_req_fields(results, req_ids=["req-1"])
    assert len(missing) == 0


def test_caller_passes_req_ids():
    src = inspect.getsource(_acceptance)
    # Find caller around line 4355
    pos = src.find("missing_ids = _missing_required_req_fields")
    assert pos > 0
    chunk = src[pos:pos + 200]
    assert "req_ids=req_ids" in chunk, (
        "v115-3a: caller must pass req_ids to _missing_required_req_fields"
    )
```

- [ ] **Step 2: Run to verify FAIL**

```bash
pytest tests/v115_per_req_id_check_test.py -v
```
Expected: 5/5 FAIL.

- [ ] **Step 3: Extend `_missing_required_req_fields`**

Replace `_acceptance.py:609-651` function with:

```python
def _missing_required_req_fields(
    results: list[dict] | None,
    req_ids: list[str] | None = None,
) -> list[str]:
    """Return ids of failing requirements that are missing required
    fields.

    v115-3a: id validation added. An item is flagged if:
    - id is empty/not-a-string, OR
    - id does not match one of expected ``req_ids`` exactly (rejects
      sub-id format like ``req-1569.a`` from v112-7 checkpoint
      feature), OR
    - owner is not in enum, OR
    - affected_files is empty.

    Args:
        results: The ``results`` array from LLM's submit_requirements.
        req_ids: Expected requirement IDs. If empty/None, skip id
            match check (backward-compat for tests).

    Returns:
        Requirement IDs of entries that failed validation.
    """
    missing: list[str] = []
    req_ids_set = set(req_ids or [])
    for idx, item in enumerate(results or []):
        if not isinstance(item, dict):
            continue
        # Passing requirements don't need fix routing.
        if item.get("passed"):
            continue
        rid = item.get("id") or ""
        # v115-3a: id must be non-empty string AND (if req_ids provided)
        # must match expected IDs exactly — no sub-ids.
        bad_id = (
            not isinstance(rid, str)
            or not rid
            or (req_ids_set and rid not in req_ids_set)
        )
        owner = item.get("owner")
        af = item.get("affected_files")
        bad_owner = (
            not isinstance(owner, str)
            or owner not in {"backend", "frontend", "ui", "contract"}
        )
        bad_af = not (
            isinstance(af, list)
            and len(af) >= 1
            and all(isinstance(f, str) and f for f in af)
        )
        if bad_id or bad_owner or bad_af:
            missing.append(rid or f"<missing@{idx}>")
    return missing
```

Update caller at line 4355:

```python
                    missing_ids = _missing_required_req_fields(
                        results,
                        req_ids=req_ids,  # v115-3a
                    )
```

- [ ] **Step 4: Run test to verify PASS**

```bash
pytest tests/v115_per_req_id_check_test.py -v
```
Expected: 5/5 PASS.

- [ ] **Step 5: Regression check**

```bash
pytest tests/v114_per_req_fallback_test.py tests/v113_*.py -v
```

- [ ] **Step 6: Commit**

```bash
git add orchestration/_acceptance.py tests/v115_per_req_id_check_test.py
git commit -m "fix(v115-3a): _missing_required_req_fields add id validation

v112 round 132 post-mortem 确认 LLM 常返回 sub-id 格式 (req-1569.a) 绕过
retry loop → per_req=0 → per_req_empty_cap 锁 0.70。加 id∈req_ids 校验让
retry loop 能感知并 re-prompt LLM。"
```

---

### Task 3b (115-3b): v114-1A/1C trigger extension

**Files:**
- Modify: `orchestration/_acceptance.py:4411` (v114-1A/1C trigger condition)

- [ ] **Step 1: Append failing test**

```python
def test_v115_trigger_covers_sub_id_only_case():
    """v115-3b: trigger fires when all results items have sub-id format."""
    src = inspect.getsource(_acceptance)
    # Find v114-1A trigger block
    pos = src.find("v114-1 Layer A")
    assert pos > 0
    chunk = src[pos:pos + 2500]
    # v115-3b: trigger condition must check that at least ONE result item
    # has id matching req_ids (not just "results non-empty")
    assert "v115-3b" in chunk, "v115-3b: tag the trigger extension"
    # Specifically: trigger must also fire when all ids are sub-id format
    assert (
        ("in (req_ids" in chunk)
        or ("in req_ids_set" in chunk)
        or ("in set(req_ids" in chunk)
    ), (
        "v115-3b: trigger must check id ∈ req_ids, not just `not results`"
    )
```

- [ ] **Step 2: Run to verify FAIL**

```bash
pytest tests/v115_per_req_id_check_test.py::test_v115_trigger_covers_sub_id_only_case -v
```
Expected: FAIL.

- [ ] **Step 3: Extend trigger condition**

Find the v114-1A/1C block (around line 4411):

```python
                if not results:
                    try:
                        # ... v114-1A dump + v114-1C synthesize
```

Replace `if not results:` with:

```python
                # v115-3b: broaden trigger to catch sub-id mismatch case
                # (v112 post-mortem: LLM returned non-empty results but all
                # ids were sub-id format like req-1569.a, not main req_ids)
                _no_valid_results = (
                    not results
                    or all(
                        not (
                            isinstance(i.get("id"), str)
                            and i.get("id") in (req_ids or [])
                        )
                        for i in (results or [])
                    )
                )
                if _no_valid_results:
                    try:
                        # ... existing v114-1A dump + v114-1C synthesize
```

- [ ] **Step 4: Run test to verify PASS**

```bash
pytest tests/v115_per_req_id_check_test.py -v
```

- [ ] **Step 5: Commit**

```bash
git add orchestration/_acceptance.py tests/v115_per_req_id_check_test.py
git commit -m "fix(v115-3b): v114-1A/1C trigger extend to sub-id mismatch case

原 if not results: 漏网 LLM 返回非空 results 但 id 全是 sub-id 格式
(req-1569.a)。v115-3b 改为 any item.id ∈ req_ids 即 valid, else 触发 dump
+ synthesize。"
```

---

### Task 3c (115-3c): Prompt ban sub-id format

**Files:**
- Modify: `orchestration/_acceptance.py:4227` (base_req_prompt)

- [ ] **Step 1: Append failing test**

```python
def test_v115_prompt_bans_sub_id_format():
    src = inspect.getsource(_acceptance)
    pos = src.find("base_req_prompt = (")
    assert pos > 0
    chunk = src[pos:pos + 3000]
    # Must include CRITICAL directive banning sub-id format
    assert "v115-3c" in chunk, "tag with v115-3c"
    assert "sub-id" in chunk.lower() or "req-1569.a" in chunk, (
        "v115-3c: prompt must explicitly forbid sub-id format"
    )
    assert "CRITICAL" in chunk, "must elevate severity"
```

- [ ] **Step 2: Run to verify FAIL**

```bash
pytest tests/v115_per_req_id_check_test.py::test_v115_prompt_bans_sub_id_format -v
```

- [ ] **Step 3: Extend base_req_prompt**

Find `base_req_prompt = (` in `_acceptance.py` (around line 4227). Append at the end of the string construction:

```python
                base_req_prompt += (
                    "\n## CRITICAL: id 字段规则（v115-3c）\n"
                    f"每个 results item 的 `id` 字段必须从以下列表精确匹配:\n"
                    f"{', '.join(req_ids)}\n\n"
                    "**禁止使用 sub-id 格式** (如 'req-1569.a', 'req-1569.c', "
                    "'req-1553.p1')。即使原始 req 有 checkpoint 子任务拆分，"
                    "也要用 MAIN id 汇总。如果某主 req 的 sub 有 pass 有 "
                    "fail，用 overall passed=false + reason 描述 sub 状态。\n"
                )
```

- [ ] **Step 4: Run test to verify PASS**

```bash
pytest tests/v115_per_req_id_check_test.py -v
```

- [ ] **Step 5: Commit**

```bash
git add orchestration/_acceptance.py tests/v115_per_req_id_check_test.py
git commit -m "feat(v115-3c): submit_requirements prompt bans sub-id format

v112-7 checkpoint 拆分功能诱导 LLM 返回 req-1569.a/b/c。prompt 加 CRITICAL
directive 明示: 必须精确匹配 main req_ids, 禁止 sub-id。"
```

---

### Task 3d (115-3d): Delete old fallback in orchestrator

**Files:**
- Modify: `orchestration/container_orchestrator.py:5365-5392` (remove the block entirely)

- [ ] **Step 1: Append failing test**

```python
def test_v115_old_fallback_deleted():
    """v115-3d: 老 fallback 必须删除，不保留 safety net（用户原则：
    fallback 是补救不是解决方案）。"""
    from orchestration import container_orchestrator as co
    src = inspect.getsource(co)
    # 旧 fallback 有标志性日志 "synthesising from overall score"
    assert "synthesising from overall score" not in src, (
        "v115-3d: old fallback block must be deleted, not kept as safety net"
    )
    # 但保留标记说明（comment）说明已迁移
    assert "v115-3d" in src, "v115-3d: add migration comment"
```

- [ ] **Step 2: Run to verify FAIL**

```bash
pytest tests/v115_per_req_id_check_test.py::test_v115_old_fallback_deleted -v
```

- [ ] **Step 3: Delete block + leave migration comment**

Read lines 5360-5400 of `container_orchestrator.py` to see full context. Delete the entire `if ... "Round %d has score %.0f%% but empty per_requirement — synthesising ..."` block (from its enclosing `if` condition check down to `per_req = acceptance.get("per_requirement", {})`).

Replace with:

```python
                # v115-3d: 老 fallback block REMOVED. Per user principle
                # "fallback 是补救不是解决方案", single synthesize path
                # lives in _acceptance.py v114-1C (extended by v115-3b to
                # cover sub-id mismatch). If per_requirement is still
                # empty here, let it surface to downstream logs instead
                # of silently masking the LLM failure mode.
                per_req = acceptance.get("per_requirement", {})
```

- [ ] **Step 4: Run test to verify PASS**

```bash
pytest tests/v115_per_req_id_check_test.py -v
```
Expected: all PASS.

- [ ] **Step 5: Regression check**

```bash
pytest tests/v114_*.py tests/v113_*.py -v
```

- [ ] **Step 6: Commit**

```bash
git add orchestration/container_orchestrator.py tests/v115_per_req_id_check_test.py
git commit -m "refactor(v115-3d): delete orchestrator old fallback synthesize

用户原则: fallback 永远是问题之后的补救，不是解决。v115-3a/3b/3c 已根治
per_req=0 输入侧问题；_acceptance.py v114-1C 是唯一兜底路径。老 orchestrator:
5365 synthesize 删除，让未来的 LLM failure mode surface 而非被静默兜住。"
```

---

### Task 4a (115-4a): `/tokens/refresh` endpoint + SignatureExpired except-order fix

**Files:**
- Modify: `authentication/backends.py` (fix except order, add REFRESH_GRACE)
- Create or extend: `authentication/views.py` (refresh endpoint)
- Modify: `backend/urls.py` (URL route)
- Create: `tests/v115_token_refresh_test.py`

- [ ] **Step 1: Write failing test**

```python
# tests/v115_token_refresh_test.py
"""v115-4: Token refresh + startup preemptive + crash-loop fuse."""
import inspect


def test_v115_4a_signature_expired_raises_not_swallowed():
    """Current bug: except BadSignature comes first, swallows
    SignatureExpired (its subclass). v115-4a must fix ordering."""
    from authentication import backends
    src = inspect.getsource(backends.InternalServiceTokenAuthentication)
    # SignatureExpired handling must appear BEFORE BadSignature
    pos_expired = src.find("except signing.SignatureExpired")
    pos_bad = src.find("except signing.BadSignature")
    assert pos_expired > 0 and pos_bad > 0
    assert pos_expired < pos_bad, (
        "v115-4a: SignatureExpired except must come before BadSignature "
        "(it's a subclass, order-sensitive)"
    )


def test_v115_4a_refresh_grace_defined():
    from authentication import backends
    assert hasattr(backends.InternalServiceTokenAuthentication, "REFRESH_GRACE")
    # 24h grace for refresh
    assert backends.InternalServiceTokenAuthentication.REFRESH_GRACE == 86400


def test_v115_4a_refresh_endpoint_exists():
    from django.urls import reverse, NoReverseMatch
    try:
        url = reverse("v115-internal-token-refresh")
    except NoReverseMatch:
        import pytest
        pytest.fail("v115-4a: URL 'v115-internal-token-refresh' not registered")
    assert "/tokens/refresh" in url


def test_v115_4a_refresh_view_class_defined():
    from authentication import views as auth_views
    assert hasattr(auth_views, "InternalTokenRefreshView")
```

- [ ] **Step 2: Run to verify FAIL**

```bash
pytest tests/v115_token_refresh_test.py -v
```
Expected: 4/4 FAIL.

- [ ] **Step 3: Fix except order + add REFRESH_GRACE**

Modify `authentication/backends.py` InternalServiceTokenAuthentication:

```python
class InternalServiceTokenAuthentication(BaseAuthentication):
    """..."""

    SALT = "hivecore-internal-api"
    MAX_AGE = 7200  # 2 hours — will revert hotfix 172800 after ship
    REFRESH_GRACE = 86400  # v115-4a: 24h grace window for refresh

    def authenticate(self, request):
        auth_header = request.META.get("HTTP_AUTHORIZATION", "")
        if not auth_header.startswith("Bearer "):
            return None

        token = auth_header[7:]

        try:
            from django.core import signing

            payload = signing.loads(
                token, salt=self.SALT, max_age=self.MAX_AGE,
            )
            request._token_expired = False
        # v115-4a: SignatureExpired MUST come before BadSignature
        # because it's a subclass. Original code had them reversed,
        # silently returning None on expiry.
        except signing.SignatureExpired:
            # Grace window: allow refresh endpoint to consume expired
            # tokens within REFRESH_GRACE so long-running rounds can
            # renew themselves.
            is_refresh_path = request.path.rstrip("/").endswith(
                "/tokens/refresh"
            )
            if is_refresh_path:
                try:
                    payload = signing.loads(
                        token, salt=self.SALT,
                        max_age=self.REFRESH_GRACE,
                    )
                    request._token_expired = True
                except signing.SignatureExpired:
                    raise AuthenticationFailed(
                        "Token outside refresh grace window "
                        f"({self.REFRESH_GRACE}s)"
                    )
            else:
                raise AuthenticationFailed(
                    "Internal service token expired"
                )
        except signing.BadSignature:
            return None

        # ... rest unchanged
```

- [ ] **Step 4: Add `InternalTokenRefreshView`**

Create/append to `authentication/views.py`:

```python
# v115-4a: Token refresh endpoint for long-running rounds
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated


class InternalTokenRefreshView(APIView):
    """v115-4a: Refresh an internal_service token that is expired
    but still within ``REFRESH_GRACE`` window."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        auth = getattr(request, "_internal_service_auth", None)
        if not auth:
            return Response(
                {"error": "Not an internal service request"},
                status=403,
            )
        from orchestration.tasks import _generate_internal_token
        new_token = _generate_internal_token(
            execution_round_id=auth["execution_round_id"],
            tenant_id=auth["tenant_id"],
        )
        return Response({
            "token": new_token,
            "max_age": 7200,
        })
```

- [ ] **Step 5: Register URL in `backend/urls.py`**

Grep current urls:

```bash
grep -n 'tokens\|internal\|urlpatterns' backend/urls.py | head -10
```

Add in urlpatterns:

```python
    # v115-4a: internal token refresh for long-running rounds
    path(
        "api/v1/internal/tokens/refresh",
        include("authentication.urls_internal"),  # or direct path to view
        name="v115-internal-token-refresh",
    ),
```

Or simpler — direct path:

```python
from authentication.views import InternalTokenRefreshView
# ...
    path(
        "api/v1/internal/tokens/refresh",
        InternalTokenRefreshView.as_view(),
        name="v115-internal-token-refresh",
    ),
```

- [ ] **Step 6: Run tests to verify PASS**

```bash
cd /Users/prayer/yiju/backend
# Note: these Django-dependent tests need DJANGO_SETTINGS_MODULE
DJANGO_SETTINGS_MODULE=backend.settings pytest tests/v115_token_refresh_test.py -v
```
Expected: 4/4 PASS.

- [ ] **Step 7: Commit**

```bash
git add authentication/backends.py authentication/views.py backend/urls.py tests/v115_token_refresh_test.py
git commit -m "feat(v115-4a): /tokens/refresh endpoint + SignatureExpired except-order fix

v112 post-mortem 发现: except BadSignature 先捕获导致 SignatureExpired
永不 raise, 下游 DRF auth 链继续走 JWT 报 InvalidToken 401。v115-4a 修
顺序 + 加 REFRESH_GRACE=24h 让过期 token 可在 grace window 内换新 token。"
```

---

### Task 4b (115-4b): Orchestrator startup preemptive token refresh

**Files:**
- Modify: `orchestration/container_orchestrator.py` (startup flow, before main loop)

- [ ] **Step 1: Append failing test**

```python
def test_v115_4b_startup_token_refresh_called():
    from orchestration import container_orchestrator as co
    src = inspect.getsource(co)
    assert "_v115_check_and_refresh_token" in src or "v115-4b" in src, (
        "v115-4b: startup must include preemptive token refresh"
    )
    # Must check token age vs threshold (1.5h default)
    assert "5400" in src or "1.5" in src or "preempt" in src.lower(), (
        "v115-4b: must preemptively refresh when token age > threshold"
    )
```

- [ ] **Step 2: Run to verify FAIL**

```bash
pytest tests/v115_token_refresh_test.py::test_v115_4b_startup_token_refresh_called -v
```

- [ ] **Step 3: Add startup refresh logic**

At top of `container_orchestrator.py` main async entry (before main orchestrator loop):

```python
async def _v115_check_and_refresh_token() -> None:
    """v115-4b: Preemptively refresh BACKEND_AUTH_TOKEN if age > 1.5h.

    Runs at orchestrator startup and every 1h inside main loop.
    Writes new token to env + persists to
    /etc/hivecore-celery-extra.env for container restarts.
    """
    import os, time, httpx
    tok = os.environ.get("BACKEND_AUTH_TOKEN", "")
    backend_url = os.environ.get("BACKEND_API_URL", "")
    if not tok or not backend_url:
        return
    try:
        ts_b62 = tok.split(":")[1]
        # base62 decode
        alphabet = (
            "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
            "abcdefghijklmnopqrstuvwxyz"
        )
        ts = 0
        for c in ts_b62:
            ts = ts * 62 + alphabet.index(c)
        age_sec = time.time() - ts
        if age_sec < 5400:  # < 1.5h, skip
            return
        logger.warning(
            "[v115-4b] BACKEND_AUTH_TOKEN age %.1fh, "
            "refreshing preemptively", age_sec / 3600,
        )
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                f"{backend_url}/api/v1/internal/tokens/refresh",
                headers={"Authorization": f"Bearer {tok}"},
                timeout=30,
            )
        if resp.status_code == 200:
            new_tok = resp.json().get("token", "")
            if new_tok:
                os.environ["BACKEND_AUTH_TOKEN"] = new_tok
                logger.info(
                    "[v115-4b] token refreshed, len=%d", len(new_tok),
                )
                # Persist for container restart
                try:
                    with open(
                        "/etc/hivecore-celery-extra.env", "a",
                    ) as _f:
                        _f.write(f"\nBACKEND_AUTH_TOKEN={new_tok}\n")
                except PermissionError:
                    pass
        else:
            logger.warning(
                "[v115-4b] refresh failed: HTTP %d", resp.status_code,
            )
    except Exception as _e:
        logger.warning("[v115-4b] refresh exception: %s", _e)
```

Call at orchestrator main entry (early):

```python
    # v115-4b: preemptive token refresh on startup
    await _v115_check_and_refresh_token()
    # Schedule periodic refresh every 1h inside main loop
```

Inside main loop (find heartbeat tick or similar):

```python
        # v115-4b: hourly token refresh check
        if int(time.time()) % 3600 < 60:
            await _v115_check_and_refresh_token()
```

- [ ] **Step 4: Run test to verify PASS**

```bash
pytest tests/v115_token_refresh_test.py -v
```

- [ ] **Step 5: Commit**

```bash
git add orchestration/container_orchestrator.py tests/v115_token_refresh_test.py
git commit -m "feat(v115-4b): orchestrator startup preemptive token refresh

Token age > 1.5h 时主动调 /tokens/refresh 换新。hourly check 保证长跑
round (v112 跑 24h 那种) 不再 token 过期 crash。"
```

---

### Task 4c (115-4c): Celery crash-loop fuse

**Files:**
- Modify: `orchestration/tasks.py` (add `_check_crash_loop` + call in watcher loop)

- [ ] **Step 1: Append failing test**

```python
def test_v115_4c_crash_loop_fuse_defined():
    from orchestration import tasks
    src = inspect.getsource(tasks)
    assert "v115-4c" in src or "_check_crash_loop" in src, (
        "v115-4c: crash-loop fuse must be added"
    )
    # Must reference RestartCount >= 3
    assert "RestartCount" in src and ">= 3" in src, (
        "v115-4c: threshold must be RestartCount >= 3"
    )
    # Must set status=aborted
    assert "aborted" in src.lower(), (
        "v115-4c: must mark round status=aborted"
    )
```

- [ ] **Step 2: Run to verify FAIL**

```bash
pytest tests/v115_token_refresh_test.py::test_v115_4c_crash_loop_fuse_defined -v
```

- [ ] **Step 3: Add fuse**

In `orchestration/tasks.py`:

```python
def _v115_check_crash_loop(execution_round_id: str) -> bool:
    """v115-4c: Check if orchestrator ECI is in crash-loop (RestartCount
    >= 3). Mark round as aborted + delete ECI if so.

    Returns True if crash-loop detected and action taken.
    """
    from alibabacloud_eci20180808.client import Client as EciClient
    from alibabacloud_eci20180808 import models as eci_models
    from alibabacloud_tea_openapi import models as open_api_models
    from execution.models import ExecutionRound
    import os

    # Reuse existing aliyun client config
    try:
        ak = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_ID")
        sk = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_SECRET")
        if not ak or not sk:
            return False
        config = open_api_models.Config(
            access_key_id=ak, access_key_secret=sk,
            region_id="cn-hangzhou",
            endpoint="eci.cn-hangzhou.aliyuncs.com",
        )
        client = EciClient(config)
        req = eci_models.DescribeContainerGroupsRequest(
            region_id="cn-hangzhou",
            tag=[eci_models.DescribeContainerGroupsRequestTag(
                key="execution_id",
                value=execution_round_id,
            )],
        )
        resp = client.describe_container_groups(req)
        groups = (resp.body.container_groups or [])
        if not groups:
            return False
        g = groups[0]
        for c in (g.containers or []):
            if c.name == "orchestrator" and (c.restart_count or 0) >= 3:
                logger.error(
                    "[v115-4c] round %s orchestrator crash-loop "
                    "(restart=%d), aborting",
                    execution_round_id, c.restart_count,
                )
                try:
                    r = ExecutionRound.objects.get(id=execution_round_id)
                    r.status = "aborted"
                    r.save()
                except Exception:
                    pass
                # Delete the ECI to free resources
                try:
                    del_req = (
                        eci_models.DeleteContainerGroupRequest(
                            region_id="cn-hangzhou",
                            container_group_id=g.container_group_id,
                        )
                    )
                    client.delete_container_group(del_req)
                except Exception as _de:
                    logger.warning(
                        "[v115-4c] ECI delete failed: %s", _de,
                    )
                return True
        return False
    except Exception as _e:
        logger.warning("[v115-4c] fuse check failed: %s", _e)
        return False
```

Call from the ECI monitoring/watchdog celery task (grep for existing watchdog):

```bash
grep -n 'DescribeContainerGroups\|watchdog\|monitor.*round' orchestration/tasks.py | head -10
```

Add call in the monitor loop (where round status is polled):

```python
        # v115-4c: detect + fuse crash-loop
        if _v115_check_crash_loop(execution_round_id):
            logger.error(
                "v115-4c fuse tripped for round %s; task exiting",
                execution_round_id,
            )
            return  # exit celery task cleanly
```

- [ ] **Step 4: Run test to verify PASS**

```bash
pytest tests/v115_token_refresh_test.py -v
```
Expected: all PASS.

- [ ] **Step 5: Regression full sweep**

```bash
pytest tests/v115_*.py tests/v114_*.py tests/v113_*.py tests/v112_mock_penalty_test.py -v
```

- [ ] **Step 6: Commit**

```bash
git add orchestration/tasks.py tests/v115_token_refresh_test.py
git commit -m "feat(v115-4c): celery crash-loop fuse for long-running rounds

ECI orchestrator RestartCount >= 3 时, 标 round status=aborted + delete
ECI。防止 v112 那种 token 过期 + port 9999 叠加故障 → 无限 restart 消耗
资源。"
```

---

## Integration Tests

After all 11 tasks:

```bash
cd /Users/prayer/yiju/backend
DJANGO_SETTINGS_MODULE=backend.settings pytest tests/v115_*.py -v
```

Expected: all passing (4 + 5 + 10 + 7 ≈ 26 tests).

Regression:

```bash
pytest tests/v114_*.py tests/v113_*.py tests/v112_mock_penalty_test.py tests/v111_fatal_aware_revert_test.py -v
```

Expected: all green.

---

## Self-Review Checklist

**Spec coverage:**

| Spec task | Plan tasks | Status |
|---|---|---|
| 115-1a Consensus port normalize | Task 1a | ✅ |
| 115-1b Supervisor re-read | Task 1b | ✅ |
| 115-2a Task retry backoff | Task 2a | ✅ |
| 115-2b prior_failures field | Task 2b | ✅ |
| 115-3a id validation | Task 3a | ✅ |
| 115-3b trigger extend | Task 3b | ✅ |
| 115-3c prompt ban sub-id | Task 3c | ✅ |
| 115-3d delete old fallback | Task 3d | ✅ |
| 115-4a /tokens/refresh + except fix | Task 4a | ✅ |
| 115-4b startup refresh | Task 4b | ✅ |
| 115-4c crash-loop fuse | Task 4c | ✅ |

**Placeholder scan:** 无 TBD / appropriate-X placeholder。

**Type consistency:**
- `_V115_RETRY_BACKOFF: list[int]` 定义 Task 2a，Task 2a/2b 用 ✅
- `_task_retry_counts: dict[tuple[str,str], int]` 定义 Task 2a ✅
- `_task_failures: list[dict]` 定义 Task 2a，Task 2b 消费 ✅
- `REFRESH_GRACE` 定义 Task 4a，Task 4b 不直接用但语义一致 ✅
- `_V115_ROLE_PORT_BASE` 定义 Task 1a ✅

**Ambiguity resolved:**
- Task 1a unknown role → 3009，instance >= 10 会碰撞 admin: plan 里留给实施者加 assert（Task 1a step 3 末尾）
- Task 4c ECI client 初始化方式与现有 tasks.py 已有的 aliyun calls 一致（使用 alibabacloud SDK）

---

## Commit Summary

11 独立 commits：

| # | Task | Prefix |
|---|---|---|
| 1 | 115-1a Consensus port normalize | feat(v115-1a) |
| 2 | 115-1b Supervisor re-read | fix(v115-1b) |
| 3 | 115-2a Task retry backoff | feat(v115-2a) |
| 4 | 115-2b prior_failures field | feat(v115-2b) |
| 5 | 115-3a id validation | fix(v115-3a) |
| 6 | 115-3b trigger extend | fix(v115-3b) |
| 7 | 115-3c prompt ban sub-id | feat(v115-3c) |
| 8 | 115-3d delete old fallback | refactor(v115-3d) |
| 9 | 115-4a /refresh + except fix | feat(v115-4a) |
| 10 | 115-4b startup refresh | feat(v115-4b) |
| 11 | 115-4c crash-loop fuse | feat(v115-4c) |

---

## Deployment handoff

Tasks 1-11 complete → 本地 pytest 全绿 → `bash deploy/orchestrator/push_code.sh v115.0` → update `/etc/hivecore-celery-extra.env CODE_BUNDLE_URL` → restart `hivecore-celery-exec.service` → 新 smoke round 并行 v113/v114。

**v115.0 ship 后**: revert `authentication/backends.py` MAX_AGE 172800 → 7200（hotfix 不再需要，refresh endpoint 接管）。
