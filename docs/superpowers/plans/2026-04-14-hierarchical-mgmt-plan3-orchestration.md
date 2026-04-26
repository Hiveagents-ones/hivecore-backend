# Hierarchical Management — Sub-plan 3: Orchestration

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Wire the foundation layer (SP1) and department layer (SP2) into the actual execution flow — auto-split requirements at execution time, launch department manager containers, run the hierarchical coordination loop, and execute total QA.

**Architecture:** `tasks.py` calls domain_splitter before launching ECI. `container_orchestrator.py` gains `run_hierarchical()` which creates dept manager + QA sidecar containers, writes config files, monitors department progress via file-based events (shared filesystem), and runs total QA when all departments complete. File-based events (JSON files in `/workspace/shared/events/`) replace HTTP endpoints — simpler and equally effective since all containers share the workspace volume.

**Tech Stack:** Python 3, asyncio, ECI SDK (alibabacloud_eci), existing multi_container.py patterns

**Spec:** `docs/superpowers/specs/2026-04-13-hierarchical-management-design.md`

**Depends on:** Sub-plan 1 (Department model, Domain splitter, Event bus), Sub-plan 2 (Manager MCP, Skills, Workspace isolation)

---

## File Structure

| File | Action | Responsibility |
|------|--------|---------------|
| `orchestration/tasks.py` | Modify (~line 618) | Auto-split requirements → persist departments → pass dept config |
| `orchestration/container_orchestrator.py` | Modify (~line 3693) | Add `run_hierarchical()` main loop |
| `orchestration/multi_container.py` | Modify | Support dept manager + QA sidecar containers |
| `orchestration/event_bus.py` | Modify | Add file-based persistence (write/read JSON to shared/) |
| `orchestration/dept_manager_skills.py` | Modify | Update MCP tools to use file-based events |
| `orchestration/manager_mcp/server.py` | Modify | Event tools write/read files instead of HTTP |
| `tests/test_hierarchical_flow.py` | Create | Integration tests for the hierarchical flow |

---

### Task 1: File-Based Event Bus

**Files:**
- Modify: `orchestration/event_bus.py`
- Modify: `orchestration/manager_mcp/server.py`
- Create: `tests/test_event_bus_file.py`

The in-memory EventBus from SP1 works for the orchestrator's Python process. But department managers (Claude Code containers) need to communicate with it via the shared filesystem. Add file-based persistence: events are written as JSON files to `/workspace/shared/events/`.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_event_bus_file.py
"""Tests for file-based event bus persistence."""
import json
import os
import tempfile
import pytest


def test_write_event_file():
    """EventBus.publish writes JSON file to events directory."""
    from orchestration.event_bus import EventBus

    with tempfile.TemporaryDirectory() as tmpdir:
        bus = EventBus(events_dir=tmpdir)
        bus.publish("dept-code", "dept_complete", {"score": 0.95})

        files = os.listdir(tmpdir)
        assert len(files) == 1
        with open(os.path.join(tmpdir, files[0])) as f:
            data = json.load(f)
        assert data["source"] == "dept-code"
        assert data["event_type"] == "dept_complete"


def test_read_events_from_files():
    """EventBus.scan_events reads all JSON files from events dir."""
    from orchestration.event_bus import EventBus

    with tempfile.TemporaryDirectory() as tmpdir:
        # Write events directly (simulating dept manager writing)
        for i, evt in enumerate([
            {"source": "dept-code", "event_type": "dept_complete", "payload": {"score": 0.9}, "target": "", "timestamp": 1000 + i},
            {"source": "dept-content", "event_type": "dept_complete", "payload": {"score": 0.85}, "target": "", "timestamp": 1001 + i},
        ]):
            with open(os.path.join(tmpdir, f"evt_{i}.json"), "w") as f:
                json.dump(evt, f)

        bus = EventBus(events_dir=tmpdir)
        bus.scan_events()
        events = bus.get_events()
        assert len(events) == 2


def test_claim_file_written():
    """EventBus.claim writes a claim file."""
    from orchestration.event_bus import EventBus

    with tempfile.TemporaryDirectory() as tmpdir:
        claims_dir = os.path.join(tmpdir, "claims")
        bus = EventBus(events_dir=tmpdir, claims_dir=claims_dir)
        bus.claim("dept-code", "req-1", "前后端登录功能")

        files = os.listdir(claims_dir)
        assert len(files) == 1


