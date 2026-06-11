# 验收阶段实时演播厅 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把"验收阶段"从静态报告升级为实时演播厅 — 会议室下抽屉自动展开,5 幕剧叙事 (prep/code+api/ux/scoring/report),用户作为纯观众实时看 LLM 裁判过程,中途刷新可 backfill。

**Architecture:** 后端在现有 SSE 事件上加 `phase` + `inner_round` 字段,新增 `screenshot_captured` 事件类型,复用 Redis history list 实现 backfill REST。前端在 RoundTableMeeting 内挂载 `AcceptanceDrawer` 抽屉组件(90vh slide-up),用 `useAcceptanceData` hook (REST hydrate + SSE 增量)驱动 5 幕状态机。

**Tech Stack:**
- Backend: Django + DRF + Centrifugo + Redis + S3 (`upload_to_s3` from `execution.storage`); pytest
- Frontend: React 18 + TypeScript + Vite + Ant Design + Centrifuge.js; vitest + @testing-library/react

**Workspace:** yisui-staging beta 分支(`backend/` + `frontend/` 各自 git repo)。

**Total Phases:** 8 (A→H) · **~22 tasks** · 估时 5.5 天

---

## Phase A — 后端 phase + inner_round 字段透传 (~0.5 天)

### Task A1: SSEBridge.on_agent_status / on_tool_event 加 phase + inner_round 参数

**Files:**
- Modify: `backend/orchestration/sse_bridge.py` (around line 66 for `on_agent_status`, line 258 for `on_tool_event`)
- Test: `backend/tests/sse_bridge_phase_field_test.py` (create)

- [ ] **Step 1: Write the failing test**

```python
# backend/tests/sse_bridge_phase_field_test.py
"""Verify SSEBridge.on_agent_status and on_tool_event transmit phase + inner_round."""
from unittest.mock import MagicMock

from orchestration.sse_bridge import SSEBridge


def test_on_agent_status_passes_phase_and_inner_round():
    bridge = SSEBridge(
        execution_round_id="rid-1", project_id="pid-1", tenant_id="tid-1",
    )
    # Replace _publish with a spy so we can inspect what it was called with
    bridge._publish = MagicMock()

    bridge.on_agent_status(
        node_id="accept-main",
        agent_role="验收验证",
        state="working",
        message="[验收验证] [thinking]hello",
        phase="acceptance_prep",
        inner_round=2,
    )

    # First call: agent_started (one-shot). Second call: agent_thinking_delta.
    calls = bridge._publish.call_args_list
    assert any(
        call.args[0] == "agent_thinking_delta"
        and call.args[1].get("phase") == "acceptance_prep"
        and call.args[1].get("inner_round_number") == 2
        for call in calls
    ), f"Expected thinking_delta with phase + inner_round, got: {calls}"


def test_on_tool_event_passes_phase_and_inner_round():
    bridge = SSEBridge(
        execution_round_id="rid-1", project_id="pid-1", tenant_id="tid-1",
    )
    bridge._publish = MagicMock()

    bridge.on_tool_event(
        node_id="accept-main", agent_role="验收验证",
        tool_name="browser_click", desc="立即购买",
        subtype="tool_call", success=True,
        phase="acceptance_ux", inner_round=3,
    )

    calls = bridge._publish.call_args_list
    assert calls, "Expected at least one _publish call"
    args = calls[0].args[1]
    assert args.get("phase") == "acceptance_ux"
    assert args.get("inner_round_number") == 3


def test_phase_and_inner_round_default_to_empty():
    """Pre-existing callers without phase/inner_round still work."""
    bridge = SSEBridge(
        execution_round_id="rid-1", project_id="pid-1", tenant_id="tid-1",
    )
    bridge._publish = MagicMock()
    bridge.on_agent_status(
        node_id="agent-1", agent_role="Builder", state="working",
        message="[Builder] [thinking]x",
    )
    calls = bridge._publish.call_args_list
    delta_call = next(
        c for c in calls if c.args[0] == "agent_thinking_delta"
    )
    assert delta_call.args[1].get("phase") == ""
    assert delta_call.args[1].get("inner_round_number") == 0
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /Users/prayer/yiju/yisui-staging/backend && pytest tests/sse_bridge_phase_field_test.py -v`
Expected: FAIL with `TypeError: on_agent_status() got an unexpected keyword argument 'phase'`

- [ ] **Step 3: Update SSEBridge.on_agent_status signature**

In `backend/orchestration/sse_bridge.py`, around line 66, change:

```python
def on_agent_status(
    self,
    node_id: str,
    agent_role: str,
    state: str,
    message: str = "",
    phase: str = "",            # NEW
    inner_round: int = 0,       # NEW
) -> None:
```

Inside the method, every `self._publish(<type>, {<data>})` call gets two new keys merged into the data dict:

```python
self._publish("agent_thinking_delta", {
    "execution_round_id": self.execution_round_id,
    "agent_name": resolved,
    "delta": delta[:2000],
    "node_id": node_id,
    "phase": phase,                           # NEW
    "inner_round_number": inner_round,        # NEW
})
```

Repeat for `agent_started`, `tool_called`, `tool_result` publishes inside `on_agent_status`.

- [ ] **Step 4: Update SSEBridge.on_tool_event signature**

Around line 258, change signature:

```python
def on_tool_event(
    self,
    node_id: str,
    agent_role: str,
    tool_name: str,
    desc: str,
    subtype: str = "tool_call",
    success: bool = True,
    phase: str = "",            # NEW
    inner_round: int = 0,       # NEW
) -> None:
```

Merge `"phase": phase` and `"inner_round_number": inner_round` into every `self._publish(...)` data dict inside.

- [ ] **Step 5: Run tests to verify pass**

Run: `cd /Users/prayer/yiju/yisui-staging/backend && pytest tests/sse_bridge_phase_field_test.py -v`
Expected: PASS (3/3)

- [ ] **Step 6: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git add orchestration/sse_bridge.py tests/sse_bridge_phase_field_test.py
git commit -m "feat(sse): add phase and inner_round params to SSEBridge events"
```

---

### Task A2: ContainerOrchestrator.on_agent_status / on_tool_event 加 phase + inner_round

**Files:**
- Modify: `backend/orchestration/container_orchestrator.py:2047` (`on_agent_status`), line 2180 (`on_tool_event`)
- Test: `backend/tests/container_orchestrator_phase_field_test.py` (create)

- [ ] **Step 1: Write the failing test**

```python
# backend/tests/container_orchestrator_phase_field_test.py
"""Verify ContainerOrchestrator's SSE methods transmit phase + inner_round."""
from unittest.mock import MagicMock

from orchestration.container_orchestrator import ContainerOrchestrator


def _make_orch():
    """Construct an orchestrator with minimal stubs."""
    orch = ContainerOrchestrator.__new__(ContainerOrchestrator)
    orch.execution_round_id = "rid-1"
    orch.project_id = "pid-1"
    orch.tenant_id = "tid-1"
    orch._started_agents = set()
    orch._publish = MagicMock()
    return orch


def test_orchestrator_on_agent_status_passes_phase_and_inner_round():
    orch = _make_orch()
    orch._resolve_name = lambda role: role
    orch.on_agent_status(
        node_id="accept-main",
        agent_role="验收验证",
        state="working",
        message="[验收验证] [thinking]x",
        phase="acceptance_code",
        inner_round=1,
    )
    delta_calls = [
        c for c in orch._publish.call_args_list
        if c.args[0] == "agent_thinking_delta"
    ]
    assert delta_calls, "Expected an agent_thinking_delta publish"
    data = delta_calls[0].args[1]
    assert data["phase"] == "acceptance_code"
    assert data["inner_round_number"] == 1


def test_orchestrator_on_tool_event_passes_phase_and_inner_round():
    orch = _make_orch()
    orch._resolve_name = lambda role: role
    orch.on_tool_event(
        node_id="accept-main", agent_role="验收验证",
        tool_name="browser_click", desc="x",
        subtype="tool_call", success=True,
        phase="acceptance_ux", inner_round=2,
    )
    calls = orch._publish.call_args_list
    assert calls, "Expected publish"
    data = calls[0].args[1]
    assert data["phase"] == "acceptance_ux"
    assert data["inner_round_number"] == 2
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /Users/prayer/yiju/yisui-staging/backend && pytest tests/container_orchestrator_phase_field_test.py -v`
Expected: FAIL with `TypeError: on_agent_status() got an unexpected keyword argument 'phase'`

- [ ] **Step 3: Update ContainerOrchestrator.on_agent_status signature**

In `backend/orchestration/container_orchestrator.py` around line 2047, change signature to add `phase: str = ""` and `inner_round: int = 0`. Merge both keys into every `_publish` data dict inside the method body (search for `self._publish(` inside `on_agent_status` and add the two keys to each).

```python
def on_agent_status(
    self,
    node_id: str,
    agent_role: str,
    state: str,
    message: str = "",
    phase: str = "",            # NEW
    inner_round: int = 0,       # NEW
) -> None:
    # ... existing body ...
    # Add to each _publish data dict:
    #   "phase": phase,
    #   "inner_round_number": inner_round,
```

- [ ] **Step 4: Update ContainerOrchestrator.on_tool_event signature (line 2180)**

Same pattern:

```python
def on_tool_event(
    self, node_id, agent_role, tool_name, desc,
    subtype="tool_call", success=True,
    phase: str = "",            # NEW
    inner_round: int = 0,       # NEW
) -> None:
    # ... add phase + inner_round_number to every _publish data dict ...
```

- [ ] **Step 5: Run tests to verify pass**

Run: `cd /Users/prayer/yiju/yisui-staging/backend && pytest tests/container_orchestrator_phase_field_test.py -v`
Expected: PASS (2/2)

- [ ] **Step 6: Run regression on existing acceptance tests to ensure no break**

Run: `cd /Users/prayer/yiju/yisui-staging/backend && pytest tests/ -k acceptance -v --tb=short`
Expected: all existing acceptance tests still pass

- [ ] **Step 7: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git add orchestration/container_orchestrator.py tests/container_orchestrator_phase_field_test.py
git commit -m "feat(orchestrator): add phase and inner_round params to ContainerOrchestrator SSE methods"
```

---

### Task A3: AcceptanceValidator.__init__ 接受 current_inner_round; 实例化点传值

**Files:**
- Modify: `backend/orchestration/_acceptance.py:1234` (`AcceptanceValidator.__init__`)
- Modify: `backend/orchestration/container_orchestrator.py` (find `AcceptanceValidator(` instantiation, likely in a method that runs each inner round)
- Test: `backend/tests/acceptance_validator_inner_round_test.py` (create)

- [ ] **Step 1: Locate the AcceptanceValidator instantiation site**

Run: `cd /Users/prayer/yiju/yisui-staging/backend && grep -n "AcceptanceValidator(" orchestration/container_orchestrator.py`
Expected: one or two callsites (likely in `_run_acceptance_phase` or similar). Note the line number for Step 4.

- [ ] **Step 2: Write the failing test**

```python
# backend/tests/acceptance_validator_inner_round_test.py
"""Verify AcceptanceValidator carries current_inner_round and exposes it."""
from unittest.mock import MagicMock

from orchestration._acceptance import AcceptanceValidator


def test_acceptance_validator_stores_inner_round():
    av = AcceptanceValidator(
        config={},
        workspace=MagicMock(),
        sse=MagicMock(),
        task_board=MagicMock(global_tasks={}),
        requirement="dummy",
        current_inner_round=3,   # NEW kw-only param
    )
    assert av.current_inner_round == 3


def test_acceptance_validator_defaults_inner_round_to_1():
    av = AcceptanceValidator(
        config={},
        workspace=MagicMock(),
        sse=MagicMock(),
        task_board=MagicMock(global_tasks={}),
        requirement="dummy",
    )
    assert av.current_inner_round == 1
```

- [ ] **Step 3: Run test to verify it fails**

Run: `cd /Users/prayer/yiju/yisui-staging/backend && pytest tests/acceptance_validator_inner_round_test.py -v`
Expected: FAIL with `TypeError: __init__() got an unexpected keyword argument 'current_inner_round'`

- [ ] **Step 4: Update AcceptanceValidator.__init__**

In `backend/orchestration/_acceptance.py` around line 1234, add to `__init__` signature (keep `*` keyword-only after existing args):

```python
def __init__(
    self,
    *,
    config: dict[str, Any],
    workspace: "WorkspaceManager",
    sse: "SSEBridge",
    task_board: Any,
    requirement: str,
    current_inner_round: int = 1,    # NEW
    # ... any other existing kwargs ...
):
    # ... existing init body ...
    self.current_inner_round = current_inner_round
```

- [ ] **Step 5: Update ContainerOrchestrator instantiation site**

At the line you noted in Step 1, change:

```python
validator = AcceptanceValidator(
    config=config,
    workspace=self.workspace,
    sse=self,                          # or self.sse, depending on context
    task_board=self.task_board,
    requirement=self.requirement,
    current_inner_round=self._current_round,   # NEW
)
```

`self._current_round` is the orchestrator's inner-round counter, confirmed at `container_orchestrator.py:16161` and elsewhere.

- [ ] **Step 6: Run tests**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
pytest tests/acceptance_validator_inner_round_test.py -v
pytest tests/ -k acceptance --tb=short
```
Expected: new test PASS, existing acceptance tests unaffected.

- [ ] **Step 7: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git add orchestration/_acceptance.py orchestration/container_orchestrator.py tests/acceptance_validator_inner_round_test.py
git commit -m "feat(acceptance): plumb current_inner_round through AcceptanceValidator"
```

---

### Task A4: _acceptance.py 所有 sse 调用点显式带 phase + inner_round

**Files:**
- Modify: `backend/orchestration/_acceptance.py` — 8 sse callsites
- Test: `backend/tests/acceptance_phase_emission_test.py` (create)

**Callsites and their phase values** (from spec §4.1):

| Line | Function | phase value |
|---|---|---|
| 1668 | failed (preflight) | `acceptance_error` |
| 1968 | _acceptance_roundtable completed | `acceptance_done` |
| 1973 | _acceptance_roundtable failed | `acceptance_error` |
| 2681 | _run_prep_phase start | `acceptance_prep` |
| 3337 | _run_validation_phase start | `acceptance_prep` (transition) |
| 3438 | _run_code_validation start | `acceptance_code` |
| 3540 | _run_api_validation start | `acceptance_api` |
| 3680 | _run_ux_validation start | `acceptance_ux` |
| 3880 | _run_ux_validation re-emit | `acceptance_ux` |
| 5287, 5302 | _parse_stream_event thinking | (param-passed) |
| 5313, 5342 | _parse_stream_event tool | (param-passed) |

- [ ] **Step 1: Write the failing test**

```python
# backend/tests/acceptance_phase_emission_test.py
"""Verify _run_prep_phase emits the SSE event with phase='acceptance_prep'."""
import asyncio
from unittest.mock import MagicMock

import pytest

from orchestration._acceptance import AcceptanceValidator


@pytest.mark.asyncio
async def test_prep_phase_sse_carries_acceptance_prep():
    sse = MagicMock()
    av = AcceptanceValidator(
        config={"skip_acceptance": False},
        workspace=MagicMock(list_files=lambda d: []),
        sse=sse,
        task_board=MagicMock(global_tasks={}),
        requirement="dummy",
        current_inner_round=2,
    )
    # Stub the heavy LLM-driven work — we only care the first SSE fires correctly
    av._auto_install_deps = MagicMock(return_value=asyncio.sleep(0))
    av._check_playwright = MagicMock(return_value=asyncio.sleep(0, result="ok"))
    av._run_prep_phase = AcceptanceValidator._run_prep_phase.__get__(av)

    # Inject a stub Claude runner — return empty result.
    # Patch the import inside _run_prep_phase if needed; otherwise call
    # the SSE emission directly.
    # Simplified: just check that the first SSE call after instantiation
    # would have phase='acceptance_prep'. We invoke prep:
    try:
        await av._run_prep_phase({}, "file_list", "artifact_desc", max_turns=1)
    except Exception:
        pass  # We expect failures inside; SSE call should have happened first.

    # Inspect: first sse.on_agent_status call should carry phase='acceptance_prep'
    # and inner_round=2.
    prep_calls = [
        c for c in sse.on_agent_status.call_args_list
        if c.kwargs.get("phase") == "acceptance_prep"
        and c.kwargs.get("inner_round") == 2
    ]
    assert prep_calls, (
        f"Expected an on_agent_status call with phase='acceptance_prep' "
        f"and inner_round=2, got: {sse.on_agent_status.call_args_list}"
    )
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /Users/prayer/yiju/yisui-staging/backend && pytest tests/acceptance_phase_emission_test.py -v`
Expected: FAIL (current `_run_prep_phase` does not pass phase/inner_round to sse)

- [ ] **Step 3: Update all 8+ sse callsites in `_acceptance.py`**

For each callsite listed in the table above, add `phase=<value>` and `inner_round=self.current_inner_round` to the kwargs. Example for line 2681:

```python
self.sse.on_agent_status(
    self._ACCEPT_NODE, self._ACCEPT_AGENT, "working",
    message="验收准备：分析项目并搭建验证环境...",
    phase="acceptance_prep",
    inner_round=self.current_inner_round,
)
```

For `_parse_stream_event` (lines 5287, 5302, 5313, 5342), the method needs the phase passed in. Modify its signature:

```python
def _parse_stream_event(
    self, evt, text_chunks, node_id, agent_name,
    phase: str = "",         # NEW
):
    # ... in the body, pass phase to sse calls:
    self.sse.on_agent_status(
        node_id, agent_name, "working",
        message=f"[{agent_name}] [thinking]{content[:300]}",
        phase=phase,
        inner_round=self.current_inner_round,
    )
    # ... same for tool_event calls ...
```

Then update every call to `_parse_stream_event(...)` in this file to pass the right phase value (e.g., inside `_run_code_validation` pass `phase="acceptance_code"`).

- [ ] **Step 4: Run new test + regression**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
pytest tests/acceptance_phase_emission_test.py -v
pytest tests/ -k acceptance --tb=short
```
Expected: new test PASS; existing acceptance tests still pass.

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git add orchestration/_acceptance.py tests/acceptance_phase_emission_test.py
git commit -m "feat(acceptance): tag all acceptance SSE events with phase and inner_round"
```

---

## Phase B — Screenshot pipeline (~1 天)

### Task B1: `_make_screenshot_key` 工具函数

**Files:**
- Modify: `backend/orchestration/_acceptance.py` (add module-level helper near other private helpers, e.g., after line 200)
- Test: `backend/tests/acceptance_screenshot_key_test.py` (create)

- [ ] **Step 1: Write the failing test**

```python
# backend/tests/acceptance_screenshot_key_test.py
"""Verify S3 key construction for acceptance screenshots."""
import re

from orchestration._acceptance import _make_screenshot_key


def test_screenshot_key_format():
    key = _make_screenshot_key("round-abc-123", inner_round=2, ts=1716500000.0)
    assert key == "acceptance/round-abc-123/inner_2/screenshot_1716500000000.png"


def test_screenshot_key_increasing_ts_orders_lexicographically():
    """Two keys with different ts should sort in time order."""
    k1 = _make_screenshot_key("rid", 1, ts=1716500000.0)
    k2 = _make_screenshot_key("rid", 1, ts=1716500001.5)
    assert k1 < k2


def test_screenshot_key_pattern():
    key = _make_screenshot_key("xyz", 5, ts=1.0)
    assert re.match(r"acceptance/xyz/inner_5/screenshot_\d+\.png", key)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /Users/prayer/yiju/yisui-staging/backend && pytest tests/acceptance_screenshot_key_test.py -v`
Expected: FAIL with `ImportError: cannot import name '_make_screenshot_key'`

- [ ] **Step 3: Add the helper**

In `backend/orchestration/_acceptance.py`, add (place after the existing module-level helpers, ~line 200):

```python
def _make_screenshot_key(round_id: str, inner_round: int, ts: float) -> str:
    """Build the S3 key for an acceptance UX screenshot.

    Args:
        round_id (`str`):
            Execution round UUID.
        inner_round (`int`):
            Current inner round (1-based).
        ts (`float`):
            Unix timestamp (seconds, fractional ok).

    Returns:
        `str`:
            S3 key like ``acceptance/{round_id}/inner_{N}/screenshot_{ts_ms}.png``.
    """
    ts_ms = int(ts * 1000)
    return f"acceptance/{round_id}/inner_{inner_round}/screenshot_{ts_ms}.png"
```

- [ ] **Step 4: Run test to verify pass**

Run: `cd /Users/prayer/yiju/yisui-staging/backend && pytest tests/acceptance_screenshot_key_test.py -v`
Expected: PASS (3/3)

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git add orchestration/_acceptance.py tests/acceptance_screenshot_key_test.py
git commit -m "feat(acceptance): add _make_screenshot_key helper for UX screenshots"
```

---

### Task B2: 改 `_parse_stream_event` 解析 image block → S3 → 发 screenshot_captured

**Files:**
- Modify: `backend/orchestration/_acceptance.py:5279` (`_parse_stream_event`)
- Test: `backend/tests/acceptance_screenshot_emit_test.py` (create)

- [ ] **Step 1: Write the failing test**

```python
# backend/tests/acceptance_screenshot_emit_test.py
"""Verify _parse_stream_event extracts image block, uploads to S3, emits screenshot_captured."""
import base64
from unittest.mock import MagicMock, patch

from orchestration._acceptance import AcceptanceValidator


def _make_av(execution_round_id="rid-1", inner_round=2):
    av = AcceptanceValidator.__new__(AcceptanceValidator)
    av.sse = MagicMock()
    av.sse._publish = MagicMock()
    av.sse.execution_round_id = execution_round_id
    av.current_inner_round = inner_round
    av._ACCEPT_NODE = "accept-main"
    av._ACCEPT_AGENT = "验收验证"
    return av


def test_image_block_uploads_to_s3_and_emits_event():
    av = _make_av()
    png_bytes = b"\x89PNG\r\n\x1a\nfake"
    image_block = {
        "type": "image",
        "source": {"type": "base64", "data": base64.b64encode(png_bytes).decode()},
    }
    evt = {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "content": [image_block]}]},
    }

    with patch("orchestration._acceptance.upload_to_s3") as mock_upload:
        mock_upload.return_value = True  # boolean per execution.storage.upload_to_s3
        av._parse_stream_event(
            evt, text_chunks=[],
            node_id="accept-main", agent_name="验收验证",
            phase="acceptance_ux",
        )

    # Upload was called with png bytes
    assert mock_upload.called, "upload_to_s3 should have been called"
    args, kwargs = mock_upload.call_args
    # signature: upload_to_s3(content, s3_key, content_type)
    assert args[0] == png_bytes
    assert args[1].startswith("acceptance/rid-1/inner_2/screenshot_")
    assert args[1].endswith(".png")
    assert args[2] == "image/png"

    # SSE screenshot_captured event was published
    publishes = [
        c for c in av.sse._publish.call_args_list
        if c.args[0] == "screenshot_captured"
    ]
    assert publishes, "Expected a screenshot_captured publish"
    data = publishes[0].args[1]
    assert data["phase"] == "acceptance_ux"
    assert data["node_id"] == "accept-main"
    assert data["inner_round_number"] == 2
    assert data["url"].startswith("acceptance/rid-1/inner_2/screenshot_")


def test_non_image_blocks_do_not_trigger_upload():
    av = _make_av()
    evt = {
        "type": "user",
        "message": {
            "content": [
                {"type": "tool_result", "content": "plain text result"},
            ],
        },
    }
    with patch("orchestration._acceptance.upload_to_s3") as mock_upload:
        av._parse_stream_event(
            evt, text_chunks=[],
            node_id="accept-main", agent_name="验收验证",
            phase="acceptance_ux",
        )
    assert not mock_upload.called