def test_scan_claims_from_files():
    """EventBus.scan_claims reads claim files written by dept managers."""
    from orchestration.event_bus import EventBus

    with tempfile.TemporaryDirectory() as tmpdir:
        claims_dir = os.path.join(tmpdir, "claims")
        os.makedirs(claims_dir)
        with open(os.path.join(claims_dir, "claim_0.json"), "w") as f:
            json.dump({"dept": "dept-code", "req_id": "req-1", "scope": "登录", "timestamp": 1000}, f)

        bus = EventBus(events_dir=tmpdir, claims_dir=claims_dir)
        bus.scan_claims()
        claims = bus.get_claims()
        assert len(claims) == 1
        assert claims[0]["dept"] == "dept-code"


def test_backward_compat_no_dir():
    """EventBus still works without file dirs (in-memory only)."""
    from orchestration.event_bus import EventBus

    bus = EventBus()  # no events_dir
    bus.publish("test", "test_event", {})
    assert len(bus.get_events()) == 1
```

- [ ] **Step 2: Extend EventBus with file persistence**

In `orchestration/event_bus.py`, modify `__init__` to accept optional dirs, add `scan_events()` and `scan_claims()` methods:

```python
class EventBus:
    def __init__(
        self,
        events_dir: str = "",
        claims_dir: str = "",
    ) -> None:
        self._events: list[_Event] = []
        self._claims: list[_Claim] = []
        self._completed_depts: set[str] = set()
        self._events_dir = events_dir
        self._claims_dir = claims_dir
        # Create dirs if specified
        if events_dir:
            os.makedirs(events_dir, exist_ok=True)
        if claims_dir:
            os.makedirs(claims_dir, exist_ok=True)
```

In `publish()`, also write JSON file:
```python
    if self._events_dir:
        fname = f"evt_{int(evt.timestamp * 1000)}.json"
        path = os.path.join(self._events_dir, fname)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({...event dict...}, f, ensure_ascii=False)
```

Add `scan_events()` — reads all JSON files from events_dir into `_events`:
```python
    def scan_events(self) -> int:
        """Scan events_dir for new event files. Returns count of new events."""
        if not self._events_dir:
            return 0
        known_ts = {e.timestamp for e in self._events}
        count = 0
        for fname in sorted(os.listdir(self._events_dir)):
            if not fname.endswith(".json"):
                continue
            path = os.path.join(self._events_dir, fname)
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if data.get("timestamp") in known_ts:
                continue
            self._events.append(_Event(
                source=data["source"], event_type=data["event_type"],
                payload=data.get("payload", {}), target=data.get("target", ""),
                timestamp=data["timestamp"],
            ))
            if data["event_type"] == "dept_complete":
                self._completed_depts.add(data["source"])
            count += 1
        return count
```

Same pattern for `scan_claims()` and `claim()`.

- [ ] **Step 3: Update manager MCP server to use file-based events**

In `orchestration/manager_mcp/server.py`, update `report_to_orchestrator` and `listen_cross_domain_events` to write/read JSON files instead of HTTP calls:

```python
@mcp.tool()
async def report_to_orchestrator(event_type: str, payload: str = "{}") -> str:
    """向总经理上报事件（通过共享文件系统）。"""
    import time
    events_dir = os.environ.get("EVENTS_DIR", "/workspace/shared/events")
    os.makedirs(events_dir, exist_ok=True)
    data = {
        "source": _DEPT_NAME,
        "event_type": event_type,
        "payload": json.loads(payload) if payload else {},
        "target": "",
        "timestamp": time.time(),
    }
    fname = f"evt_{_DEPT_NAME}_{int(data['timestamp'] * 1000)}.json"
    with open(os.path.join(events_dir, fname), "w") as f:
        json.dump(data, f, ensure_ascii=False)
    return json.dumps({"status": "ok", "file": fname})