def test_s3_upload_failure_does_not_raise():
    """Screenshot upload is fire-and-forget; errors must not break validation."""
    av = _make_av()
    image_block = {
        "type": "image",
        "source": {"type": "base64", "data": base64.b64encode(b"x").decode()},
    }
    evt = {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "content": [image_block]}]},
    }
    with patch(
        "orchestration._acceptance.upload_to_s3",
        side_effect=RuntimeError("S3 down"),
    ):
        av._parse_stream_event(
            evt, text_chunks=[],
            node_id="accept-main", agent_name="验收验证",
            phase="acceptance_ux",
        )
    # No exception raised
    # No screenshot_captured event published
    publishes = [
        c for c in av.sse._publish.call_args_list
        if c.args[0] == "screenshot_captured"
    ]
    assert not publishes
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /Users/prayer/yiju/yisui-staging/backend && pytest tests/acceptance_screenshot_emit_test.py -v`
Expected: FAIL (current `_parse_stream_event` ignores image blocks)

- [ ] **Step 3: Add the screenshot extraction logic**

At the top of `backend/orchestration/_acceptance.py`, add the import:

```python
import base64
import time
from execution.storage import upload_to_s3
```

In `_parse_stream_event` (around line 5320, inside the `elif evt_type == "user"` branch where `tool_result` blocks are handled), add image extraction **before** the existing text aggregation:

```python
elif evt_type == "user" and evt.get("message"):
    content = evt["message"].get("content", [])
    for block in content:
        if (
            isinstance(block, dict)
            and block.get("type") == "tool_result"
        ):
            tr_content = block.get("content", "")
            # NEW: extract image blocks for screenshot pipeline
            if isinstance(tr_content, list):
                for b in tr_content:
                    if (
                        isinstance(b, dict)
                        and b.get("type") == "image"
                    ):
                        src = b.get("source", {})
                        if src.get("type") == "base64":
                            try:
                                data = base64.b64decode(src.get("data", ""))
                                round_id = getattr(
                                    self.sse, "execution_round_id", "unknown"
                                )
                                key = _make_screenshot_key(
                                    round_id,
                                    self.current_inner_round,
                                    time.time(),
                                )
                                upload_to_s3(data, key, "image/png")
                                self.sse._publish("screenshot_captured", {
                                    "url": key,
                                    "phase": phase or "acceptance_ux",
                                    "node_id": node_id,
                                    "inner_round_number": (
                                        self.current_inner_round
                                    ),
                                    "ts": time.time(),
                                })
                            except Exception:
                                # Fire-and-forget — failures must not break validation
                                pass
            # ... existing text aggregation logic continues ...
```

- [ ] **Step 4: Run new test + regression**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
pytest tests/acceptance_screenshot_emit_test.py -v
pytest tests/ -k acceptance --tb=short
```
Expected: new test PASS (3/3); existing acceptance tests still pass.

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git add orchestration/_acceptance.py tests/acceptance_screenshot_emit_test.py
git commit -m "feat(acceptance): emit screenshot_captured event with S3 url for UX screenshots"
```

---

## Phase C — Backfill REST + history 例外 (~0.5 天)

### Task C1: HISTORY_SKIP_TYPES special-case for accept-main node

**Files:**
- Modify: `backend/orchestration/container_orchestrator.py:1933-1939` (`_publish` history write block)
- Test: `backend/tests/orchestrator_history_acceptance_test.py` (create)

- [ ] **Step 1: Write the failing test**

```python
# backend/tests/orchestrator_history_acceptance_test.py
"""Verify acceptance thinking_delta events ARE written to Redis history list."""
import json
from unittest.mock import MagicMock

from orchestration.container_orchestrator import ContainerOrchestrator


def _make_orch():
    orch = ContainerOrchestrator.__new__(ContainerOrchestrator)
    orch.execution_round_id = "rid-1"
    orch.project_id = "pid-1"
    orch.tenant_id = "tid-1"
    orch._started_agents = set()
    orch._jsonl_file = None
    orch._get_centrifugo = MagicMock(return_value=None)
    return orch


def test_acceptance_thinking_delta_is_persisted_to_history():
    orch = _make_orch()
    redis_mock = MagicMock()
    pipeline_mock = MagicMock()
    redis_mock.pipeline.return_value = pipeline_mock
    orch._get_redis = MagicMock(return_value=redis_mock)

    # Publish a thinking_delta with node_id=accept-main
    orch._publish("agent_thinking_delta", {
        "node_id": "accept-main",
        "agent_name": "验收验证",
        "delta": "hello",
        "phase": "acceptance_prep",
        "inner_round_number": 1,
    })

    # Verify rpush was called on the pipeline
    pipeline_mock.rpush.assert_called_once()
    args = pipeline_mock.rpush.call_args.args
    assert args[0] == "stream_events:rid-1"
    payload = json.loads(args[1])
    assert payload["type"] == "agent_thinking_delta"
    assert payload["data"]["node_id"] == "accept-main"


def test_non_acceptance_thinking_delta_is_NOT_persisted():
    """Regression: ensure non-acceptance thinking_delta is still skipped."""
    orch = _make_orch()
    redis_mock = MagicMock()
    pipeline_mock = MagicMock()
    redis_mock.pipeline.return_value = pipeline_mock
    orch._get_redis = MagicMock(return_value=redis_mock)

    orch._publish("agent_thinking_delta", {
        "node_id": "agent-builder-1",  # normal agent, NOT acceptance
        "agent_name": "Builder",
        "delta": "x",
    })

    pipeline_mock.rpush.assert_not_called()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /Users/prayer/yiju/yisui-staging/backend && pytest tests/orchestrator_history_acceptance_test.py -v`
Expected: FAIL on first test (history skip currently drops all thinking_delta).

- [ ] **Step 3: Update _publish history write logic**

In `backend/orchestration/container_orchestrator.py` around line 1933, replace the existing `if event_type not in self._HISTORY_SKIP_TYPES:` block with:

```python
# Determine whether to write this event to the reconnection history list.
# Acceptance-stage thinking_delta / tool_called are normally high-volume
# and skipped, but the AcceptanceDrawer UI needs backfill to recover state
# after a page refresh — so we special-case node_id == 'accept-main'.
if event_type not in self._HISTORY_SKIP_TYPES:
    write_history = True
elif message["data"].get("node_id") == "accept-main":
    write_history = True
else:
    write_history = False

if write_history:
    history_key = f"stream_events:{self.execution_round_id}"
    pipe = client.pipeline(transaction=False)
    pipe.rpush(history_key, payload)
    pipe.ltrim(history_key, -self._HISTORY_MAX, -1)
    pipe.expire(history_key, self._HISTORY_TTL)
    pipe.execute()
```

- [ ] **Step 4: Run tests + regression**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
pytest tests/orchestrator_history_acceptance_test.py -v
pytest tests/ -k "publish or history" --tb=short
```
Expected: 2/2 PASS; no other regressions.

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git add orchestration/container_orchestrator.py tests/orchestrator_history_acceptance_test.py
git commit -m "feat(orchestrator): persist acceptance SSE events to Redis history for backfill"
```

---

### Task C2: AcceptanceEventsView + URL route

**Files:**
- Modify: `backend/api/views.py` (append AcceptanceEventsView class)
- Modify: `backend/api/urls.py` (add path)
- Test: `backend/tests/acceptance_events_view_test.py` (create)

- [ ] **Step 1: Write the failing test**

```python
# backend/tests/acceptance_events_view_test.py
"""Verify GET /rounds/{id}/acceptance-events filters Redis history by node + inner_round."""
import json
from unittest.mock import MagicMock, patch

from django.test import RequestFactory
import pytest


@pytest.fixture
def factory():
    return RequestFactory()


def _make_payload(node_id="accept-main", inner_round=1, evt_type="agent_thinking_delta", delta="x"):
    return json.dumps({
        "type": evt_type,
        "data": {
            "node_id": node_id,
            "inner_round_number": inner_round,
            "delta": delta,
        },
        "timestamp": "2026-05-24T00:00:00Z",
    })


def test_view_returns_only_acceptance_events_for_requested_inner_round(factory):
    from api.views import AcceptanceEventsView

    raw_events = [
        _make_payload("accept-main", 1, delta="r1-a"),
        _make_payload("accept-main", 2, delta="r2-a"),
        _make_payload("agent-1", 1, delta="non-accept"),
        _make_payload("accept-main", 2, delta="r2-b"),
    ]
    redis_mock = MagicMock()
    redis_mock.lrange.return_value = raw_events

    with patch("api.views._get_redis_client", return_value=redis_mock):
        req = factory.get("/api/v1/rounds/rid-1/acceptance-events/?inner_round=2")
        view = AcceptanceEventsView.as_view()
        resp = view(req, round_id="rid-1")

    assert resp.status_code == 200
    events = resp.data["events"]
    assert len(events) == 2  # only inner_round=2 acceptance events
    deltas = [e["data"]["delta"] for e in events]
    assert deltas == ["r2-a", "r2-b"]


def test_view_returns_empty_when_redis_unavailable(factory):
    from api.views import AcceptanceEventsView

    with patch("api.views._get_redis_client", return_value=None):
        req = factory.get("/api/v1/rounds/rid-1/acceptance-events/?inner_round=1")
        view = AcceptanceEventsView.as_view()
        resp = view(req, round_id="rid-1")

    assert resp.status_code == 200
    assert resp.data["events"] == []


def test_view_default_inner_round_is_1(factory):
    from api.views import AcceptanceEventsView

    raw_events = [_make_payload("accept-main", 1, delta="ok")]
    redis_mock = MagicMock()
    redis_mock.lrange.return_value = raw_events

    with patch("api.views._get_redis_client", return_value=redis_mock):
        req = factory.get("/api/v1/rounds/rid-1/acceptance-events/")
        view = AcceptanceEventsView.as_view()
        resp = view(req, round_id="rid-1")

    assert resp.status_code == 200
    assert len(resp.data["events"]) == 1
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /Users/prayer/yiju/yisui-staging/backend && pytest tests/acceptance_events_view_test.py -v`
Expected: FAIL with `ImportError: cannot import name 'AcceptanceEventsView'`

- [ ] **Step 3: Add the view**

Append to `backend/api/views.py` (near existing view classes):

```python
import json
from rest_framework.views import APIView
from rest_framework.response import Response
from observability.pubsub import _get_redis_client


class AcceptanceEventsView(APIView):
    """Backfill endpoint for AcceptanceDrawer.

    Reads the Redis history list ``stream_events:{round_id}`` and returns
    events whose ``data.node_id == 'accept-main'`` and ``data.inner_round_number``
    matches the query.
    """

    def get(self, request, round_id):
        try:
            inner_round = int(request.query_params.get("inner_round", "1"))
        except (TypeError, ValueError):
            inner_round = 1

        client = _get_redis_client()
        if client is None:
            return Response({"events": []})

        try:
            raw = client.lrange(f"stream_events:{round_id}", 0, -1)
        except Exception:
            return Response({"events": []})

        events = []
        for payload in raw:
            try:
                msg = json.loads(payload)
            except (TypeError, ValueError):
                continue
            data = msg.get("data", {}) or {}
            if data.get("node_id") != "accept-main":
                continue
            if int(data.get("inner_round_number") or 1) != inner_round:
                continue
            events.append(msg)
        return Response({"events": events})
```

- [ ] **Step 4: Add the URL route**

In `backend/api/urls.py`, add:

```python
from api.views import AcceptanceEventsView

urlpatterns += [
    path(
        "rounds/<str:round_id>/acceptance-events/",
        AcceptanceEventsView.as_view(),
        name="acceptance-events",
    ),
]
```

(If `urlpatterns +=` is not the existing pattern, append the `path(...)` line inside the existing `urlpatterns = [ ... ]` list.)

- [ ] **Step 5: Run tests + smoke-check URL resolution**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
pytest tests/acceptance_events_view_test.py -v
python -c "from django.urls import reverse; import django; django.setup(); print(reverse('acceptance-events', args=['rid-1']))"
```

For the second command to work locally you may need to set DJANGO_SETTINGS_MODULE first; skip if env is not configured.

Expected: 3/3 tests PASS; URL resolves to `/api/v1/rounds/rid-1/acceptance-events/`.

- [ ] **Step 6: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git add api/views.py api/urls.py tests/acceptance_events_view_test.py
git commit -m "feat(api): add AcceptanceEventsView for backfill"
```

---

## Phase D — 前端 hook + AcceptanceDrawer 容器 + 路由集成 (~1 天)

### Task D1: phaseMap.ts + types.ts

**Files:**
- Create: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/phaseMap.ts`
- Create: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/types.ts`
- Test: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/phaseMap.test.ts`

- [ ] **Step 1: Write the failing test**

```typescript
// phaseMap.test.ts
import { describe, it, expect } from "vitest";
import { phaseToAct, advanceAct } from "./phaseMap";

describe("phaseToAct", () => {
  it("maps prep to 1", () => expect(phaseToAct("acceptance_prep")).toBe(1));
  it("maps code/api to 2", () => {
    expect(phaseToAct("acceptance_code")).toBe(2);
    expect(phaseToAct("acceptance_api")).toBe(2);
  });
  it("maps ux to 3", () => expect(phaseToAct("acceptance_ux")).toBe(3));
  it("maps scoring to 4", () => expect(phaseToAct("acceptance_scoring")).toBe(4));
  it("maps done/error to 5", () => {
    expect(phaseToAct("acceptance_done")).toBe(5);
    expect(phaseToAct("acceptance_error")).toBe(5);
  });
  it("returns null for unknown phase", () => {
    expect(phaseToAct("random")).toBeNull();
    expect(phaseToAct("")).toBeNull();
  });
});

describe("advanceAct", () => {
  it("advances forward", () => expect(advanceAct(1, 3)).toBe(3));
  it("never goes back", () => expect(advanceAct(3, 1)).toBe(3));
  it("stays put when equal", () => expect(advanceAct(2, 2)).toBe(2));
});
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /Users/prayer/yiju/yisui-staging/frontend && npx vitest run src/pages/RoundTableMeeting/components/AcceptanceDrawer/phaseMap.test.ts`
Expected: FAIL with cannot find module './phaseMap'.

- [ ] **Step 3: Create types.ts**

```typescript
// types.ts
export type ActIndex = 1 | 2 | 3 | 4 | 5;

export interface Screenshot {
  url: string;
  ts: number;
}

export interface ToolCall {
  toolName: string;
  desc: string;
  ts: number;
}

export interface PerReq {
  reqId: string;
  passed: boolean;
  score: number;
  reason?: string;
}

export interface AcceptanceState {
  currentAct: ActIndex;
  prepEvents: { label: string; ok: boolean }[];
  codeStream: string;
  apiStream: string;
  uxStream: string;
  uxScreenshots: Screenshot[];
  currentTool: ToolCall | null;
  scoringStream: string;
  finalScore: number | null;
  perRequirement: PerReq[] | null;
  reportS3Key: string | null;
  status: "running" | "passed" | "failed" | "error";
  backfillReady: boolean;
  reconnecting: boolean;
}

export interface SSEEvent {
  type: string;
  data: {
    node_id?: string;
    phase?: string;
    inner_round_number?: number;
    delta?: string;
    tool_name?: string;
    desc?: string;
    url?: string;
    ts?: number;
    [k: string]: unknown;
  };
  timestamp?: string;
}
```

- [ ] **Step 4: Create phaseMap.ts**

```typescript
// phaseMap.ts
import type { ActIndex } from "./types";

const PHASE_MAP: Record<string, ActIndex> = {
  acceptance_prep: 1,
  acceptance_code: 2,
  acceptance_api: 2,
  acceptance_ux: 3,
  acceptance_scoring: 4,
  acceptance_done: 5,
  acceptance_error: 5,
};

export function phaseToAct(phase: string): ActIndex | null {
  return PHASE_MAP[phase] ?? null;
}

export function advanceAct(current: ActIndex, candidate: ActIndex | null): ActIndex {
  if (candidate === null) return current;
  return (candidate > current ? candidate : current) as ActIndex;
}
```

- [ ] **Step 5: Run tests to verify pass**

Run: `cd /Users/prayer/yiju/yisui-staging/frontend && npx vitest run src/pages/RoundTableMeeting/components/AcceptanceDrawer/phaseMap.test.ts`
Expected: PASS (9/9)

- [ ] **Step 6: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
git add src/pages/RoundTableMeeting/components/AcceptanceDrawer/
git commit -m "feat(acceptance): add phaseMap and types for AcceptanceDrawer"
```

---

### Task D2: useAcceptanceData hook — backfill REST hydrate

**Files:**
- Create: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/useAcceptanceData.ts`
- Create: `frontend/src/api/acceptance.ts` (small REST client wrapper)
- Test: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/useAcceptanceData.test.ts`

- [ ] **Step 1: Write the failing test**

```typescript
// useAcceptanceData.test.ts
import { describe, it, expect, vi, beforeEach } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";
import { useAcceptanceData } from "./useAcceptanceData";

vi.mock("@/api/acceptance", () => ({
  fetchAcceptanceEvents: vi.fn(),
}));

vi.mock("@/api/realtime", () => ({
  getRealtimeClient: vi.fn().mockResolvedValue({}),
  subscribeToChannel: vi.fn().mockReturnValue(() => {}),
  makeChannel: vi.fn((ns, id) => `staging.${ns}:${id}`),
}));

import { fetchAcceptanceEvents } from "@/api/acceptance";

describe("useAcceptanceData backfill", () => {
  beforeEach(() => vi.clearAllMocks());

  it("hydrates state from backfill REST on mount", async () => {
    (fetchAcceptanceEvents as ReturnType<typeof vi.fn>).mockResolvedValue({
      events: [
        {
          type: "agent_thinking_delta",
          data: { node_id: "accept-main", phase: "acceptance_prep", delta: "abc" },
        },
        {
          type: "agent_thinking_delta",
          data: { node_id: "accept-main", phase: "acceptance_code", delta: "def" },
        },
      ],
    });

    const { result } = renderHook(() => useAcceptanceData("rid-1", 1));

    await waitFor(() => expect(result.current.backfillReady).toBe(true));
    // codeStream should contain 'def' because phase=acceptance_code routes to act 2
    expect(result.current.codeStream).toContain("def");
    // currentAct should have advanced to 2 (highest seen phase)
    expect(result.current.currentAct).toBe(2);
  });

  it("starts with backfillReady=false before fetch resolves", async () => {
    (fetchAcceptanceEvents as ReturnType<typeof vi.fn>).mockReturnValue(
      new Promise(() => {})  // never resolve
    );
    const { result } = renderHook(() => useAcceptanceData("rid-1", 1));
    expect(result.current.backfillReady).toBe(false);
  });
});
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /Users/prayer/yiju/yisui-staging/frontend && npx vitest run src/pages/RoundTableMeeting/components/AcceptanceDrawer/useAcceptanceData.test.ts`
Expected: FAIL with cannot find module.

- [ ] **Step 3: Create the REST client wrapper**

```typescript
// frontend/src/api/acceptance.ts
import { apiClient } from "./apiClient";
import type { SSEEvent } from "@/pages/RoundTableMeeting/components/AcceptanceDrawer/types";

export async function fetchAcceptanceEvents(
  roundId: string,
  innerRound: number,
): Promise<{ events: SSEEvent[] }> {
  const resp = await apiClient.get<{ events: SSEEvent[] }>(
    `/rounds/${roundId}/acceptance-events/`,
    { params: { inner_round: innerRound } },
  );
  return resp.data;
}
```

(If `apiClient` is named differently in `frontend/src/api/`, adjust the import — common names: `apiClient`, `api`, `axiosClient`. Check `frontend/src/api/execution.ts` for the pattern actually used in this codebase.)

- [ ] **Step 4: Create the hook (backfill-only first; SSE in next task)**

```typescript
// useAcceptanceData.ts
import { useEffect, useReducer, useRef } from "react";
import { fetchAcceptanceEvents } from "@/api/acceptance";
import type { AcceptanceState, ActIndex, SSEEvent } from "./types";
import { phaseToAct, advanceAct } from "./phaseMap";

const INITIAL: AcceptanceState = {
  currentAct: 1,
  prepEvents: [],
  codeStream: "",
  apiStream: "",
  uxStream: "",
  uxScreenshots: [],
  currentTool: null,
  scoringStream: "",
  finalScore: null,
  perRequirement: null,
  reportS3Key: null,
  status: "running",
  backfillReady: false,
  reconnecting: false,
};

type Action =
  | { type: "ingest"; events: SSEEvent[] }
  | { type: "backfillReady" }
  | { type: "reset" };

function reducer(state: AcceptanceState, action: Action): AcceptanceState {
  if (action.type === "reset") return INITIAL;
  if (action.type === "backfillReady") return { ...state, backfillReady: true };

  let next = state;
  for (const evt of action.events) {
    next = applyEvent(next, evt);
  }
  return next;
}

function applyEvent(state: AcceptanceState, evt: SSEEvent): AcceptanceState {
  const phase = evt.data.phase || "";
  const candidateAct = phaseToAct(phase);
  const currentAct = advanceAct(state.currentAct, candidateAct);

  const next: AcceptanceState = { ...state, currentAct };

  if (evt.type === "agent_thinking_delta") {
    const delta = String(evt.data.delta || "");
    if (candidateAct === 2 && phase === "acceptance_code") {
      next.codeStream = appendCapped(state.codeStream, delta);
    } else if (candidateAct === 2 && phase === "acceptance_api") {
      next.apiStream = appendCapped(state.apiStream, delta);
    } else if (candidateAct === 3) {
      next.uxStream = appendCapped(state.uxStream, delta);
    } else if (candidateAct === 4) {
      next.scoringStream = appendCapped(state.scoringStream, delta);
    }
  } else if (evt.type === "tool_called") {
    next.currentTool = {
      toolName: String(evt.data.tool_name || ""),
      desc: String(evt.data.desc || ""),
      ts: Number(evt.data.ts || Date.now() / 1000),
    };
  } else if (evt.type === "screenshot_captured") {
    const shot = {
      url: String(evt.data.url || ""),
      ts: Number(evt.data.ts || Date.now() / 1000),
    };
    next.uxScreenshots = [...state.uxScreenshots, shot].slice(-5);
  }
  return next;
}

function appendCapped(prev: string, delta: string, cap = 2000): string {
  const combined = prev + delta;
  return combined.length > cap ? combined.slice(combined.length - cap) : combined;
}

export function useAcceptanceData(
  roundId: string,
  innerRound: number,
): AcceptanceState {
  const [state, dispatch] = useReducer(reducer, INITIAL);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    dispatch({ type: "reset" });
    (async () => {
      try {
        const { events } = await fetchAcceptanceEvents(roundId, innerRound);
        if (!mountedRef.current) return;
        dispatch({ type: "ingest", events });
      } catch (err) {
        console.warn("[AcceptanceDrawer] backfill failed", err);
      } finally {
        if (mountedRef.current) dispatch({ type: "backfillReady" });
      }
    })();
    return () => {
      mountedRef.current = false;
    };
  }, [roundId, innerRound]);

  return state;
}
```

- [ ] **Step 5: Run tests to verify pass**

Run: `cd /Users/prayer/yiju/yisui-staging/frontend && npx vitest run src/pages/RoundTableMeeting/components/AcceptanceDrawer/useAcceptanceData.test.ts`
Expected: PASS (2/2)

- [ ] **Step 6: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
git add src/api/acceptance.ts src/pages/RoundTableMeeting/components/AcceptanceDrawer/
git commit -m "feat(acceptance): add useAcceptanceData hook with REST backfill"
```