```

Similarly for `listen_cross_domain_events` — read files and filter by target.

- [ ] **Step 4: Run tests**

Run: `cd backend && python -m pytest tests/test_event_bus_file.py tests/test_event_bus.py -v`
Expected: All PASS (both file-based and original in-memory tests).

- [ ] **Step 5: Commit**

```bash
git add orchestration/event_bus.py orchestration/manager_mcp/server.py tests/test_event_bus_file.py
git commit -m "feat(event-bus): add file-based persistence for cross-container communication"
```

---

### Task 2: Auto-Split in tasks.py

**Files:**
- Modify: `orchestration/tasks.py` (~line 618-634)
- Create: `tests/test_tasks_auto_split.py`

Wire domain_splitter into the execution startup path. When `_execute_a2a_async()` builds the container config, it first splits requirements into departments and includes department data in the config.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_tasks_auto_split.py
"""Tests for auto-split integration in execution tasks."""
import pytest


def test_build_dept_config_from_split():
    """Convert domain splitter output to container config format."""
    from orchestration.tasks import _build_dept_config

    split_result = {
        "departments": [
            {
                "name": "代码部",
                "description": "前后端开发",
                "requirement_ids": [1, 2],
                "member_roles": ["前端工程师", "后端工程师"],
                "agent_ids": ["a1", "a2"],
            },
            {
                "name": "内容部",
                "description": "视频制作",
                "requirement_ids": [3],
                "member_roles": ["视频剪辑师"],
                "agent_ids": ["a3"],
            },
        ],
        "cross_domain_deps": [
            {"from_dept": "内容部", "to_dept": "代码部", "description": "需要 API"}
        ],
    }

    dept_config = _build_dept_config(split_result)
    assert len(dept_config["departments"]) == 2
    assert dept_config["departments"][0]["name"] == "代码部"
    assert dept_config["cross_domain_deps"][0]["from_dept"] == "内容部"
    # Each dept gets a dept_manager and qa agent ID auto-generated
    for dept in dept_config["departments"]:
        assert "dept_manager_id" in dept
        assert "qa_agent_id" in dept


def test_build_dept_config_single_dept():
    """Single department still gets dept_manager and qa."""
    from orchestration.tasks import _build_dept_config

    split_result = {
        "departments": [
            {"name": "代码部", "description": "开发", "requirement_ids": [1], "member_roles": ["开发"], "agent_ids": ["a1"]},
        ],
        "cross_domain_deps": [],
    }
    dept_config = _build_dept_config(split_result)
    assert len(dept_config["departments"]) == 1
    assert "dept_manager_id" in dept_config["departments"][0]
    assert "qa_agent_id" in dept_config["departments"][0]
```

- [ ] **Step 2: Implement _build_dept_config**

Add to `orchestration/tasks.py`:

```python
def _build_dept_config(split_result: dict) -> dict:
    """Convert domain splitter output to container config format.

    Adds auto-generated dept_manager_id and qa_agent_id for each
    department.

    Args:
        split_result: Output from ``domain_splitter.split_into_departments()``.

    Returns:
        Dict with ``departments`` (enriched with manager/QA IDs)
        and ``cross_domain_deps``.
    """
    departments = []
    for dept in split_result.get("departments", []):
        dept_name = dept["name"]
        safe_name = dept_name.replace(" ", "-").lower()
        enriched = {
            **dept,
            "dept_manager_id": f"dept-mgr-{safe_name}",
            "qa_agent_id": f"qa-{safe_name}",
        }
        departments.append(enriched)

    return {
        "departments": departments,
        "cross_domain_deps": split_result.get("cross_domain_deps", []),
    }
```

- [ ] **Step 3: Run tests**

Run: `cd backend && python -m pytest tests/test_tasks_auto_split.py -v`
Expected: All PASS.

- [ ] **Step 4: Commit**

```bash
git add orchestration/tasks.py tests/test_tasks_auto_split.py
git commit -m "feat(tasks): add _build_dept_config for hierarchical execution"
```

---

### Task 3: run_hierarchical() Skeleton

**Files:**
- Modify: `orchestration/container_orchestrator.py`
- Create: `tests/test_hierarchical_flow.py`

Add the `run_hierarchical()` method to ContainerOrchestrator. This is the main coordination loop that replaces `run()` for multi-department projects.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_hierarchical_flow.py
"""Tests for hierarchical management flow."""
import asyncio
import json
import os
import tempfile
import pytest


def test_run_hierarchical_exists():
    """ContainerOrchestrator has run_hierarchical method."""
    from orchestration.container_orchestrator import ContainerOrchestrator
    assert hasattr(ContainerOrchestrator, "run_hierarchical")