---

### Task D3: useAcceptanceData hook — SSE subscribe

**Files:**
- Modify: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/useAcceptanceData.ts`
- Test: append to `useAcceptanceData.test.ts`

- [ ] **Step 1: Append failing tests**

```typescript
// add to useAcceptanceData.test.ts
import { subscribeToChannel } from "@/api/realtime";

describe("useAcceptanceData SSE", () => {
  beforeEach(() => vi.clearAllMocks());

  it("subscribes to execution channel and routes acceptance events", async () => {
    (fetchAcceptanceEvents as ReturnType<typeof vi.fn>).mockResolvedValue({ events: [] });
    let pushEvent: ((msg: Record<string, unknown>) => void) | null = null;
    (subscribeToChannel as ReturnType<typeof vi.fn>).mockImplementation(
      (_client, _channel, handler) => {
        pushEvent = handler;
        return () => {};
      },
    );

    const { result } = renderHook(() => useAcceptanceData("rid-1", 1));
    await waitFor(() => expect(result.current.backfillReady).toBe(true));
    expect(pushEvent).not.toBeNull();

    pushEvent!({
      type: "agent_thinking_delta",
      data: { node_id: "accept-main", phase: "acceptance_ux", delta: "hello" },
    });
    await waitFor(() => expect(result.current.uxStream).toContain("hello"));
    expect(result.current.currentAct).toBe(3);
  });

  it("ignores events with node_id != accept-main", async () => {
    (fetchAcceptanceEvents as ReturnType<typeof vi.fn>).mockResolvedValue({ events: [] });
    let pushEvent: ((msg: Record<string, unknown>) => void) | null = null;
    (subscribeToChannel as ReturnType<typeof vi.fn>).mockImplementation(
      (_client, _channel, handler) => {
        pushEvent = handler;
        return () => {};
      },
    );

    const { result } = renderHook(() => useAcceptanceData("rid-1", 1));
    await waitFor(() => expect(result.current.backfillReady).toBe(true));

    pushEvent!({
      type: "agent_thinking_delta",
      data: { node_id: "agent-1", phase: "consensus_r1", delta: "ignore-me" },
    });
    // give react time to potentially update
    await new Promise((r) => setTimeout(r, 50));
    expect(result.current.uxStream).toBe("");
    expect(result.current.codeStream).toBe("");
  });
});
```

- [ ] **Step 2: Run tests to verify failure**

Run: `cd /Users/prayer/yiju/yisui-staging/frontend && npx vitest run src/pages/RoundTableMeeting/components/AcceptanceDrawer/useAcceptanceData.test.ts`
Expected: FAIL on the two new tests.

- [ ] **Step 3: Add SSE subscription to the hook**

In `useAcceptanceData.ts`, add a second `useEffect` after the backfill one:

```typescript
import { getRealtimeClient, subscribeToChannel, makeChannel } from "@/api/realtime";

// inside useAcceptanceData, after the backfill useEffect:
useEffect(() => {
  if (!roundId) return;
  let unsub: (() => void) | undefined;
  let cancelled = false;

  (async () => {
    try {
      const client = await getRealtimeClient();
      if (cancelled) return;
      const channel = makeChannel("execution", roundId);
      unsub = subscribeToChannel(client, channel, (msg) => {
        const evt = msg as unknown as SSEEvent;
        if (evt?.data?.node_id !== "accept-main") return;
        if (
          typeof evt.data.inner_round_number === "number"
          && evt.data.inner_round_number !== innerRound
        ) return;
        dispatch({ type: "ingest", events: [evt] });
      });
    } catch (err) {
      console.warn("[AcceptanceDrawer] SSE subscribe failed", err);
    }
  })();

  return () => {
    cancelled = true;
    if (unsub) unsub();
  };
}, [roundId, innerRound]);
```

- [ ] **Step 4: Run tests to verify pass**

Run: `cd /Users/prayer/yiju/yisui-staging/frontend && npx vitest run src/pages/RoundTableMeeting/components/AcceptanceDrawer/useAcceptanceData.test.ts`
Expected: PASS (4/4)

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
git add src/pages/RoundTableMeeting/components/AcceptanceDrawer/useAcceptanceData.ts \
       src/pages/RoundTableMeeting/components/AcceptanceDrawer/useAcceptanceData.test.ts
git commit -m "feat(acceptance): subscribe SSE channel in useAcceptanceData hook"
```

---

### Task D4: AcceptanceDrawer 容器(90vh slide-up + pull-tab)

**Files:**
- Create: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/AcceptanceDrawer.tsx`
- Create: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/AcceptanceDrawer.module.css`
- Test: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/AcceptanceDrawer.test.tsx`

- [ ] **Step 1: Write the failing test**

```typescript
// AcceptanceDrawer.test.tsx
import { describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { AcceptanceDrawer } from "./AcceptanceDrawer";

vi.mock("./useAcceptanceData", () => ({
  useAcceptanceData: () => ({
    currentAct: 3,
    prepEvents: [],
    codeStream: "",
    apiStream: "",
    uxStream: "playing",
    uxScreenshots: [],
    currentTool: null,
    scoringStream: "",
    finalScore: null,
    perRequirement: null,
    reportS3Key: null,
    status: "running",
    backfillReady: true,
    reconnecting: false,
  }),
}));

describe("AcceptanceDrawer", () => {
  it("renders nothing when open=false", () => {
    const { container } = render(
      <AcceptanceDrawer roundId="rid-1" innerRound={1} open={false} />,
    );
    expect(container.firstChild).toBeNull();
  });

  it("renders pull-tab and progress dots when open=true", () => {
    render(<AcceptanceDrawer roundId="rid-1" innerRound={1} open={true} />);
    expect(screen.getByTestId("acceptance-drawer")).toBeTruthy();
    expect(screen.getByTestId("acceptance-progress-dots")).toBeTruthy();
    expect(screen.getByText(/验收进行中/)).toBeTruthy();
  });
});
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /Users/prayer/yiju/yisui-staging/frontend && npx vitest run src/pages/RoundTableMeeting/components/AcceptanceDrawer/AcceptanceDrawer.test.tsx`
Expected: FAIL (component not found).

- [ ] **Step 3: Create AcceptanceDrawer.module.css**

```css
/* AcceptanceDrawer.module.css */
.drawer {
  position: fixed;
  left: 0;
  right: 0;
  bottom: 0;
  height: 90vh;
  background: linear-gradient(180deg, #0f172a 0%, #1e293b 100%);
  color: #e2e8f0;
  border-top: 3px solid #6366f1;
  box-shadow: 0 -8px 32px rgba(0, 0, 0, 0.35);
  z-index: 100;
  display: flex;
  flex-direction: column;
  transition: transform 240ms ease;
}

.drawerClosed {
  transform: translateY(100%);
}

.pullTab {
  position: absolute;
  top: -16px;
  left: 50%;
  transform: translateX(-50%);
  background: #6366f1;
  color: #ffffff;
  padding: 4px 24px;
  border-radius: 10px 10px 0 0;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  user-select: none;
}

.progress {
  padding: 14px 24px 6px;
}

.body {
  flex: 1;
  overflow: auto;
  padding: 16px 24px 24px;
}
```

- [ ] **Step 4: Create AcceptanceDrawer.tsx skeleton**

```typescript
// AcceptanceDrawer.tsx
import React from "react";
import styles from "./AcceptanceDrawer.module.css";
import { useAcceptanceData } from "./useAcceptanceData";

interface Props {
  roundId: string;
  innerRound: number;
  open: boolean;
  onToggle?: () => void;
}

export const AcceptanceDrawer: React.FC<Props> = ({
  roundId,
  innerRound,
  open,
  onToggle,
}) => {
  const state = useAcceptanceData(roundId, innerRound);
  if (!open) return null;

  return (
    <div
      data-testid="acceptance-drawer"
      className={styles.drawer}
    >
      <div
        className={styles.pullTab}
        onClick={onToggle}
        role="button"
        tabIndex={0}
      >
        ⬇ 验收进行中
      </div>
      <div className={styles.progress} data-testid="acceptance-progress-dots">
        {[1, 2, 3, 4, 5].map((idx) => (
          <span
            key={idx}
            data-testid={`progress-dot-${idx}`}
            style={{
              display: "inline-block",
              width: 28, height: 6, marginRight: 4, borderRadius: 3,
              background:
                idx < state.currentAct ? "#4ade80"
                : idx === state.currentAct ? "#60a5fa"
                : "#334155",
            }}
          />
        ))}
      </div>
      <div className={styles.body}>
        {/* Placeholder: ActX components rendered here in Phase F */}
        当前幕 {state.currentAct}
      </div>
    </div>
  );
};
```

- [ ] **Step 5: Run tests to verify pass**

Run: `cd /Users/prayer/yiju/yisui-staging/frontend && npx vitest run src/pages/RoundTableMeeting/components/AcceptanceDrawer/AcceptanceDrawer.test.tsx`
Expected: PASS (2/2)

- [ ] **Step 6: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
git add src/pages/RoundTableMeeting/components/AcceptanceDrawer/
git commit -m "feat(acceptance): scaffold AcceptanceDrawer container with ProgressDots"
```

---

### Task D5: RoundTableMeeting 集成 AcceptanceDrawer (条件渲染)

**Files:**
- Modify: `frontend/src/pages/RoundTableMeeting/RoundTableMeeting.tsx`

- [ ] **Step 1: Identify the current_phase source**

Open `RoundTableMeeting.tsx` and confirm where `currentPhase` is read (likely from `data.round?.progress?.currentPhase` based on `useRoundTableData.ts`). Also identify where `latestInnerRound` is computed (line ~232).

- [ ] **Step 2: Add open state and drawer render**

Near the existing imports:

```typescript
import { AcceptanceDrawer } from "./components/AcceptanceDrawer/AcceptanceDrawer";
```

Near other useState calls:

```typescript
const [drawerOpenOverride, setDrawerOpenOverride] = useState<boolean | null>(null);

const currentPhase = (data.round?.progress?.currentPhase || "").toLowerCase();
const inAcceptingPhase = currentPhase === "accepting" || currentPhase === "acceptance";
const drawerOpen =
  drawerOpenOverride !== null ? drawerOpenOverride : inAcceptingPhase;

// auto-close drawer when a NEW inner round starts (consensus_r1 + inner_round > displayed)
useEffect(() => {
  if (currentPhase === "consensus_r1") {
    setDrawerOpenOverride(false);
  } else if (currentPhase === "accepting" && drawerOpenOverride !== null) {
    // re-arm auto behavior when re-entering accepting
    setDrawerOpenOverride(null);
  }
}, [currentPhase]);
```

At the end of the JSX (after existing markup, before closing fragment/div):

```tsx
{roundId && (
  <AcceptanceDrawer
    key={`${roundId}-${latestInnerRound}`}
    roundId={roundId}
    innerRound={latestInnerRound}
    open={drawerOpen}
    onToggle={() => setDrawerOpenOverride((prev) => !drawerOpen)}
  />
)}
```

The `key` prop forces remount on inner_round change so the hook re-fetches backfill.

- [ ] **Step 3: Build + visual sanity-check**

Run:

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
npm run build 2>&1 | tail -20
```

Expected: build succeeds. Also `npm run lint` should pass.

- [ ] **Step 4: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
git add src/pages/RoundTableMeeting/RoundTableMeeting.tsx
git commit -m "feat(acceptance): mount AcceptanceDrawer in RoundTableMeeting on phase=accepting"
```

---

## Phase E — 4 共享子组件 (~0.5 天)

### Task E1: TypewriterStream

**Files:**
- Create: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/shared/TypewriterStream.tsx`
- Create: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/shared/TypewriterStream.module.css`
- Test: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/shared/TypewriterStream.test.tsx`

- [ ] **Step 1: Write the failing test**

```typescript
// TypewriterStream.test.tsx
import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { TypewriterStream } from "./TypewriterStream";

describe("TypewriterStream", () => {
  it("renders provided text", () => {
    render(<TypewriterStream text="Hello, world" />);
    expect(screen.getByText(/Hello, world/)).toBeTruthy();
  });

  it("shows placeholder when text is empty", () => {
    render(<TypewriterStream text="" placeholder="等待中..." />);
    expect(screen.getByText("等待中...")).toBeTruthy();
  });

  it("includes blinking cursor element", () => {
    render(<TypewriterStream text="x" />);
    expect(screen.getByTestId("typewriter-cursor")).toBeTruthy();
  });
});
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /Users/prayer/yiju/yisui-staging/frontend && npx vitest run src/pages/RoundTableMeeting/components/AcceptanceDrawer/shared/TypewriterStream.test.tsx`
Expected: FAIL (component not found).

- [ ] **Step 3: Implement**

```css
/* TypewriterStream.module.css */
.box {
  white-space: pre-wrap;
  line-height: 1.55;
  font-family: "Fira Code", "SF Mono", Menlo, monospace;
  font-size: 12px;
  color: #cbd5e1;
}
.cursor {
  display: inline-block;
  margin-left: 1px;
  color: #60a5fa;
  animation: blink 1s steps(2, start) infinite;
}
.placeholder { color: #64748b; font-style: italic; }
@keyframes blink { to { visibility: hidden; } }
```

```typescript
// TypewriterStream.tsx
import React from "react";
import styles from "./TypewriterStream.module.css";

interface Props {
  text: string;
  placeholder?: string;
}

export const TypewriterStream: React.FC<Props> = ({ text, placeholder }) => {
  if (!text) {
    return (
      <div className={styles.box}>
        <span className={styles.placeholder}>{placeholder || "等待..."}</span>
        <span className={styles.cursor} data-testid="typewriter-cursor">▍</span>
      </div>
    );
  }
  return (
    <div className={styles.box}>
      {text}
      <span className={styles.cursor} data-testid="typewriter-cursor">▍</span>
    </div>
  );
};
```

- [ ] **Step 4: Run tests + commit**

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
npx vitest run src/pages/RoundTableMeeting/components/AcceptanceDrawer/shared/TypewriterStream.test.tsx
git add src/pages/RoundTableMeeting/components/AcceptanceDrawer/shared/
git commit -m "feat(acceptance): add TypewriterStream shared component"
```
Expected: PASS (3/3).

---

### Task E2: BigScreen — 截图轮播 + 当前操作 chip

**Files:**
- Create: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/shared/BigScreen.tsx`
- Create: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/shared/BigScreen.module.css`
- Test: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/shared/BigScreen.test.tsx`

- [ ] **Step 1: Write the failing test**

```typescript
// BigScreen.test.tsx
import { describe, it, expect, vi } from "vitest";
import { render, screen, act } from "@testing-library/react";
import { BigScreen } from "./BigScreen";

describe("BigScreen", () => {
  it("shows placeholder when no screenshots", () => {
    render(<BigScreen screenshots={[]} currentTool={null} />);
    expect(screen.getByText(/等待截图/)).toBeTruthy();
  });

  it("renders the latest screenshot first", () => {
    render(
      <BigScreen
        screenshots={[
          { url: "https://media.example.com/a.png", ts: 1 },
          { url: "https://media.example.com/b.png", ts: 2 },
        ]}
        currentTool={null}
      />
    );
    const img = screen.getByRole("img") as HTMLImageElement;
    expect(img.src).toContain("b.png");
  });

  it("rotates screenshots every 1500ms", () => {
    vi.useFakeTimers();
    render(
      <BigScreen
        screenshots={[
          { url: "https://media.example.com/a.png", ts: 1 },
          { url: "https://media.example.com/b.png", ts: 2 },
        ]}
        currentTool={null}
      />
    );
    let img = screen.getByRole("img") as HTMLImageElement;
    expect(img.src).toContain("b.png");
    act(() => { vi.advanceTimersByTime(1500); });
    img = screen.getByRole("img") as HTMLImageElement;
    expect(img.src).toContain("a.png");
    vi.useRealTimers();
  });

  it("shows current tool chip", () => {
    render(
      <BigScreen
        screenshots={[]}
        currentTool={{ toolName: "browser_click", desc: "立即购买", ts: 1 }}
      />
    );
    expect(screen.getByText("browser_click")).toBeTruthy();
    expect(screen.getByText(/立即购买/)).toBeTruthy();
  });
});
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /Users/prayer/yiju/yisui-staging/frontend && npx vitest run src/pages/RoundTableMeeting/components/AcceptanceDrawer/shared/BigScreen.test.tsx`
Expected: FAIL.

- [ ] **Step 3: Implement**

```css
/* BigScreen.module.css */
.frame {
  background: #ffffff;
  border-radius: 8px;
  padding: 8px;
  position: relative;
  min-height: 240px;
  display: flex; flex-direction: column;
}
.header {
  display: flex; justify-content: space-between;
  font-size: 11px; color: #64748b; margin-bottom: 6px;
}
.rec {
  background: #ef4444; color: #fff;
  padding: 1px 6px; border-radius: 3px; font-size: 9px;
}
.img {
  flex: 1; width: 100%; object-fit: contain;
  border: 1px solid #e5e7eb; border-radius: 6px; background: #f9fafb;
  max-height: 360px;
}
.placeholder {
  flex: 1; display: flex; align-items: center; justify-content: center;
  color: #94a3b8; font-size: 13px; min-height: 200px;
  background: #f9fafb; border-radius: 6px;
}
.chip {
  margin-top: 8px; display: inline-block;
  padding: 4px 10px; border-radius: 12px;
  background: #1e3a8a; color: #93c5fd; font-size: 11px;
  font-family: "SF Mono", Menlo, monospace;
}
.chipDesc { color: #cbd5e1; margin-left: 6px; }
.broken {
  background: #f3f4f6; color: #6b7280;
  display: flex; align-items: center; justify-content: center;
  height: 200px;
}
```

```typescript
// BigScreen.tsx
import React, { useEffect, useState } from "react";
import styles from "./BigScreen.module.css";
import type { Screenshot, ToolCall } from "../types";

interface Props {
  screenshots: Screenshot[];
  currentTool: ToolCall | null;
}

export const BigScreen: React.FC<Props> = ({ screenshots, currentTool }) => {
  // Show most recent first. Rotate every 1.5s if >1.
  const ordered = [...screenshots].reverse();
  const [idx, setIdx] = useState(0);
  const [broken, setBroken] = useState(false);

  useEffect(() => {
    setIdx(0);
    setBroken(false);
  }, [ordered.length]);

  useEffect(() => {
    if (ordered.length <= 1) return;
    const t = setInterval(() => {
      setIdx((i) => (i + 1) % ordered.length);
      setBroken(false);
    }, 1500);
    return () => clearInterval(t);
  }, [ordered.length]);

  const active = ordered[idx];

  return (
    <div className={styles.frame}>
      <div className={styles.header}>
        <span>📍 {active ? "playwright" : "waiting"}</span>
        {active && <span className={styles.rec}>● REC</span>}
      </div>
      {active ? (
        broken ? (
          <div className={styles.broken}>🚫 截图加载失败</div>
        ) : (
          <img
            className={styles.img}
            src={active.url}
            alt="screenshot"
            onError={() => setBroken(true)}
          />
        )
      ) : (
        <div className={styles.placeholder}>🖥️ 等待截图...</div>
      )}
      {currentTool && (
        <div>
          <span className={styles.chip}>{currentTool.toolName}</span>
          <span className={styles.chipDesc}>→ {currentTool.desc}</span>
        </div>
      )}
    </div>
  );
};
```

- [ ] **Step 4: Run tests + commit**

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
npx vitest run src/pages/RoundTableMeeting/components/AcceptanceDrawer/shared/BigScreen.test.tsx
git add src/pages/RoundTableMeeting/components/AcceptanceDrawer/shared/BigScreen.tsx \
       src/pages/RoundTableMeeting/components/AcceptanceDrawer/shared/BigScreen.module.css \
       src/pages/RoundTableMeeting/components/AcceptanceDrawer/shared/BigScreen.test.tsx
git commit -m "feat(acceptance): add BigScreen shared component with screenshot rotation"
```
Expected: PASS (4/4).

---

### Task E3: Scoreboard — count-up + per_req fade-in

**Files:**
- Create: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/shared/Scoreboard.tsx`
- Create: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/shared/Scoreboard.module.css`
- Test: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/shared/Scoreboard.test.tsx`

- [ ] **Step 1: Write the failing test**

```typescript
// Scoreboard.test.tsx
import { describe, it, expect, vi } from "vitest";
import { render, screen, act } from "@testing-library/react";
import { Scoreboard } from "./Scoreboard";

describe("Scoreboard", () => {
  it("renders 0 initially, animates to final score", () => {
    vi.useFakeTimers();
    render(
      <Scoreboard
        finalScore={87.5}
        perRequirement={[
          { reqId: "r1", passed: true, score: 95 },
          { reqId: "r2", passed: false, score: 42 },
        ]}
      />
    );
    // Initial 0
    expect(screen.getByTestId("scoreboard-value").textContent).toBe("0");
    act(() => { vi.advanceTimersByTime(1200); });
    expect(screen.getByTestId("scoreboard-value").textContent).toMatch(/87|88/);
    vi.useRealTimers();
  });

  it("renders per_req pills with pass/fail color", () => {
    render(
      <Scoreboard
        finalScore={87}
        perRequirement={[
          { reqId: "r1", passed: true, score: 95 },
          { reqId: "r2", passed: false, score: 42 },
        ]}
      />
    );
    expect(screen.getByTestId("req-pill-r1").className).toMatch(/pass/i);
    expect(screen.getByTestId("req-pill-r2").className).toMatch(/fail/i);
  });
});
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /Users/prayer/yiju/yisui-staging/frontend && npx vitest run src/pages/RoundTableMeeting/components/AcceptanceDrawer/shared/Scoreboard.test.tsx`
Expected: FAIL.

- [ ] **Step 3: Implement**

```css
/* Scoreboard.module.css */
.value {
  font-size: 64px;
  font-weight: 800;
  color: #4ade80;
  text-align: center;
  font-family: "SF Mono", Menlo, monospace;
  line-height: 1;
}
.subtitle {
  font-size: 12px; color: #94a3b8; text-align: center;
  margin-top: 4px;
}
.pills {
  display: flex; flex-wrap: wrap; gap: 8px;
  margin-top: 24px; justify-content: center;
}
.pill {
  padding: 4px 12px; border-radius: 12px; font-size: 12px;
  animation: fadeIn 400ms ease both;
}
.pass { background: #14532d; color: #86efac; }
.fail { background: #7f1d1d; color: #fca5a5; }
@keyframes fadeIn {
  from { opacity: 0; transform: translateY(6px); }
  to { opacity: 1; transform: translateY(0); }
}
```

```typescript
// Scoreboard.tsx
import React, { useEffect, useState } from "react";
import styles from "./Scoreboard.module.css";
import type { PerReq } from "../types";

interface Props {
  finalScore: number;
  perRequirement: PerReq[];
}

export const Scoreboard: React.FC<Props> = ({ finalScore, perRequirement }) => {
  const [display, setDisplay] = useState(0);

  useEffect(() => {
    const start = Date.now();
    const duration = 1200;
    const target = finalScore;
    let raf: number;
    const tick = () => {
      const elapsed = Date.now() - start;
      const t = Math.min(1, elapsed / duration);
      const eased = 1 - Math.pow(1 - t, 3);
      setDisplay(Math.round(target * eased));
      if (t < 1) raf = requestAnimationFrame(tick);
    };
    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
  }, [finalScore]);

  return (
    <div>
      <div className={styles.value} data-testid="scoreboard-value">{display}</div>
      <div className={styles.subtitle}>验收总分</div>
      <div className={styles.pills}>
        {perRequirement.map((r, i) => (
          <span
            key={r.reqId}
            data-testid={`req-pill-${r.reqId}`}
            className={`${styles.pill} ${r.passed ? styles.pass : styles.fail}`}
            style={{ animationDelay: `${150 * i}ms` }}
          >
            {r.reqId} · {r.passed ? "PASS" : "FAIL"} · {Math.round(r.score)}
          </span>
        ))}
      </div>
    </div>
  );
};
```

- [ ] **Step 4: Run tests + commit**

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
npx vitest run src/pages/RoundTableMeeting/components/AcceptanceDrawer/shared/Scoreboard.test.tsx
git add src/pages/RoundTableMeeting/components/AcceptanceDrawer/shared/Scoreboard.tsx \
       src/pages/RoundTableMeeting/components/AcceptanceDrawer/shared/Scoreboard.module.css \
       src/pages/RoundTableMeeting/components/AcceptanceDrawer/shared/Scoreboard.test.tsx
git commit -m "feat(acceptance): add Scoreboard with count-up animation and per_req pills"
```
Expected: PASS (2/2).

---

## Phase F — 5 幕组件 (~1 天)

### Task F1: ActPrep

**Files:**
- Create: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/acts/ActPrep.tsx`
- Test: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/acts/ActPrep.test.tsx`

- [ ] **Step 1: Write the failing test**

```typescript
// ActPrep.test.tsx
import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { ActPrep } from "./ActPrep";

describe("ActPrep", () => {
  it("renders header and three checklist items", () => {
    render(
      <ActPrep
        prepEvents={[
          { label: "playwright", ok: true },
          { label: "service", ok: true },
          { label: "files", ok: false },
        ]}
      />
    );
    expect(screen.getByText(/开场 · 准备/)).toBeTruthy();
    expect(screen.getByTestId("prep-item-playwright").textContent).toMatch(/✓/);
    expect(screen.getByTestId("prep-item-files").textContent).toMatch(/⟳|⏳/);
  });
});
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /Users/prayer/yiju/yisui-staging/frontend && npx vitest run src/pages/RoundTableMeeting/components/AcceptanceDrawer/acts/ActPrep.test.tsx`
Expected: FAIL.

- [ ] **Step 3: Implement**

```typescript
// ActPrep.tsx
import React from "react";

interface Props {
  prepEvents: { label: string; ok: boolean }[];
}

export const ActPrep: React.FC<Props> = ({ prepEvents }) => {
  return (
    <div>
      <h3 style={{ color: "#60a5fa", margin: "0 0 16px" }}>🎬 开场 · 准备</h3>
      <ul style={{ listStyle: "none", padding: 0, fontFamily: "SF Mono, Menlo, monospace" }}>
        {prepEvents.map((evt) => (
          <li
            key={evt.label}
            data-testid={`prep-item-${evt.label}`}
            style={{ padding: "6px 0", color: evt.ok ? "#4ade80" : "#fde047" }}
          >
            {evt.ok ? "✓" : "⟳"} {evt.label}
          </li>
        ))}
      </ul>
    </div>
  );
};
```

- [ ] **Step 4: Run + commit**

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
npx vitest run src/pages/RoundTableMeeting/components/AcceptanceDrawer/acts/ActPrep.test.tsx
git add src/pages/RoundTableMeeting/components/AcceptanceDrawer/acts/ActPrep.tsx \
       src/pages/RoundTableMeeting/components/AcceptanceDrawer/acts/ActPrep.test.tsx
git commit -m "feat(acceptance): add ActPrep component"
```

---

### Task F2: ActParallel — code + api split

**Files:**
- Create: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/acts/ActParallel.tsx`
- Test: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/acts/ActParallel.test.tsx`

- [ ] **Step 1: Test**

```typescript
// ActParallel.test.tsx
import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { ActParallel } from "./ActParallel";

describe("ActParallel", () => {
  it("renders both code and api panes with their streams", () => {
    render(<ActParallel codeStream="reviewing structure" apiStream="GET /api/x ok" />);
    expect(screen.getByText(/双线作战/)).toBeTruthy();
    expect(screen.getByText(/reviewing structure/)).toBeTruthy();
    expect(screen.getByText(/GET \/api\/x ok/)).toBeTruthy();
  });
});
```

- [ ] **Step 2: Run test → expect FAIL**

Run: `cd /Users/prayer/yiju/yisui-staging/frontend && npx vitest run src/pages/RoundTableMeeting/components/AcceptanceDrawer/acts/ActParallel.test.tsx`

- [ ] **Step 3: Implement**

```typescript
// ActParallel.tsx
import React from "react";
import { TypewriterStream } from "../shared/TypewriterStream";

interface Props {
  codeStream: string;
  apiStream: string;
}

export const ActParallel: React.FC<Props> = ({ codeStream, apiStream }) => {
  return (
    <div>
      <h3 style={{ color: "#60a5fa", margin: "0 0 16px" }}>⚔️ 双线作战 · Code &amp; API</h3>
      <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 16 }}>
        <div style={{ background: "#1e293b", borderRadius: 8, padding: 14 }}>
          <div style={{ fontSize: 11, color: "#94a3b8", marginBottom: 6 }}>📋 代码审查</div>
          <TypewriterStream text={codeStream} placeholder="等待代码审查启动..." />
        </div>
        <div style={{ background: "#1e293b", borderRadius: 8, padding: 14 }}>
          <div style={{ fontSize: 11, color: "#94a3b8", marginBottom: 6 }}>🔌 API 测试</div>
          <TypewriterStream text={apiStream} placeholder="等待 API 测试启动..." />
        </div>
      </div>
    </div>
  );
};
```

- [ ] **Step 4: Run + commit**

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
npx vitest run src/pages/RoundTableMeeting/components/AcceptanceDrawer/acts/ActParallel.test.tsx
git add src/pages/RoundTableMeeting/components/AcceptanceDrawer/acts/ActParallel.tsx \
       src/pages/RoundTableMeeting/components/AcceptanceDrawer/acts/ActParallel.test.tsx
git commit -m "feat(acceptance): add ActParallel component (code + api split)"
```

---

### Task F3: ActUX

**Files:**
- Create: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/acts/ActUX.tsx`
- Test: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/acts/ActUX.test.tsx`

- [ ] **Step 1: Test**

```typescript
// ActUX.test.tsx
import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { ActUX } from "./ActUX";

describe("ActUX", () => {
  it("composes BigScreen + TypewriterStream", () => {
    render(
      <ActUX
        uxStream="login flow ok"
        uxScreenshots={[]}
        currentTool={null}
      />
    );
    expect(screen.getByText(/UX 真人秀/)).toBeTruthy();
    expect(screen.getByText(/login flow ok/)).toBeTruthy();
  });
});
```

- [ ] **Step 2: Run test → expect FAIL**

- [ ] **Step 3: Implement**

```typescript
// ActUX.tsx
import React from "react";
import { BigScreen } from "../shared/BigScreen";
import { TypewriterStream } from "../shared/TypewriterStream";
import type { Screenshot, ToolCall } from "../types";

interface Props {
  uxStream: string;
  uxScreenshots: Screenshot[];
  currentTool: ToolCall | null;
}

export const ActUX: React.FC<Props> = ({ uxStream, uxScreenshots, currentTool }) => {
  return (
    <div>
      <h3 style={{ color: "#60a5fa", margin: "0 0 16px" }}>🎭 UX 真人秀</h3>
      <BigScreen screenshots={uxScreenshots} currentTool={currentTool} />
      <div style={{ marginTop: 16 }}>
        <TypewriterStream text={uxStream} placeholder="等待 UX 验证启动..." />
      </div>
    </div>
  );
};
```

- [ ] **Step 4: Run + commit**

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
npx vitest run src/pages/RoundTableMeeting/components/AcceptanceDrawer/acts/ActUX.test.tsx
git add src/pages/RoundTableMeeting/components/AcceptanceDrawer/acts/ActUX.tsx \
       src/pages/RoundTableMeeting/components/AcceptanceDrawer/acts/ActUX.test.tsx
git commit -m "feat(acceptance): add ActUX component"
```

---

### Task F4: ActScoring

**Files:**
- Create: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/acts/ActScoring.tsx`
- Test: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/acts/ActScoring.test.tsx`

- [ ] **Step 1: Test**

```typescript
// ActScoring.test.tsx
import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { ActScoring } from "./ActScoring";

describe("ActScoring", () => {
  it("shows scoring stream when finalScore is null", () => {
    render(
      <ActScoring scoringStream="aggregating..." finalScore={null} perRequirement={null} />
    );
    expect(screen.getByText(/合议庭 · 评分/)).toBeTruthy();
    expect(screen.getByText(/aggregating/)).toBeTruthy();
  });

  it("shows Scoreboard when finalScore is set", () => {
    render(
      <ActScoring
        scoringStream="x"
        finalScore={87}
        perRequirement={[{ reqId: "r1", passed: true, score: 95 }]}
      />
    );
    expect(screen.getByTestId("scoreboard-value")).toBeTruthy();
  });
});
```

- [ ] **Step 2: Run test → expect FAIL**

- [ ] **Step 3: Implement**

```typescript
// ActScoring.tsx
import React from "react";
import { TypewriterStream } from "../shared/TypewriterStream";
import { Scoreboard } from "../shared/Scoreboard";
import type { PerReq } from "../types";

interface Props {
  scoringStream: string;
  finalScore: number | null;
  perRequirement: PerReq[] | null;
}

export const ActScoring: React.FC<Props> = ({
  scoringStream, finalScore, perRequirement,
}) => {
  const hasFinal = finalScore !== null && perRequirement !== null;
  return (
    <div>
      <h3 style={{ color: "#60a5fa", margin: "0 0 16px" }}>⚖️ 合议庭 · 评分</h3>
      {hasFinal ? (
        <Scoreboard finalScore={finalScore!} perRequirement={perRequirement!} />
      ) : (
        <div>
          <div style={{ fontSize: 18, color: "#fde047", marginBottom: 16 }}>
            ⟳ 评分中...
          </div>
          <TypewriterStream text={scoringStream} placeholder="等待 LLM 评分..." />
        </div>
      )}
    </div>
  );
};
```

- [ ] **Step 4: Run + commit**

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
npx vitest run src/pages/RoundTableMeeting/components/AcceptanceDrawer/acts/ActScoring.test.tsx
git add src/pages/RoundTableMeeting/components/AcceptanceDrawer/acts/ActScoring.tsx \
       src/pages/RoundTableMeeting/components/AcceptanceDrawer/acts/ActScoring.test.tsx
git commit -m "feat(acceptance): add ActScoring component"
```

---

### Task F5: ActReport + Drawer body wiring

**Files:**
- Create: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/acts/ActReport.tsx`
- Test: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/acts/ActReport.test.tsx`
- Modify: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/AcceptanceDrawer.tsx` (replace placeholder body with Act switching)

- [ ] **Step 1: Test ActReport**

```typescript
// ActReport.test.tsx
import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ActReport } from "./ActReport";

describe("ActReport", () => {
  it("shows final score + status + Desk link", () => {
    render(
      <MemoryRouter>
        <ActReport
          finalScore={87.5}
          status="passed"
          roundId="rid-1"
        />
      </MemoryRouter>
    );
    expect(screen.getByText(/87\.5/)).toBeTruthy();
    expect(screen.getByText(/PASSED/i)).toBeTruthy();
    const cta = screen.getByText(/查看完整报告/) as HTMLAnchorElement;
    expect(cta.getAttribute("href")).toBe("/desk/rid-1");
  });

  it("renders FAILED status in red", () => {
    render(
      <MemoryRouter>
        <ActReport finalScore={42} status="failed" roundId="rid-2" />
      </MemoryRouter>
    );
    expect(screen.getByText(/FAILED/i)).toBeTruthy();
  });
});
```

- [ ] **Step 2: Run test → expect FAIL**

- [ ] **Step 3: Implement ActReport**

```typescript
// ActReport.tsx
import React from "react";
import { Link } from "react-router-dom";

interface Props {
  finalScore: number;
  status: "passed" | "failed" | "error";
  roundId: string;
}

export const ActReport: React.FC<Props> = ({ finalScore, status, roundId }) => {
  const color = status === "passed" ? "#4ade80" : status === "failed" ? "#f87171" : "#fde047";
  return (
    <div style={{ textAlign: "center", padding: "20px 0" }}>
      <h3 style={{ color: "#60a5fa", margin: "0 0 16px" }}>🎯 闭幕 · 报告</h3>
      <div style={{ fontSize: 48, fontWeight: 800, color, fontFamily: "SF Mono, Menlo, monospace" }}>
        {finalScore.toFixed(1)}
      </div>
      <div style={{ fontSize: 16, color, marginTop: 8 }}>
        验收 {status.toUpperCase()}
      </div>
      <Link
        to={`/desk/${roundId}`}
        style={{
          display: "inline-block", marginTop: 24,
          background: "#1e3a8a", color: "#fff",
          padding: "10px 24px", borderRadius: 8, textDecoration: "none",
        }}
      >
        → 查看完整报告
      </Link>
    </div>
  );
};
```

- [ ] **Step 4: Update AcceptanceDrawer body to switch acts**

In `AcceptanceDrawer.tsx`, replace the placeholder `<div className={styles.body}>当前幕 {state.currentAct}</div>` with:

```tsx
<div className={styles.body}>
  {state.currentAct === 1 && <ActPrep prepEvents={state.prepEvents} />}
  {state.currentAct === 2 && (
    <ActParallel codeStream={state.codeStream} apiStream={state.apiStream} />
  )}
  {state.currentAct === 3 && (
    <ActUX
      uxStream={state.uxStream}
      uxScreenshots={state.uxScreenshots}
      currentTool={state.currentTool}
    />
  )}
  {state.currentAct === 4 && (
    <ActScoring
      scoringStream={state.scoringStream}
      finalScore={state.finalScore}
      perRequirement={state.perRequirement}
    />
  )}
  {state.currentAct === 5 && state.finalScore !== null && state.status !== "running" && (
    <ActReport
      finalScore={state.finalScore}
      status={state.status as "passed" | "failed" | "error"}
      roundId={roundId}
    />
  )}
</div>
```

Add imports:

```typescript
import { ActPrep } from "./acts/ActPrep";
import { ActParallel } from "./acts/ActParallel";
import { ActUX } from "./acts/ActUX";
import { ActScoring } from "./acts/ActScoring";
import { ActReport } from "./acts/ActReport";
```

- [ ] **Step 5: Run all tests + build**

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
npx vitest run src/pages/RoundTableMeeting/components/AcceptanceDrawer/
npm run build 2>&1 | tail -10
```
Expected: all tests PASS; build succeeds.

- [ ] **Step 6: Commit**

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
git add src/pages/RoundTableMeeting/components/AcceptanceDrawer/acts/ActReport.tsx \
       src/pages/RoundTableMeeting/components/AcceptanceDrawer/acts/ActReport.test.tsx \
       src/pages/RoundTableMeeting/components/AcceptanceDrawer/AcceptanceDrawer.tsx
git commit -m "feat(acceptance): add ActReport and wire all 5 acts in AcceptanceDrawer"
```

---

## Phase G — 错误处理 (~0.5 天)

### Task G1: status banner for backfill failure + reconnect

**Files:**
- Modify: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/useAcceptanceData.ts` (add reconnecting + backfillError state)
- Modify: `frontend/src/pages/RoundTableMeeting/components/AcceptanceDrawer/AcceptanceDrawer.tsx` (show banner)
- Test: append to `useAcceptanceData.test.ts`

- [ ] **Step 1: Test backfill error sets backfillReady=true + records error**

Append to `useAcceptanceData.test.ts`:

```typescript
describe("useAcceptanceData errors", () => {
  beforeEach(() => vi.clearAllMocks());

  it("sets backfillReady=true even when REST fails", async () => {
    (fetchAcceptanceEvents as ReturnType<typeof vi.fn>).mockRejectedValue(
      new Error("500")
    );
    const { result } = renderHook(() => useAcceptanceData("rid-1", 1));
    await waitFor(() => expect(result.current.backfillReady).toBe(true));
    expect(result.current.backfillError).toBe(true);
  });
});
```

- [ ] **Step 2: Run test → expect FAIL (backfillError doesn't exist)**

- [ ] **Step 3: Add backfillError to state + reducer**

In `types.ts`, add to `AcceptanceState`:

```typescript
backfillError: boolean;
```

In `useAcceptanceData.ts`, extend INITIAL and reducer:

```typescript
const INITIAL: AcceptanceState = {
  // ... existing ...
  backfillError: false,
};

// in reducer:
| { type: "backfillError" }

if (action.type === "backfillError") {
  return { ...state, backfillError: true, backfillReady: true };
}
```

In the backfill useEffect, change catch:

```typescript
} catch (err) {
  console.warn("[AcceptanceDrawer] backfill failed", err);
  if (mountedRef.current) {
    dispatch({ type: "backfillError" });
    return;
  }
}
```

- [ ] **Step 4: Show banner in AcceptanceDrawer**

In `AcceptanceDrawer.tsx`, after the `<div className={styles.progress}>` block:

```tsx
{state.backfillError && (
  <div
    style={{
      background: "#92400e", color: "#fef3c7",
      padding: "6px 24px", fontSize: 12, textAlign: "center",
    }}
    data-testid="backfill-error-banner"
  >
    ⚠️ 历史无法加载,仅显示新事件
  </div>
)}
```

- [ ] **Step 5: Run all tests + commit**

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
npx vitest run src/pages/RoundTableMeeting/components/AcceptanceDrawer/
git add src/pages/RoundTableMeeting/components/AcceptanceDrawer/
git commit -m "feat(acceptance): surface backfill error with status banner"
```
Expected: all tests PASS.

---

## Phase H — Staging deploy + E2E (~0.5 天)

### Task H1: Deploy backend + frontend to staging

- [ ] **Step 1: Push backend beta**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git push origin beta
```

- [ ] **Step 2: Run staging deploy script**

```bash
bash /Users/prayer/yiju/backend/scripts/staging-services.sh deploy
bash /Users/prayer/yiju/backend/scripts/staging-services.sh status
bash /Users/prayer/yiju/backend/scripts/staging-services.sh health
```

Expected: `health` returns 200 from `https://testapi.yisuitec.com/`.

- [ ] **Step 3: Build + deploy frontend**

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
npm run build
aliyun oss sync dist/ oss://test-hives/ \
  --endpoint oss-cn-hangzhou.aliyuncs.com --exclude "*.map" --force
aliyun cdn RefreshObjectCaches \
  --ObjectPath 'https://bittest.yisuitec.com/' --ObjectType Directory
```

- [ ] **Step 4: Smoke-test backend endpoint**

```bash
curl -s "https://testapi.yisuitec.com/api/v1/rounds/nonexistent-id/acceptance-events/?inner_round=1" | head
```

Expected: `{"events": []}` (or 401 if auth required — both indicate the route is wired).

---

### Task H2: E2E validation via Playwright on bittest.yisuitec.com

**Files:**
- No new files; uses the existing `/Users/prayer/yiju/.claude/skills/test-e2e` skill.

- [ ] **Step 1: Trigger an inline E2E run**

Invoke the test-e2e skill via the user's `/test-e2e` slash command with scenario `medium-code` (待办事项管理). This will:
- Inject SMS code via Redis (handled by skill Step 1)
- Dispatch a Playwright subagent that drives bittest.yisuitec.com end-to-end

Manual sanity-check the subagent's report covers:

- [ ] **Step 2: Manual verification checklist**

In the playwright subagent's screenshots, confirm:

- [ ] Round goes from R1-R5 → workSpace → back to round → AcceptanceDrawer slides up at phase=accepting
- [ ] All 5 acts appear sequentially (ProgressDots pip lights up green for past acts)
- [ ] At Act 3 (UX), the BigScreen shows actual screenshots (not just placeholder)
- [ ] At Act 4 (scoring), Scoreboard shows count-up animation
- [ ] At Act 5, "查看完整报告" link goes to `/desk/{roundId}`
- [ ] Refreshing the page during a mid-run acceptance reloads with the existing typewriter content + screenshots (backfill works)
- [ ] If the round fails and a new inner round starts, the drawer closes and the next R1-R5 cycle begins

- [ ] **Step 3: Capture findings**

If any check fails, file a bug-fix task and re-run. Otherwise, mark this plan complete.

---

## Self-Review (run after completing this plan)

### 1. Spec coverage

| Spec section | Covered by task(s) |
|---|---|
| 3 模式 (会议/验收/增量轮会议) | D5 (会议室集成 + drawer 条件开合) |
| 5 幕剧叙事 | F1-F5 (5 个 Act 组件) + D4 (容器渲染) |
| SSE 事件路由 → 幕 | D1 (phaseMap), D2-D3 (hook) |
| Channel + filter | D3 (filter node_id=accept-main) |
| Backfill via Redis history list | C1 (HISTORY_SKIP_TYPES special-case) + C2 (REST view) |
| Phase 字段 (替换文字匹配) | A1-A4 (signature + callsites) |
| Inner_round 字段 | A1-A4 (signature + AcceptanceValidator 透传) |
| Screenshot pipeline | B1-B2 (helper + emit) |
| 后端 错误处理: 验收异常 | A4 emits acceptance_error;前端在 Act 中根据 status='error' 染色(已在 ActReport status='error' 分支处理) |
| 前端错误: SSE 断线 reconnecting banner | (Centrifugo client 自动重连;状态显示由 G1 涵盖的 backfillError 分支体现;深度状态如 reconnecting=true 留给 future iteration) |
| 前端错误: backfill 5xx | G1 |
| 前端错误: screenshot URL fail | E2 (BigScreen onError → broken state) |
| 测试覆盖 (backend unit + frontend unit + component + E2E) | A-G unit tests + H2 E2E |
| Staging deploy | H1 |

**Gap**: spec mentions "重连后 typewriter dedupe key" (重连后不双写). Current Phase G1 covers backfillError banner but doesn't add dedupe key logic. For v1.5 this is acceptable (Centrifugo's default replay ID handling avoids most dupes), and rare dupes appear as duplicated chars in typewriter — visible but non-fatal. Mark as known limitation; future task if needed.

### 2. Placeholder scan

- ✅ No "TBD", "TODO", "fill in details", "similar to Task N", "implement later" in any task.
- ✅ Every step that changes code has the actual code shown.
- ✅ Every command has expected output described.

### 3. Type consistency

| Type / function | First defined in | Used consistently in |
|---|---|---|
| `AcceptanceState` | D1 (types.ts) | D2-D3 (hook), G1 (banner) |
| `ActIndex` | D1 | D2 (phaseMap return), D4 (drawer state) |
| `Screenshot` | D1 | D2 (hook), E2 (BigScreen), F3 (ActUX) |
| `ToolCall` | D1 | D2, E2, F3 |
| `PerReq` | D1 | D2, E3 (Scoreboard), F4 (ActScoring) |
| `fetchAcceptanceEvents` | D2 | D2 (hook tests + impl) |
| `phaseToAct` / `advanceAct` | D1 | D2 (hook reducer) |
| `_make_screenshot_key` (Python) | B1 | B2 (used in emit) |
| `AcceptanceValidator.current_inner_round` | A3 | A4 (used in emit), B2 (used in screenshot key) |
| `on_agent_status(phase, inner_round)` | A1 (SSEBridge) + A2 (Orchestrator) | A4 (callsites) |
| `screenshot_captured` event type | B2 | D2 (hook applyEvent) |

All consistent.