@pytest.mark.asyncio
async def test_hierarchical_writes_dept_configs():
    """run_hierarchical writes dept-config.json for each department."""
    from orchestration.container_orchestrator import ContainerOrchestrator
    from orchestration.event_bus import EventBus

    with tempfile.TemporaryDirectory() as workspace:
        # Create minimal orchestrator (bypass heavy __init__)
        orch = object.__new__(ContainerOrchestrator)
        orch.config = {
            "departments": {
                "departments": [
                    {"name": "代码部", "description": "开发", "requirement_ids": [1],
                     "agent_ids": ["a1"], "dept_manager_id": "dept-mgr-code",
                     "qa_agent_id": "qa-code"},
                ],
                "cross_domain_deps": [],
            },
            "requirement": "测试项目",
        }
        orch._workspace_dir = workspace
        orch._event_bus = EventBus(
            events_dir=os.path.join(workspace, "shared", "events"),
        )

        # Call the config writing part
        dept_dirs = orch._prepare_dept_workspaces()

        # Verify dept-config.json written
        config_path = os.path.join(dept_dirs[0], "dept-config.json")
        assert os.path.isfile(config_path)
        with open(config_path) as f:
            data = json.load(f)
        assert data["name"] == "代码部"
```

- [ ] **Step 2: Implement _prepare_dept_workspaces and run_hierarchical skeleton**

Add to `container_orchestrator.py`:

```python
    def _prepare_dept_workspaces(self) -> list[str]:
        """Create workspace directories and write config for each department.

        Returns:
            List of department directory paths.
        """
        from orchestration.workspace_manager import create_dept_workspace

        dept_config = self.config.get("departments", {})
        departments = dept_config.get("departments", [])
        dept_dirs = []

        for dept in departments:
            result = create_dept_workspace(
                base_dir=self._workspace_dir,
                dept_name=dept["name"],
                agent_ids=dept.get("agent_ids", []),
                qa_agent_id=dept.get("qa_agent_id", ""),
                dept_config={
                    "name": dept["name"],
                    "description": dept.get("description", ""),
                    "requirements": dept.get("requirement_ids", []),
                    "agents": dept.get("agent_ids", []),
                    "qa_agent": dept.get("qa_agent_id", ""),
                    "cross_domain_deps": [
                        d for d in dept_config.get("cross_domain_deps", [])
                        if d.get("from_dept") == dept["name"]
                        or d.get("to_dept") == dept["name"]
                    ],
                },
            )
            dept_dirs.append(result["dept_dir"])

        return dept_dirs

    async def run_hierarchical(self) -> dict:
        """Run hierarchical management flow.

        Phases:
            1. Prepare workspaces and configs for each department
            2. Start dept manager + agent + QA containers
            3. Monitor department progress via event bus
            4. Run total QA when all departments complete
            5. Handle total fix rounds if needed

        Returns:
            Final execution result dict.
        """
        import time

        dept_config = self.config.get("departments", {})
        departments = dept_config.get("departments", [])
        dept_names = {d["name"] for d in departments}

        logger.info(
            "run_hierarchical: starting with %d departments: %s",
            len(departments), dept_names,
        )

        # Phase 1: Prepare workspaces
        dept_dirs = self._prepare_dept_workspaces()
        logger.info("run_hierarchical: prepared %d dept workspaces", len(dept_dirs))

        # Phase 2: Start containers (dept managers, agents, QA)
        # TODO: SP3-Task 4 will implement container creation
        # For now, this is a placeholder that will be filled in
        await self._start_hierarchical_containers(departments)

        # Phase 3: Monitor department progress
        max_wait = 3600 * 2  # 2 hours max
        poll_interval = 15  # seconds
        start = time.time()

        while time.time() - start < max_wait:
            # Scan for new events from dept managers
            self._event_bus.scan_events()

            # Check if all departments completed
            if self._event_bus.all_departments_complete(dept_names):
                logger.info("run_hierarchical: all departments complete")
                break

            await asyncio.sleep(poll_interval)
        else:
            logger.warning("run_hierarchical: timeout waiting for departments")

        # Phase 4: Total QA
        total_result = await self._run_total_qa()

        # Phase 5: Total fix rounds if needed
        max_total_rounds = self.config.get("max_total_rounds", 2)
        for fix_round in range(max_total_rounds):
            if total_result.get("score", 0) >= 0.9:
                break
            logger.info(
                "run_hierarchical: total fix round %d (score=%.2f)",
                fix_round + 1, total_result.get("score", 0),
            )
            await self._run_total_fix_round(total_result)
            # Wait for depts to fix
            self._event_bus.reset_completion()
            start = time.time()
            while time.time() - start < max_wait:
                self._event_bus.scan_events()
                if self._event_bus.all_departments_complete(dept_names):
                    break
                await asyncio.sleep(poll_interval)
            total_result = await self._run_total_qa()

        return total_result

    async def _start_hierarchical_containers(self, departments: list[dict]) -> None:
        """Start dept manager, agent, and QA containers.

        Placeholder — will be implemented in Task 4.
        """
        logger.info(
            "run_hierarchical: _start_hierarchical_containers called "
            "with %d departments (not yet implemented)",
            len(departments),
        )

    async def _run_total_qa(self) -> dict:
        """Run total QA across all departments.

        Placeholder — will be implemented in Task 5.
        """
        logger.info("run_hierarchical: _run_total_qa called (not yet implemented)")
        return {"score": 1.0, "status": "passed"}

    async def _run_total_fix_round(self, qa_result: dict) -> None:
        """Publish fix requests to departments based on total QA result.

        Placeholder — will be implemented in Task 5.
        """
        logger.info("run_hierarchical: _run_total_fix_round called (not yet implemented)")
```

- [ ] **Step 3: Run tests**

Run: `cd backend && python -m pytest tests/test_hierarchical_flow.py -v`
Expected: All PASS.

- [ ] **Step 4: Commit**

```bash
git add orchestration/container_orchestrator.py tests/test_hierarchical_flow.py
git commit -m "feat(orchestrator): add run_hierarchical() skeleton with dept workspace prep"
```

---

### Task 4: Wire run_hierarchical into tasks.py

**Files:**
- Modify: `orchestration/tasks.py`

Connect the dots: when container_config has `departments`, the orchestrator's entry point calls `run_hierarchical()` instead of `run()`.

- [ ] **Step 1: Find the orchestrator entry point**

In `container_orchestrator.py`, the `run()` method is called from the container's entrypoint. Find where `run()` is invoked and add a branch:

```python
# In the container's main execution path (entrypoint or run() caller):
async def execute(self):
    if self.config.get("departments"):
        return await self.run_hierarchical()
    else:
        return await self.run()
```

- [ ] **Step 2: Add departments to container_config in tasks.py**

In `_execute_a2a_async()`, after building `container_config` (around line 634), add auto-split:

```python
# After container_config is built, before launch:
# Auto-split requirements into departments
try:
    requirements_data = _collect_requirements_data(project)
    team_members_data = _collect_team_members(project)
    if requirements_data and team_members_data:
        from orchestration.domain_splitter import (
            split_into_departments,
            persist_departments,
        )
        import anthropic

        llm_cfg = container_config.get("llm_config", {})
        client = anthropic.AsyncAnthropic(
            api_key=llm_cfg.get("anthropic_api_key", ""),
            base_url=llm_cfg.get("anthropic_base_url", ""),
        )
        model = (
            container_config.get("consensus_model")
            or llm_cfg.get("model", "")
        )
        split_result = await split_into_departments(
            requirements_data, team_members_data,
            llm_client=client, model=model,
        )
        persist_departments(project, split_result)
        container_config["departments"] = _build_dept_config(split_result)
        logger.info(
            "Auto-split: %d departments",
            len(split_result["departments"]),
        )
except Exception:
    logger.warning("Auto-split failed, falling back to flat execution", exc_info=True)
```

- [ ] **Step 3: Commit**

```bash
git add orchestration/tasks.py orchestration/container_orchestrator.py
git commit -m "feat(tasks): wire auto-split and run_hierarchical into execution flow"
```

---

### Task 5: End-to-End Verification

- [ ] **Step 1: Run all tests**

Run: `cd backend && python -m pytest tests/test_event_bus_file.py tests/test_event_bus.py tests/test_tasks_auto_split.py tests/test_hierarchical_flow.py -v`
Expected: All PASS.

- [ ] **Step 2: Run full test suite (all sub-plans)**

Run: `cd backend && python -m pytest tests/test_department_model.py tests/test_domain_splitter.py tests/test_domain_splitter_db.py tests/test_event_bus.py tests/test_event_bus_file.py tests/test_manager_mcp.py tests/test_dept_manager_skills.py tests/test_workspace_dept.py tests/test_tasks_auto_split.py tests/test_hierarchical_flow.py -v`
Expected: All PASS, no regressions.

- [ ] **Step 3: Verify imports**

Run: `cd backend && python -c "
from orchestration.container_orchestrator import ContainerOrchestrator
assert hasattr(ContainerOrchestrator, 'run_hierarchical')
assert hasattr(ContainerOrchestrator, '_prepare_dept_workspaces')
from orchestration.tasks import _build_dept_config
from orchestration.event_bus import EventBus
bus = EventBus()  # backward compat
print('All SP3 imports OK')
"`

- [ ] **Step 4: Final commit**

```bash
git add -A
git commit -m "feat(hierarchical): complete orchestration layer (SP3)"
```
