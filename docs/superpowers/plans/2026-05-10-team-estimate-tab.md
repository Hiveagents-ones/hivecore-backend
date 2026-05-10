# Team Estimate Tab Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the standalone TeamFormTree drag-and-drop page and the heavy `suggest_agents_stream` LLM pipeline with an in-stream lightweight team estimator that surfaces a third "团队" tab on the existing requirement-confirmation page, then lets the user click "需求确认" to go straight to /monitoring.

**Scope guard:** Implementation stops at staging verification (V7). V8 (prod merge) / V9 (prod smoke) / V10 (branch cleanup) are **deferred** per user instruction (2026-05-10: "现在只合 staging,不操作任何 prod"). Subagent-driven implementer must NOT run any V8/V9/V10 commands.

**Architecture:** Backend appends three new SSE events (`team_estimate_start` / `role_estimate` / `team_estimate_end`) to `chat_stream_task` after `requirements_final`, computed by a new lightweight `api/team_estimator.py` (one LLM call, three-field schema). The result is persisted into the existing `Project.team_plan` JSON field. `confirm_team` is rewritten to read `Project.team_plan` instead of accepting per-call `selections`. Frontend `RequirementsLayout` gains a third `team` tab (switch-mode) and the user clicking "需求确认" runs `confirmTeam → startExecution` directly (no /teamFormTree stop). All `suggest_agents_*` files, the `/suggest-agents-stream/` URL, the `SuggestAgentsStreamView`, the `suggest_agents_task` Celery task, the `TeamFormTree` component tree, and the `/teamFormTree` route are deleted.

**Tech Stack:** Django REST Framework, Celery, Redis pub-sub (SSE relay), Anthropic SDK (qwen DashScope vapeur via `get_agent_llm_config(purpose="suggest_agents")`), React + TypeScript, Vitest + React Testing Library, vite.

**Spec:** `docs/superpowers/specs/2026-05-10-team-estimate-tab-design.md`

**Worktree paths:**
- Backend: `/Users/prayer/yiju/backend/.worktrees/skills-on-demand` (branch `skills-on-demand`)
- Frontend: `/Users/prayer/yiju/frontend/.worktrees/skills-on-demand` (branch `skills-on-demand`)

**Test settings:** Use `DJANGO_SETTINGS_MODULE=backend.settings_test` for all pytest / manage.py invocations on dev machines. `backend.settings` requires a live `DATABASE_URL` (Aliyun RDS) and will fail to load locally; `settings_test` uses in-memory SQLite + the same conftest path setup. Keep `backend.settings` only for staging/prod runtime (V3+).

---

## File Structure

| File | Action | Responsibility |
|---|---|---|
| `backend/api/team_estimator.py` | **Create** | LLM tool-use schema, prompt, and `estimate_team(requirements)` function |
| `backend/tests/team_estimator_test.py` | **Create** | Unit tests for `estimate_team` (4 cases: empty input, normal output, parse error, LLM exception) |
| `backend/api/tasks/chat_tasks.py` | Modify | After `requirements_final` event, call `estimate_team` and pub three new SSE events; persist to `Project.team_plan` |
| `backend/api/views.py` | Modify | Rewrite `confirm_team` to read `Project.team_plan` (no `selections` parameter) and create Agent + TeamMember records from estimator output |
| `backend/tests/confirm_team_test.py` | **Create** | Unit tests for rewritten `confirm_team` (3 cases: normal team_plan, empty team_plan fallback, conversation-link reuse) |
| `backend/api/models.py` | Modify | Update `Project.team_plan` `verbose_name` + `help_text` to reflect new schema |
| `backend/api/migrations/00NN_team_plan_help_text.py` | **Create** (auto via makemigrations) | Schema-only migration for verbose_name/help_text change |
| `backend/execution/_dep_indices.py` | **Create** | Move `_compute_parent_requirement_indices` here (so deleting `suggest_agents_stream.py` does not break import) |
| `backend/execution/tasks.py` | Modify | Update import of `_compute_parent_requirement_indices`; delete `suggest_agents_task` Celery task entirely |
| `backend/execution/views.py` | Modify | Delete `SuggestAgentsStreamView` class |
| `backend/backend/urls.py` | Modify | Delete `path('api/v1/projects/<int:project_id>/suggest-agents-stream/', ...)` line |
| `backend/execution/suggest_agents_stream.py` | **Delete** | Entire file (532 lines) |
| `backend/execution/suggest_agents.py` | **Delete** | Entire file (1101 lines) |
| `backend/execution/serializers.py` | Modify | Delete `SuggestAgentsRequestSerializer` if present |
| `frontend/src/components/RequirementsLayout/RequirementsLayout.tsx` | Modify | Add `EstimatedRole` type, new props (`estimatedRoles`, `isTeamEstimating`, `teamEstimateError`), `activeTab` state, third tab button, and tab-switched content area |
| `frontend/src/components/RequirementsLayout/RequirementsLayout.test.tsx` | **Create** | Vitest tests for tab switching, role-card rendering, loading state, error state |
| `frontend/src/pages/HomePage/HomePage.tsx` | Modify | Add `estimatedRoles` / `isTeamEstimating` / `teamEstimateError` state; handle three new SSE events; pass props to `RequirementsLayout`; rewrite `handleConfirmRequirements` to invoke `useLaunchSequence` directly without navigating to `/teamFormTree` |
| `frontend/src/hooks/useLaunchSequence.ts` | Modify | Drop `selections` from `confirmTeam` call; remove `buildSelections`; remove `SlotCardData` import |
| `frontend/src/api/project.ts` | Modify | Change `confirmTeam` signature to take only `conversation_id`; delete `suggestAgents`, `suggestAgentsEnhanced`, `suggestAgentsStream` |
| `frontend/src/App.tsx` | Modify | Delete `TeamFormTree` import, `/teamFormTree` route, and the `location.pathname === "/teamFormTree"` branch |
| `frontend/src/components/index.ts` | Modify | Delete `export { TeamFormTree } from "./TeamFormTree";` |
| `frontend/src/components/TwoLevelSidebar/TwoLevelSidebar.tsx` | Modify | Replace `navigate("/teamFormTree", ...)` with `navigate("/monitoring", ...)` (sidecar's "进入团队" button now skips the deleted page) |
| `frontend/src/components/StartProjectNot/StartProjectNot.tsx` | Modify | Delete the `projectApi.suggestAgentsEnhanced(...)` call and surrounding fallback logic |
| `frontend/src/components/TeamFormTree/` | **Delete** | Entire directory (`TeamFormTree.tsx`, `FlowData.tsx`, `SineEdge.tsx`, `index.ts`, `types.ts`, `*.css`) |

---

## Implementation Tasks

### Task 1: Create `team_estimator.py` with TDD

**Files:**
- Create: `backend/api/team_estimator.py`
- Create: `backend/tests/team_estimator_test.py`

- [ ] **Step 1: Write failing tests**

Write `backend/.worktrees/skills-on-demand/tests/team_estimator_test.py`:

```python
# -*- coding: utf-8 -*-
"""Tests for the lightweight in-stream team estimator."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest


def _sample_requirements():
    return [
        {"id": "req-1", "content": "Build login page"},
        {"id": "req-2", "content": "Build dashboard"},
        {"id": "req-3", "content": "Implement REST API"},
    ]


def test_estimate_team_returns_roles_on_success():
    """Normal LLM tool_use output -> structured roles dict."""
    from api.team_estimator import estimate_team

    fake_tool_input = {
        "roles": [
            {
                "name": "前端工程师",
                "brief": "搭建页面与交互",
                "assigned_requirement_ids": ["req-1", "req-2"],
            },
            {
                "name": "后端工程师",
                "brief": "实现接口与数据",
                "assigned_requirement_ids": ["req-3"],
            },
        ]
    }

    fake_msg = MagicMock()
    fake_block = MagicMock()
    fake_block.type = "tool_use"
    fake_block.name = "estimate_team_roles"
    fake_block.input = fake_tool_input
    fake_msg.content = [fake_block]

    fake_client = MagicMock()
    fake_client.messages.create.return_value = fake_msg

    with patch("api.team_estimator._build_client", return_value=(fake_client, "qwen3.5-plus")):
        result = estimate_team(_sample_requirements())

    assert result["roles"] == fake_tool_input["roles"]
    assert result.get("error", "") == ""


def test_estimate_team_returns_empty_on_no_tool_use():
    """LLM returned text only (no tool_use block) -> empty roles + error string."""
    from api.team_estimator import estimate_team

    fake_block = MagicMock()
    fake_block.type = "text"
    fake_msg = MagicMock()
    fake_msg.content = [fake_block]

    fake_client = MagicMock()
    fake_client.messages.create.return_value = fake_msg

    with patch("api.team_estimator._build_client", return_value=(fake_client, "qwen3.5-plus")):
        result = estimate_team(_sample_requirements())

    assert result["roles"] == []
    assert "no tool_use" in result["error"].lower()


def test_estimate_team_returns_empty_on_llm_exception():
    """LLM call raises -> empty roles + exception message in error."""
    from api.team_estimator import estimate_team

    fake_client = MagicMock()
    fake_client.messages.create.side_effect = RuntimeError("network down")

    with patch("api.team_estimator._build_client", return_value=(fake_client, "qwen3.5-plus")):
        result = estimate_team(_sample_requirements())

    assert result["roles"] == []
    assert "network down" in result["error"]


def test_estimate_team_returns_empty_on_empty_input():
    """Empty requirements list -> empty roles, no LLM call."""
    from api.team_estimator import estimate_team

    fake_client = MagicMock()

    with patch("api.team_estimator._build_client", return_value=(fake_client, "qwen3.5-plus")):
        result = estimate_team([])

    assert result["roles"] == []
    assert "empty" in result["error"].lower()
    fake_client.messages.create.assert_not_called()
```

- [ ] **Step 2: Run tests, verify they fail with ImportError**

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/team_estimator_test.py -v 2>&1 | tail -20
```

Expected: 4 tests, all fail with `ModuleNotFoundError: No module named 'api.team_estimator'`.

- [ ] **Step 3: Implement `api/team_estimator.py`**

Write `backend/.worktrees/skills-on-demand/api/team_estimator.py`:

```python
# -*- coding: utf-8 -*-
"""Lightweight in-stream team-role estimator.

Replaces the heavy ``execution/suggest_agents.py`` library-matching pipeline.
Called from ``api/tasks/chat_tasks.py`` right after ``requirements_final``
to surface a "team preview" inside the requirement-confirmation SSE stream.

Output schema (deliberately minimal - only role + one-line brief +
which requirement_ids the role owns; no skills, no system_prompt,
no library matching). The downstream R5 round-table phase
(see ``2026-04-29-skills-on-demand-flow-design.md``) is responsible
for filling in skill packs.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

TEAM_ESTIMATE_TOOL = {
    "name": "estimate_team_roles",
    "description": "根据需求列表预估完成项目所需的角色构成。每个角色一句话职责。",
    "input_schema": {
        "type": "object",
        "properties": {
            "roles": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "角色名称(中文,如 前端工程师 / 后端工程师 / UI 设计师)",
                        },
                        "brief": {
                            "type": "string",
                            "description": "一句话职责描述,不超过 30 字",
                        },
                        "assigned_requirement_ids": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "该角色负责的需求 ID 列表(从输入的 requirements 中选)",
                        },
                    },
                    "required": ["name", "brief", "assigned_requirement_ids"],
                },
            },
        },
        "required": ["roles"],
    },
}

TEAM_ESTIMATE_PROMPT_TEMPLATE = """你是项目经理。根据以下需求列表,预估完成项目所需的最小角色构成。

# 需求列表
{requirements_text}

# 规则
- 角色数量控制在 2-5 个之间(不要为简单项目堆砌角色)
- 每个角色至少负责 1 条需求(不要凭空造角色)
- 每条需求至少被 1 个角色负责(不要遗漏需求)
- 同一条需求可以被多个角色协同负责(只在确实需要协作时使用)
- 不要输出 skill / 工具 / system prompt 等细节,只输出角色名 + 职责

调用 estimate_team_roles 工具返回结构化结果。
"""

# Per-call LLM timeout (seconds). Estimator failures should not block the
# main requirement-confirmation flow, so timeout aggressively.
_LLM_TIMEOUT = 60


def _build_client(purpose: str = "suggest_agents") -> tuple[Any, str]:
    """Build an Anthropic-compatible client + model name.

    Imported lazily and isolated as a single function so tests can patch it
    without monkeypatching the entire anthropic SDK.

    Args:
        purpose (`str`):
            LLM purpose key recognised by ``get_agent_llm_config``.
            Reuses ``suggest_agents`` until a dedicated purpose is seeded.

    Returns:
        `tuple[Any, str]`:
            ``(client, model)`` where ``client`` is an ``anthropic.Anthropic``
            instance configured with the project's auth + base_url, and
            ``model`` is the configured model name.
    """
    from agentscope.scripts._llm_config import get_agent_llm_config
    from anthropic import Anthropic

    cfg = get_agent_llm_config(purpose=purpose)
    api_key = cfg["api_key"]
    base_url = cfg["base_url"]
    model = cfg["model"]
    if not api_key:
        raise ValueError(
            f"No api_key configured for purpose={purpose}; "
            f"check LLMConfig admin or env"
        )

    client = Anthropic(
        api_key=api_key,
        base_url=base_url or None,
        timeout=_LLM_TIMEOUT,
    )
    return client, model


def _format_requirements_text(requirements: list[dict[str, Any]]) -> str:
    """Render requirement list as a numbered Markdown block for the prompt."""
    lines: list[str] = []
    for idx, req in enumerate(requirements, start=1):
        rid = req.get("id", f"req-{idx}")
        content = req.get("content", "").strip()
        lines.append(f"{idx}. [{rid}] {content}")
    return "\n".join(lines)


def estimate_team(requirements: list[dict[str, Any]]) -> dict[str, Any]:
    """Run a single LLM call to estimate team roles for the given requirements.

    The output is intentionally narrow: just role name, one-line brief,
    and which requirement_ids the role owns. Skill packs and system_prompt
    are *not* part of this stage; they are decided at R5 round-table.

    Failure is silent: any exception, parse failure, or empty output yields
    ``{"roles": [], "error": "<reason>"}``. Callers (``chat_stream_task``,
    ``confirm_team`` view) treat empty roles as a fallback signal and use
    a single "通用工程师" role as a safety net.

    Args:
        requirements (`list[dict[str, Any]]`):
            List of dicts with keys ``id`` and ``content``.

    Returns:
        `dict[str, Any]`:
            ``{"roles": [...], "error": str}``. ``error`` is an empty
            string on success.
    """
    if not requirements:
        return {"roles": [], "error": "empty requirements list"}

    try:
        client, model = _build_client()
    except Exception as exc:
        logger.warning("[team_estimator] _build_client failed: %s", exc)
        return {"roles": [], "error": str(exc)}

    prompt = TEAM_ESTIMATE_PROMPT_TEMPLATE.format(
        requirements_text=_format_requirements_text(requirements),
    )

    try:
        msg = client.messages.create(
            model=model,
            max_tokens=2048,
            messages=[{"role": "user", "content": prompt}],
            tools=[TEAM_ESTIMATE_TOOL],
            tool_choice={"type": "tool", "name": "estimate_team_roles"},
            extra_body={"thinking": {"type": "disabled"}},
        )
    except Exception as exc:
        logger.warning("[team_estimator] LLM call failed: %s", exc)
        return {"roles": [], "error": str(exc)}

    for block in (getattr(msg, "content", None) or []):
        if getattr(block, "type", None) == "tool_use" and getattr(block, "name", None) == "estimate_team_roles":
            tool_input = getattr(block, "input", {}) or {}
            roles = tool_input.get("roles", [])
            if isinstance(roles, list):
                logger.info("[team_estimator] returned %d role(s)", len(roles))
                return {"roles": roles, "error": ""}
            return {"roles": [], "error": "tool_use input.roles not a list"}

    return {"roles": [], "error": "LLM returned no tool_use block"}
```

- [ ] **Step 4: Re-run tests, verify they pass**

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/team_estimator_test.py -v 2>&1 | tail -10
```

Expected: 4 passed.

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
git add api/team_estimator.py tests/team_estimator_test.py
git commit -m "feat(api): add lightweight team-role estimator

Three-field schema (name, brief, assigned_requirement_ids).
Replaces the heavy execution/suggest_agents pipeline. Failure
is silent: any exception or parse error yields empty roles +
error string. Callers fall back to a single 通用工程师 role."
```

---

### Task 2: Wire estimator into `chat_stream_task`

**Files:**
- Modify: `backend/api/tasks/chat_tasks.py:1011` (after `requirements_final` handling)

- [ ] **Step 1: Read current `requirements_final` handler**

```bash
sed -n '1000,1080p' /Users/prayer/yiju/backend/.worktrees/skills-on-demand/api/tasks/chat_tasks.py
```

Locate where the `requirements_final` event finishes saving, then identify the safe insertion point (right after the `for req in implicit_reqs_final:` loop completes and before the next `elif event['type'] == ...` branch).

- [ ] **Step 2: Append three SSE events + Project.team_plan persist**

Insert after the `requirements_final` handler block, inside the same `for event in stream` loop:

```python
            elif event['type'] == 'requirements_final':
                # ── existing save logic stays ──
                # ... (unchanged)

                # ── new: estimate team and pub three events ──
                from api.team_estimator import estimate_team
                from api.models import Project

                pub('team_estimate_start', {
                    'message': 'Estimating team composition...',
                })

                all_saved = _requirements_created + _requirements_updated
                estimator_input = [
                    {"id": r['id'], "content": r['content']}
                    for r in all_saved
                ]
                estimate = estimate_team(estimator_input)
                roles = estimate.get('roles', [])

                for idx, role in enumerate(roles):
                    pub('role_estimate', {
                        'role': role,
                        'index': idx,
                        'total': len(roles),
                    })

                # `Project.main_conversation` is a OneToOneField — reverse on Conversation
                # is `as_main_project`. There is no `Project.conversation` field
                # (Conversation -> Project FK exists but its reverse name is `conversations`,
                # plural). So filtering Project by main_conversation is the only
                # safe lookup; if no project found, silently skip persist.
                team_project = Project.objects.filter(
                    main_conversation=conversation,
                ).first()
                if team_project is not None:
                    team_project.team_plan = roles
                    team_project.save(update_fields=['team_plan', 'updated_at'])

                pub('team_estimate_end', {
                    'role_count': len(roles),
                    'error': estimate.get('error', ''),
                })
```

> **Note:** The exact placement and `_requirements_created` / `_requirements_updated` references must match the existing code. If the existing handler uses different variable names, adapt the snippet — but keep the `_requirements_created + _requirements_updated` semantic (all reqs visible to the user). Do not touch the existing save loop.

- [ ] **Step 3: Add a smoke test that mocks the LLM**

Write `backend/.worktrees/skills-on-demand/tests/chat_stream_team_estimate_test.py`:

```python
# -*- coding: utf-8 -*-
"""Smoke test: chat_stream_task pubs team_estimate_* events after requirements_final."""

from __future__ import annotations

from unittest.mock import patch

import pytest


@pytest.mark.skip(reason="Integration smoke - run manually after Task 2 wires up")
def test_chat_stream_task_pubs_team_estimate_events(monkeypatch):
    """When the stream emits requirements_final, three new events follow."""
    # Real verification is done end-to-end on staging via Centrifugo log.
    # Unit-level coverage is in tests/team_estimator_test.py.
    pass
```

(Skipped placeholder — full chat_stream_task integration tests are run via
`tests/test_chat_exec.py` end-to-end on staging in Task 16.)

- [ ] **Step 4: Smoke-import the modified module**

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
DJANGO_SETTINGS_MODULE=backend.settings_test python -c "from api.tasks.chat_tasks import chat_stream_task; print('OK')"
```

Expected: `OK`. No ImportError.

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
git add api/tasks/chat_tasks.py tests/chat_stream_team_estimate_test.py
git commit -m "feat(chat): pub team_estimate_* SSE events after requirements_final

Calls api.team_estimator.estimate_team() and persists output to
Project.team_plan. Three new SSE events: team_estimate_start,
role_estimate (per role), team_estimate_end. Estimator failure
yields empty roles + error string in team_estimate_end."
```

---

### Task 3: Rewrite `confirm_team` view + tests

> **⚠️ Plan drift (recorded after implementation):** the snippets below had 5 model-field hallucinations that the implementer caught and fixed. Authoritative implementation is commits `5752584d` (initial) + `bbd2a38a` (review polish). Drift notes:
> 1. `TeamMember` model has NO `template` / `order` / `tenant` fields (verified `api/models.py:637-674`). `template=` belongs on `Agent.objects.create(...)` (Agent has `template` at `api/models.py:126`). The OLD `confirm_team` already followed this pattern; new code does too.
> 2. `Requirement` has no `requirement_id` field; use `id` (DB PK) and `str()` it to match the team_estimator tool-schema array-of-string contract.
> 3. `Conversation.project` reverse FK is `conversations` (plural, not Django default `conversation_set`).
> 4. `TenantQuerySetMixin` returns `qs.none()` when `request.tenant=None`. Tests need `patch.object(ProjectViewSet, 'get_queryset', lambda self: Project.objects.all())` per-test bypass.
> 5. Test fixture must create the Requirements FIRST then assemble `team_plan` referring to their IDs (not the other way around).
> Additionally: response shape is now bare `[TeamMemberSerializer.data]` (intentional; frontend Task 12 updates the consumer in the same branch). `project.phase` and `project.member_count` are deliberately not updated here — `phase` gets re-set by `execute_project_a2a` (`orchestration/tasks.py:665`); `member_count` is a `SerializerMethodField` that recomputes on read (`api/serializers.py:263`).

**Files:**
- Modify: `backend/api/views.py:383`
- Create: `backend/tests/confirm_team_test.py`

- [ ] **Step 1: Write failing tests**

Write `backend/.worktrees/skills-on-demand/tests/confirm_team_test.py`:

```python
# -*- coding: utf-8 -*-
"""Tests for ProjectViewSet.confirm_team after team_plan-driven rewrite."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.test import TestCase
from rest_framework.test import APIClient

from api.models import Conversation, Project, Requirement


def _make_project_with_team_plan(team_plan):
    """Build a Project + Conversation + 2 Requirements + given team_plan."""
    project = Project.objects.create(name="P1", team_plan=team_plan)
    conv = Conversation.objects.create(project=project)
    project.main_conversation = conv
    project.save(update_fields=["main_conversation"])
    Requirement.objects.create(
        conversation=conv,
        content="login page",
        requirement_id="req-1",
    )
    Requirement.objects.create(
        conversation=conv,
        content="dashboard",
        requirement_id="req-2",
    )
    return project, conv


@pytest.mark.django_db
def test_confirm_team_creates_agents_from_team_plan():
    """team_plan with 2 roles -> 2 Agent + 2 TeamMember rows."""
    project, conv = _make_project_with_team_plan([
        {
            "name": "前端工程师",
            "brief": "搭建页面与交互",
            "assigned_requirement_ids": ["req-1"],
        },
        {
            "name": "后端工程师",
            "brief": "实现接口与数据",
            "assigned_requirement_ids": ["req-2"],
        },
    ])

    client = APIClient()
    client.force_authenticate(user=None)  # auth bypass for unit-level test
    resp = client.post(
        f"/api/v1/projects/{project.id}/confirm-team/",
        {"conversation_id": str(conv.id)},
        format="json",
    )

    assert resp.status_code == 200, resp.content
    project.refresh_from_db()
    assert project.team_members.count() == 2
    names = sorted(tm.agent.name for tm in project.team_members.all())
    assert names == ["前端工程师", "后端工程师"]


@pytest.mark.django_db
def test_confirm_team_falls_back_to_generic_role_when_team_plan_empty():
    """Empty team_plan -> single 通用工程师 owning all requirements."""
    project, conv = _make_project_with_team_plan([])

    client = APIClient()
    client.force_authenticate(user=None)
    resp = client.post(
        f"/api/v1/projects/{project.id}/confirm-team/",
        {"conversation_id": str(conv.id)},
        format="json",
    )

    assert resp.status_code == 200, resp.content
    project.refresh_from_db()
    assert project.team_members.count() == 1
    only = project.team_members.first()
    assert only.agent.name == "通用工程师"
    assigned = only.agent.profile_json.get("assigned_requirements", [])
    assert sorted(assigned) == ["req-1", "req-2"]


@pytest.mark.django_db
def test_confirm_team_does_not_overwrite_existing_main_conversation():
    """If main_conversation is already set, confirm_team must not change it."""
    project, conv = _make_project_with_team_plan([
        {"name": "通用", "brief": "ok", "assigned_requirement_ids": ["req-1"]},
    ])
    original_main = project.main_conversation

    client = APIClient()
    client.force_authenticate(user=None)
    resp = client.post(
        f"/api/v1/projects/{project.id}/confirm-team/",
        {"conversation_id": str(conv.id)},
        format="json",
    )
    assert resp.status_code == 200, resp.content
    project.refresh_from_db()
    assert project.main_conversation_id == original_main.id
```

- [ ] **Step 2: Run tests, verify they fail**

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/confirm_team_test.py -v 2>&1 | tail -20
```

Expected: tests fail because the existing `confirm_team` requires `selections` (raises `BusinessError 4990003` when missing).

- [ ] **Step 3: Replace `confirm_team` body**

Read the current `confirm_team` (lines 383–500 of `backend/api/views.py`) and replace with:

```python
    @action(detail=True, methods=["post"], url_path="confirm-team")
    def confirm_team(self, request, pk=None):
        """Confirm team based on Project.team_plan estimated during chat-stream.

        Reads roles from ``Project.team_plan`` (populated by the in-stream
        team_estimator). Falls back to a single "通用工程师" role owning all
        requirements when team_plan is empty (estimator failed).

        Body:
            {"conversation_id": "<uuid>"}  # optional; used to maintain
                                            # Conversation <-> Project link

        Returns:
            ``[TeamMemberSerializer.data]`` with HTTP 200.
        """
        import uuid
        from django.db import transaction
        # Lazy import: execution.views.* lazy-imports api.models, so a
        # top-level import here would cycle; function-scope is safe.
        from execution.views import _infer_template_from_name

        project = self.get_object()
        conversation_id = request.data.get("conversation_id")
        tenant = getattr(request, 'tenant', None)

        roles = project.team_plan or []
        # Detect old-schema entries (had `role` / `library_agent` etc.); treat
        # as empty so we go through the fallback path on legacy projects.
        roles = [r for r in roles if isinstance(r, dict) and r.get("name")]

        if not roles:
            all_req_ids = list(
                Requirement.objects
                .filter(conversation__in=project.conversation_set.all())
                .values_list('requirement_id', flat=True)
            )
            roles = [{
                "name": "通用工程师",
                "brief": "负责完成所有需求",
                "assigned_requirement_ids": all_req_ids,
            }]

        created_agents = []
        team_members = []

        with transaction.atomic():
            project.team_members.all().delete()

            for idx, role in enumerate(roles):
                agent_no = f"Agent-{project.id}-{idx + 1}-{uuid.uuid4().hex[:6]}"
                runtime_id = f"metaso_{uuid.uuid4().hex[:8]}"
                role_name = role["name"]
                role_brief = role.get("brief", "")
                assigned_req_ids = role.get("assigned_requirement_ids", [])

                agent = Agent.objects.create(
                    name=role_name,
                    agent_no=agent_no,
                    duty=role_brief,
                    detail=role_brief,
                    source_type=Agent.SourceType.METASO,
                    runtime_agent_id=runtime_id,
                    knowledge_collection=runtime_id.replace("-", "_"),
                    knowledge_initialized=False,
                    profile_json={
                        "tags": [],
                        "domains": [],
                        "system_prompt": "",
                        "search_query": "",
                        "assigned_requirements": assigned_req_ids,
                        "priority": "medium",
                        "mcp_configs": [],
                        "skills_search_queries": [],
                        "skill_ids": [],
                    },
                    tags=[],
                    domains=[],
                    tenant=tenant,
                )
                created_agents.append(agent)

                tm = TeamMember.objects.create(
                    project=project,
                    agent=agent,
                    template=_infer_template_from_name(role_name),
                    order=idx,
                )
                team_members.append(tm)

            if conversation_id and not project.main_conversation_id:
                try:
                    conv = Conversation.objects.get(id=conversation_id)
                    project.main_conversation = conv
                    project.save(update_fields=['main_conversation', 'updated_at'])
                except Conversation.DoesNotExist:
                    pass

        return Response(
            TeamMemberSerializer(team_members, many=True).data,
            status=status.HTTP_200_OK,
        )
```

> **Important:** Before pasting, read the current file's imports (lines 1–60) to confirm `Agent`, `TeamMember`, `Conversation`, `Requirement`, `TeamMemberSerializer`, `Response`, and `status` are already imported at module level. If any are missing, add them — do not introduce inline imports beyond the existing `_infer_template_from_name` lazy import that the old code already uses.

- [ ] **Step 4: Re-run tests, verify pass**

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/confirm_team_test.py -v 2>&1 | tail -10
```

Expected: 3 passed.

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
git add api/views.py tests/confirm_team_test.py
git commit -m "refactor(api): rewrite confirm_team to read Project.team_plan

No more 'selections' parameter; the team is fully determined by the
in-stream estimator output saved to team_plan. Empty team_plan
falls back to a single 通用工程师 role owning every requirement.
Existing main_conversation link is preserved across re-confirm."
```

---

### Task 4: Update `Project.team_plan` field metadata + migration

**Files:**
- Modify: `backend/api/models.py:368-373`
- Create (auto): `backend/api/migrations/00NN_team_plan_help_text.py`

- [ ] **Step 1: Update field metadata**

Edit `backend/.worktrees/skills-on-demand/api/models.py` lines 368–373:

```python
    team_plan = models.JSONField(
        default=list,
        blank=True,
        verbose_name="Team plan from team_estimator",
        help_text="api.team_estimator 生成的角色快照: [{name, brief, assigned_requirement_ids}]"
    )
```

- [ ] **Step 2: Generate the schema-only migration**

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
DJANGO_SETTINGS_MODULE=backend.settings_test python manage.py makemigrations api
ls -la api/migrations/ | tail -3
```

Expected: a new file like `00NN_alter_project_team_plan.py` appears.

- [ ] **Step 3: Verify migration is metadata-only (no DB schema change)**

```bash
cat api/migrations/$(ls -t api/migrations/ | head -1)
```

Expected: an `AlterField` operation with only `verbose_name` / `help_text` changed — no column drop/add.

- [ ] **Step 4: Apply migration on local DB to verify**

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
DJANGO_SETTINGS_MODULE=backend.settings_test python manage.py migrate api
```

Expected: migration applied successfully.

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
git add api/models.py api/migrations/
git commit -m "chore(models): update Project.team_plan metadata for new schema

team_plan now stores [{name, brief, assigned_requirement_ids}]
written by api.team_estimator (replaces the old library_agent /
metaso_agent / score 7-field schema). Schema-only migration."
```

---

### Task 5: Move `_compute_parent_requirement_indices` out of `suggest_agents_stream.py`

**Files:**
- Create: `backend/execution/_dep_indices.py`
- Modify: `backend/execution/tasks.py:1626` (import path)

- [ ] **Step 1: Read the current function**

```bash
sed -n '462,520p' /Users/prayer/yiju/backend/.worktrees/skills-on-demand/execution/suggest_agents_stream.py
```

Note the full function body (signature + dependencies); copy it verbatim into the new file.

- [ ] **Step 2: Create `_dep_indices.py` with the function**

Write `backend/.worktrees/skills-on-demand/execution/_dep_indices.py`:

```python
# -*- coding: utf-8 -*-
"""Helper for computing parent-requirement indices.

Extracted from the now-deleted ``execution/suggest_agents_stream.py``
because ``execution/tasks.py:suggest_agents_task`` (also deleted in this
plan) was the only consumer; isolating the function lets us delete
``suggest_agents_stream.py`` without breaking imports if any other
caller is added in the future.
"""

# <PASTE EXACT FUNCTION FROM SUGGEST_AGENTS_STREAM HERE>
```

> **Implementation note:** Replace the placeholder line with the verbatim function body read in Step 1. Do not modify the function signature or behavior — this is a rename-and-relocate operation only.

- [ ] **Step 3: Update `execution/tasks.py:1626` import**

In `backend/.worktrees/skills-on-demand/execution/tasks.py`, change:

```python
        from execution.suggest_agents_stream import _compute_parent_requirement_indices
```

to:

```python
        from execution._dep_indices import _compute_parent_requirement_indices
```

> **Note:** This `tasks.py:1626` import is inside `suggest_agents_task` which is deleted in Task 6. After Task 6 the import line itself is gone. Task 5 is a safety net so the codebase compiles cleanly between commits.

- [ ] **Step 4: Verify no other callers**

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
grep -rn "_compute_parent_requirement_indices" --include="*.py" 2>/dev/null
```

Expected: only `execution/_dep_indices.py` (the definition) and `execution/tasks.py` (the surviving import).

- [ ] **Step 5: Smoke-import + commit**

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
DJANGO_SETTINGS_MODULE=backend.settings_test python -c "from execution._dep_indices import _compute_parent_requirement_indices; print('OK')"
git add execution/_dep_indices.py execution/tasks.py
git commit -m "refactor(execution): relocate _compute_parent_requirement_indices

Move from suggest_agents_stream.py (about to be deleted) to a
dedicated _dep_indices.py module. Update execution/tasks.py import."
```

---

### Task 6: Delete `suggest_agents_task` Celery task + `SuggestAgentsStreamView` + URL

**Files:**
- Modify: `backend/execution/tasks.py` (delete lines 1563–1827, the entire `suggest_agents_task`)
- Modify: `backend/execution/views.py` (delete `SuggestAgentsStreamView` class — confirm exact line range with grep before editing)
- Modify: `backend/backend/urls.py:75` (delete the `suggest-agents-stream` route)
- Modify: `backend/execution/serializers.py` (delete `SuggestAgentsRequestSerializer` if present)

- [ ] **Step 1: Find exact end-of-file boundary for `suggest_agents_task`**

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
awk 'NR==1563,NR==1827{print NR": "$0}' execution/tasks.py | tail -5
echo "---"
wc -l execution/tasks.py
```

Expected: `tasks.py` is 1827 lines, and lines 1563–1827 are the `suggest_agents_task` body (verified in spec).

- [ ] **Step 2: Delete the Celery task**

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
sed -i '' '1563,1827d' execution/tasks.py
wc -l execution/tasks.py
```

Expected: `1562 execution/tasks.py`.

- [ ] **Step 3: Find and delete `SuggestAgentsStreamView`**

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
grep -n "^class SuggestAgentsStreamView\|^class \|^def " execution/views.py | head -30
```

Find the line where `SuggestAgentsStreamView` starts and where the next top-level `class`/`def` starts. Delete the lines in between. Example: if `SuggestAgentsStreamView` is at line 791 and the next `class` is at line 850, run:

```bash
sed -i '' '791,849d' execution/views.py
```

Then grep again to verify no orphan `import suggest_agents_stream` remains:

```bash
grep -n "suggest_agents_stream\|SuggestAgentsStreamView" execution/views.py
```

Expected: no matches.

- [ ] **Step 4: Delete the URL route**

In `backend/.worktrees/skills-on-demand/backend/urls.py`, find and delete the line:

```python
    path('api/v1/projects/<int:project_id>/suggest-agents-stream/', SuggestAgentsStreamView.as_view(), name='project-suggest-agents-stream'),
```

Also delete the corresponding `from execution.views import ..., SuggestAgentsStreamView, ...` import (or just remove `SuggestAgentsStreamView` from the comma-separated import list).

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
grep -n "suggest-agents-stream\|SuggestAgentsStreamView" backend/urls.py
```

Expected: no matches.

- [ ] **Step 5: Delete `SuggestAgentsRequestSerializer` if present**

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
grep -n "SuggestAgentsRequestSerializer" execution/serializers.py 2>/dev/null
```

If found, delete the class. If not present, skip.

- [ ] **Step 6: Smoke-import + run a Django check**

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
DJANGO_SETTINGS_MODULE=backend.settings_test python manage.py check 2>&1 | tail -10
```

Expected: `System check identified no issues`.

- [ ] **Step 7: Commit**

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
git add execution/tasks.py execution/views.py backend/urls.py execution/serializers.py
git commit -m "remove(execution): delete suggest_agents_task + URL + view

The team-estimator pipeline now runs inline in chat_stream_task,
making the dedicated /suggest-agents-stream/ endpoint and its
Celery task obsolete. Also remove SuggestAgentsRequestSerializer."
```

---

### Task 7: Delete `suggest_agents_stream.py` + `suggest_agents.py` + downstream sync views

> **⚠️ Plan scope expanded after Task 6 spec review (2026-05-10):** The Task 6 spec reviewer found that `SuggestAgentsView` (`execution/views.py:733-789`) and `RankAgentsView` (`execution/views.py:850-915`) both import from `execution.suggest_agents`. Deleting `suggest_agents.py` without removing these two views first would cause ImportError at module load. Since the user-stated goal is to remove the entire library-matching concept (agents are templates+skills now, library matching is meaningless), Task 7 now also deletes these two views, their URL routes, and their request/response serializers. Frontend Task 12 will independently delete `suggestAgents` / `suggestAgentsEnhanced` consumers in the same branch.

**Files:**
- Delete: `backend/execution/suggest_agents_stream.py`
- Delete: `backend/execution/suggest_agents.py`
- Modify: `backend/execution/views.py` — delete `SuggestAgentsView` (lines ~733-789) AND `RankAgentsView` (lines ~850-915, verify with grep)
- Modify: `backend/backend/urls.py` — delete `/api/v1/projects/<int:project_id>/suggest-agents/` route AND any `rank-agents` route + `SuggestAgentsView` / `RankAgentsView` imports
- Modify: `backend/execution/serializers.py` — delete `SuggestAgentsRequestSerializer`, `SuggestAgentsResponseSerializer`, `RankAgentsRequestSerializer`, `RankAgentsResponseSerializer` if present

- [ ] **Step 1: Locate the two surviving views and their dependencies**

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
grep -n "^class SuggestAgentsView\|^class RankAgentsView\|^class \|^def " execution/views.py | head -40
grep -n "from execution.suggest_agents\|import execution.suggest_agents\|from .suggest_agents" --include="*.py" -r 2>/dev/null
grep -n "SuggestAgentsView\|RankAgentsView\|suggest-agents/\|rank-agents/" backend/urls.py
grep -n "SuggestAgentsRequestSerializer\|SuggestAgentsResponseSerializer\|RankAgentsRequestSerializer\|RankAgentsResponseSerializer" execution/serializers.py
```

Expected: only `SuggestAgentsView` / `RankAgentsView` in `execution/views.py` import from `execution/suggest_agents`. URL routes for both views in `backend/urls.py`. Several serializers in `execution/serializers.py`.

- [ ] **Step 1.5: Delete `SuggestAgentsView` + `RankAgentsView` + URL routes + serializers**

a. Find exact line ranges for the two view classes (use grep output from Step 1). Delete each class with `sed -i '' 'X,Yd'` or via Edit tool.

b. In `backend/urls.py`: delete the route lines for `suggest-agents/` (NOT `suggest-agents-stream/` — that was already deleted in Task 6) and `rank-agents/` if present. Also remove `SuggestAgentsView` and `RankAgentsView` from any `from execution.views import (...)` import block.

c. In `execution/serializers.py`: delete the four serializer classes if present.

d. Verify clean:
```bash
grep -rn "SuggestAgentsView\|RankAgentsView\|suggest-agents/\|rank-agents/" --include="*.py" 2>/dev/null
```
Expected: zero matches in production code (test files referencing them must also be checked — flag if any test file still imports them).

- [ ] **Step 2: Verify no remaining imports of suggest_agents.py**

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
grep -rn "from execution.suggest_agents\|import execution.suggest_agents\|from .suggest_agents" --include="*.py" 2>/dev/null
```

Expected: zero matches (all consumers deleted in Tasks 5, 6, and Step 1.5 of Task 7).

- [ ] **Step 2.5: Delete the two files**

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
rm execution/suggest_agents_stream.py execution/suggest_agents.py
ls execution/suggest_agents* 2>/dev/null && echo "FAIL: files still exist" || echo "OK: deleted"
```

Expected: `OK: deleted`.

- [ ] **Step 3: Django check + import sweep**

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
DJANGO_SETTINGS_MODULE=backend.settings_test python manage.py check 2>&1 | tail -5
DJANGO_SETTINGS_MODULE=backend.settings_test python -c "import execution.tasks; import execution.views; print('imports OK')"
```

Expected: both clean.

- [ ] **Step 4: Run all backend tests to catch any silent breakage**

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/ -x --ignore=tests/stress 2>&1 | tail -15
```

Expected: existing pass rate stays the same; no new failures introduced by missing `suggest_agents` module.

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
git add -u execution/
git commit -m "remove(execution): delete suggest_agents.py and suggest_agents_stream.py

Library-agent matching (vector + text + score) and the heavy 7-field
LLM schema are obsolete after agents became templates+skills.
Total: -1633 lines."
```

---

### Task 8: `RequirementsLayout` — add tab framework + state + types

**Files:**
- Modify: `frontend/src/components/RequirementsLayout/RequirementsLayout.tsx`
- Create: `frontend/src/components/RequirementsLayout/RequirementsLayout.test.tsx`

- [ ] **Step 1: Write failing tests (tab switching)**

Write `frontend/.worktrees/skills-on-demand/src/components/RequirementsLayout/RequirementsLayout.test.tsx`:

```tsx
import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { RequirementsLayout } from "./RequirementsLayout";
import type { Requirement } from "./RequirementsLayout";

const baseProps = {
  messages: [],
  requirements: [
    { id: "r1", content: "login", type: "需求" as const, isImplicit: false },
    { id: "r2", content: "guess1", type: "需求" as const, isImplicit: true },
  ] satisfies Requirement[],
};

describe("RequirementsLayout team tab", () => {
  it("renders three tabs with counts", () => {
    render(<RequirementsLayout {...baseProps} estimatedRoles={[]} />);
    expect(screen.getByText(/明确提及 1/)).toBeInTheDocument();
    expect(screen.getByText(/猜您想要 1/)).toBeInTheDocument();
    expect(screen.getByText(/团队 0/)).toBeInTheDocument();
  });

  it("disables the team tab when no roles and not loading", () => {
    render(<RequirementsLayout {...baseProps} estimatedRoles={[]} />);
    const teamTab = screen.getByRole("button", { name: /团队/ });
    expect(teamTab).toBeDisabled();
  });

  it("enables the team tab when isTeamEstimating is true", () => {
    render(
      <RequirementsLayout
        {...baseProps}
        estimatedRoles={[]}
        isTeamEstimating
      />,
    );
    const teamTab = screen.getByRole("button", { name: /团队/ });
    expect(teamTab).not.toBeDisabled();
  });

  it("switches active tab when team tab is clicked (with roles)", () => {
    render(
      <RequirementsLayout
        {...baseProps}
        estimatedRoles={[
          {
            name: "前端工程师",
            brief: "搭建页面与交互",
            assignedRequirementIds: ["r1"],
          },
        ]}
      />,
    );
    const teamTab = screen.getByRole("button", { name: /团队 1/ });
    expect(teamTab).not.toBeDisabled();
    fireEvent.click(teamTab);
    expect(screen.getByText("前端工程师")).toBeInTheDocument();
    expect(screen.getByText("搭建页面与交互")).toBeInTheDocument();
  });

  it("shows error message when teamEstimateError is set", () => {
    render(
      <RequirementsLayout
        {...baseProps}
        estimatedRoles={[]}
        teamEstimateError="LLM timeout"
      />,
    );
    const teamTab = screen.getByRole("button", { name: /团队/ });
    fireEvent.click(teamTab);
    expect(screen.getByText(/团队估算失败/)).toBeInTheDocument();
  });
});
```

- [ ] **Step 2: Run tests, verify they fail**

```bash
cd /Users/prayer/yiju/frontend/.worktrees/skills-on-demand
npx vitest run src/components/RequirementsLayout/RequirementsLayout.test.tsx 2>&1 | tail -20
```

Expected: tests fail because the component does not yet accept `estimatedRoles` / `isTeamEstimating` / `teamEstimateError` props and only renders 2 tabs.

- [ ] **Step 3: Update component types and props**

In `frontend/.worktrees/skills-on-demand/src/components/RequirementsLayout/RequirementsLayout.tsx`:

After the existing `Requirement` interface (around line 43), add:

```typescript
export interface EstimatedRole {
  name: string;
  brief: string;
  assignedRequirementIds: string[];
}
```

In the `RequirementsLayoutProps` interface (around line 45), add:

```typescript
  // P-E: in-stream team estimator
  estimatedRoles?: EstimatedRole[];
  isTeamEstimating?: boolean;
  teamEstimateError?: string;
```

- [ ] **Step 4: Add tab state + replace tabs bar with three buttons**

Inside the component function body, near the other `useState` hooks, add:

```typescript
  const [activeTab, setActiveTab] = useState<"explicit" | "implicit" | "team">("explicit");
```

Replace the existing tabs-bar block (currently `RequirementsLayout.tsx:489-512`, the two non-button divs for `明确提及` / `猜您想要`) with:

```tsx
        {/* 标签栏:明确提及 / 猜您想要 / 团队 */}
        <div className="requirements-layout-v2__tabs-bar--new-style requirements-layout__tabs-bar--new-style">
          <button
            type="button"
            onClick={() => setActiveTab("explicit")}
            className={cn(
              "requirements-layout-v2__tab--new-style requirements-layout__tab--new-style",
              "requirements-layout-v2__tab--explicit requirements-layout__tab--explicit",
              activeTab === "explicit" && "requirements-layout__tab--active",
            )}
          >
            <span className="requirements-layout-v2__tab-dot--explicit requirements-layout__tab-dot--explicit">
              ●
            </span>
            明确提及 {explicitCount}
          </button>
          <button
            type="button"
            onClick={() => setActiveTab("implicit")}
            className={cn(
              "requirements-layout-v2__tab--new-style requirements-layout__tab--new-style",
              "requirements-layout-v2__tab--implicit requirements-layout__tab--implicit",
              activeTab === "implicit" && "requirements-layout__tab--active",
            )}
          >
            <span className="requirements-layout-v2__tab-dot--implicit requirements-layout__tab-dot--implicit">
              ▲
            </span>
            猜您想要 {implicitCount}
          </button>
          <button
            type="button"
            onClick={() => setActiveTab("team")}
            disabled={!props.estimatedRoles?.length && !props.isTeamEstimating}
            className={cn(
              "requirements-layout-v2__tab--new-style requirements-layout__tab--new-style",
              "requirements-layout__tab--team",
              activeTab === "team" && "requirements-layout__tab--active",
            )}
          >
            <span className="requirements-layout__tab-dot--team">◆</span>
            团队 {props.estimatedRoles?.length ?? 0}
            {props.isTeamEstimating && (
              <Loader2 size={12} className="animate-spin" style={{ marginLeft: 6 }} />
            )}
          </button>
        </div>
```

> **Note:** The component signature is `export function RequirementsLayout(props: RequirementsLayoutProps)` if it uses `props`, or destructured `{ messages, requirements, ... }` if not. Adapt the `props.estimatedRoles` references to match the existing destructuring pattern. Read lines 78–110 of the file before editing to confirm.

- [ ] **Step 5: Re-run only the count + disabled tests**

```bash
cd /Users/prayer/yiju/frontend/.worktrees/skills-on-demand
npx vitest run src/components/RequirementsLayout/RequirementsLayout.test.tsx -t "renders three tabs" 2>&1 | tail -10
npx vitest run src/components/RequirementsLayout/RequirementsLayout.test.tsx -t "disables the team tab" 2>&1 | tail -10
npx vitest run src/components/RequirementsLayout/RequirementsLayout.test.tsx -t "enables the team tab" 2>&1 | tail -10
```

Expected: 3 of 5 tests now pass; the 2 content-rendering tests still fail (Task 9 fixes those).

- [ ] **Step 6: Commit**

```bash
cd /Users/prayer/yiju/frontend/.worktrees/skills-on-demand
git add src/components/RequirementsLayout/RequirementsLayout.tsx src/components/RequirementsLayout/RequirementsLayout.test.tsx
git commit -m "feat(layout): add team tab framework to RequirementsLayout

New EstimatedRole type, three switchable tabs (explicit/implicit/team),
and props for in-stream estimator state. Content-area role rendering
follows in the next commit."
```

---

### Task 9: `RequirementsLayout` — render role cards in team tab

**Files:**
- Modify: `frontend/src/components/RequirementsLayout/RequirementsLayout.tsx` (content area + CSS)
- Modify: `frontend/src/components/RequirementsLayout/RequirementsLayout.css` (minimal new styles)

- [ ] **Step 1: Wrap existing requirements list under tab condition**

Find the existing requirements list block (currently around lines 522–610, starting with `<div ref={requirementsRef} className={cn("requirements-layout__requirements--new-style"...`). Wrap the existing rendering in a conditional that filters by `activeTab`:

Change:
```tsx
{requirements.map((req) => (
  // ... existing card
))}
```

to:
```tsx
{activeTab === "explicit" &&
  requirements.filter((r) => !r.isImplicit).map((req) => (
    // ... existing card unchanged
  ))}
{activeTab === "implicit" &&
  requirements.filter((r) => r.isImplicit).map((req) => (
    // ... existing card unchanged
  ))}
{activeTab === "team" && (
  <TeamTabContent
    roles={props.estimatedRoles ?? []}
    requirements={requirements}
    isLoading={props.isTeamEstimating ?? false}
    error={props.teamEstimateError ?? ""}
  />
)}
```

> **Refactor note:** Do not duplicate the entire requirement-card JSX twice. Instead, extract the card JSX into a local helper `renderReqCard(req)` and call it from both `explicit` and `implicit` branches. This keeps the change minimal and readable.

- [ ] **Step 2: Add `TeamTabContent` sub-component**

At the bottom of `RequirementsLayout.tsx`, before the default export:

```tsx
interface TeamTabContentProps {
  roles: EstimatedRole[];
  requirements: Requirement[];
  isLoading: boolean;
  error: string;
}

function TeamTabContent({ roles, requirements, isLoading, error }: TeamTabContentProps) {
  const reqMap = new Map(requirements.map((r) => [r.id, r.content]));

  if (isLoading && roles.length === 0) {
    return (
      <div className="requirements-layout__team-empty">
        <Loader2 size={20} className="animate-spin" />
        <span>正在估算团队角色...</span>
      </div>
    );
  }
  if (error && roles.length === 0) {
    return (
      <div className="requirements-layout__team-error">
        <span>团队估算失败:{error}</span>
        <small>执行将使用通用工程师角色。</small>
      </div>
    );
  }
  if (roles.length === 0) {
    return (
      <div className="requirements-layout__team-empty">
        <span>暂无团队估算结果。</span>
      </div>
    );
  }
  return (
    <div className="requirements-layout__team-list">
      {roles.map((role, idx) => (
        <div key={`${role.name}-${idx}`} className="requirements-layout__role-card">
          <div className="requirements-layout__role-header">
            <span className="requirements-layout__role-icon">◆</span>
            <span className="requirements-layout__role-name">{role.name}</span>
          </div>
          <div className="requirements-layout__role-brief">{role.brief}</div>
          {role.assignedRequirementIds.length > 0 && (
            <div className="requirements-layout__role-reqs">
              <div className="requirements-layout__role-reqs-label">负责需求:</div>
              <ul>
                {role.assignedRequirementIds.map((rid) => (
                  <li key={rid}>
                    <span className="requirements-layout__req-id-chip">{rid}</span>
                    {reqMap.get(rid) ?? "(未知需求)"}
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      ))}
    </div>
  );
}
```

- [ ] **Step 3: Add minimal CSS for the new classes**

Append to `frontend/.worktrees/skills-on-demand/src/components/RequirementsLayout/RequirementsLayout.css`:

```css
.requirements-layout__tab--active {
  background: var(--color-brand-primary-lighter);
  font-weight: 600;
}
.requirements-layout__tab--team:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}
.requirements-layout__tab-dot--team {
  margin-right: 6px;
  color: var(--color-brand-primary);
}
.requirements-layout__team-list {
  padding: 16px 20px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.requirements-layout__role-card {
  border: 1px solid var(--color-border-secondary);
  border-radius: 10px;
  padding: 14px 16px;
  background: var(--color-bg-elevated);
}
.requirements-layout__role-header {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 15px;
  margin-bottom: 6px;
}
.requirements-layout__role-icon { color: var(--color-brand-primary); }
.requirements-layout__role-name { font-weight: 600; }
.requirements-layout__role-brief {
  color: var(--color-text-secondary);
  font-size: 13px;
  margin-bottom: 10px;
}
.requirements-layout__role-reqs {
  border-top: 1px dashed var(--color-border-tertiary);
  padding-top: 8px;
}
.requirements-layout__role-reqs-label {
  font-size: 12px;
  color: var(--color-text-tertiary);
  margin-bottom: 4px;
}
.requirements-layout__role-reqs ul {
  margin: 0;
  padding-left: 4px;
  list-style: none;
}
.requirements-layout__role-reqs li {
  font-size: 13px;
  padding: 2px 0;
}
.requirements-layout__req-id-chip {
  display: inline-block;
  background: var(--color-bg-secondary);
  color: var(--color-text-secondary);
  padding: 1px 6px;
  border-radius: 4px;
  margin-right: 6px;
  font-size: 11px;
}
.requirements-layout__team-empty,
.requirements-layout__team-error {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  padding: 40px 20px;
  gap: 8px;
  color: var(--color-text-secondary);
  font-size: 13px;
}
.requirements-layout__team-error { color: var(--color-error); }
```

- [ ] **Step 4: Re-run all tests, verify pass**

```bash
cd /Users/prayer/yiju/frontend/.worktrees/skills-on-demand
npx vitest run src/components/RequirementsLayout/RequirementsLayout.test.tsx 2>&1 | tail -10
```

Expected: all 5 tests pass.

- [ ] **Step 5: TypeScript check + commit**

```bash
cd /Users/prayer/yiju/frontend/.worktrees/skills-on-demand
npx tsc --noEmit 2>&1 | tail -10
git add src/components/RequirementsLayout/
git commit -m "feat(layout): render role cards in team tab

TeamTabContent sub-component handles loading / error / empty / list.
Each role card shows name + brief + bulleted list of assigned
requirements with content lookup."
```

---

### Task 10: `HomePage` — handle three new SSE events + state

> **⚠️ Architectural prerequisite from Task 8 spec review (2026-05-10):** the `RequirementsLayout` tab bar is rendered inside `renderRequirementsPanel()`, which is gated by `useV2Layout = showPrototypePreview || isDesignGenerating` (`RequirementsLayout.tsx:287`). At the HomePage callsite (`HomePage.tsx:1448`), `showPrototypePreview` defaults to `showDesignPreview || isDesignGenerating` — both false until the user triggers design preview. So **without an extra trigger, the team tab is invisible during the requirements-confirmation phase** (which is exactly when we want it visible).
>
> **Fix in this task:** also pass `showPrototypePreview={showDesignPreview || isDesignGenerating || estimatedRoles.length > 0 || isTeamEstimating}` so any team-estimate activity flips the requirements panel into V2 layout. (Or alternatively, expand the condition inside `RequirementsLayout.tsx` itself; either works. Pass-from-HomePage is cleaner since it doesn't couple the layout component to estimator semantics.)

**Files:**
- Modify: `frontend/src/pages/HomePage/HomePage.tsx`

- [ ] **Step 1: Add state hooks**

Near the other `useState` declarations in `HomePage.tsx` (around line 165 where `requirements` state is declared), add:

```typescript
import type { EstimatedRole } from "@/components/RequirementsLayout/RequirementsLayout";

// inside the component:
const [estimatedRoles, setEstimatedRoles] = useState<EstimatedRole[]>([]);
const [isTeamEstimating, setIsTeamEstimating] = useState(false);
const [teamEstimateError, setTeamEstimateError] = useState<string>("");
```

- [ ] **Step 2: Locate the chat-stream SSE event dispatch switch**

```bash
cd /Users/prayer/yiju/frontend/.worktrees/skills-on-demand
grep -n "case 'requirement_end'\|case 'requirements_final'\|case 'done'" src/pages/HomePage/HomePage.tsx | head -10
```

Find the switch block that handles SSE events (likely a series of `case '...'` branches).

- [ ] **Step 3: Add three new case branches**

Inside that switch block, before the `case 'done'` (or equivalent terminal case), add:

```typescript
case 'team_estimate_start':
  setIsTeamEstimating(true);
  setEstimatedRoles([]);
  setTeamEstimateError("");
  break;
case 'role_estimate': {
  const data = JSON.parse(event.data);
  const r = data.role || {};
  setEstimatedRoles((prev) => [
    ...prev,
    {
      name: r.name ?? "",
      brief: r.brief ?? "",
      assignedRequirementIds: r.assigned_requirement_ids ?? [],
    },
  ]);
  break;
}
case 'team_estimate_end': {
  const data = JSON.parse(event.data);
  setIsTeamEstimating(false);
  if (data.error) setTeamEstimateError(String(data.error));
  break;
}
```

- [ ] **Step 4: Pass new props to `RequirementsLayout`**

Find the `<RequirementsLayout ... />` JSX block (around line 1441) and append three props:

```tsx
<RequirementsLayout
  // ... existing props unchanged
  estimatedRoles={estimatedRoles}
  isTeamEstimating={isTeamEstimating}
  teamEstimateError={teamEstimateError}
/>
```

- [ ] **Step 5: Rewrite `handleConfirmRequirements` to skip /teamFormTree**

Find `handleConfirmRequirements` (currently navigates to `/teamFormTree`). Replace with:

```typescript
const handleConfirmRequirements = async () => {
  if (!conversationId || !projectId) {
    antMessage.error("conversation 或 project 缺失,无法启动");
    return;
  }
  // launchSequence runs confirmTeam + startExecution, then navigation
  // happens inside the sequence (see useLaunchSequence Phase D).
  await launchSequence.run({
    projectId,
    conversationId,
    requirementText: messages.map((m) => m.content).join("\n"),
    slotCards: [],  // no longer used; kept for shape compat with old hook
  });
};
```

> **Note:** `launchSequence` here refers to a `useLaunchSequence(...)` instance hooked into `HomePage`. If the existing `HomePage` does not yet instantiate `useLaunchSequence`, add it: `const launchSequence = useLaunchSequence({ navigate });`. The detailed shape change of `useLaunchSequence` happens in Task 11 — for now this call site simply assumes the post-Task-11 signature.

- [ ] **Step 6: TypeScript check + smoke build**

```bash
cd /Users/prayer/yiju/frontend/.worktrees/skills-on-demand
npx tsc --noEmit 2>&1 | tail -10
```

Expected: 0 errors after Task 11 / 12 land. If errors complain about `useLaunchSequence` signature mismatch, they will resolve in Task 11.

- [ ] **Step 7: Commit (do not run tests yet — depends on Task 11)**

```bash
cd /Users/prayer/yiju/frontend/.worktrees/skills-on-demand
git add src/pages/HomePage/HomePage.tsx
git commit -m "feat(home): handle team_estimate SSE events + use launch hook

Three new state hooks + case branches for team_estimate_start /
role_estimate / team_estimate_end. handleConfirmRequirements now
calls launchSequence.run instead of navigating to /teamFormTree."
```

---

### Task 11: `useLaunchSequence` — drop `selections`, simplify confirmTeam

**Files:**
- Modify: `frontend/src/hooks/useLaunchSequence.ts`

- [ ] **Step 1: Read current shape**

```bash
sed -n '1,50p' /Users/prayer/yiju/frontend/.worktrees/skills-on-demand/src/hooks/useLaunchSequence.ts
sed -n '120,200p' /Users/prayer/yiju/frontend/.worktrees/skills-on-demand/src/hooks/useLaunchSequence.ts
```

Note where `buildSelections(slotCards)` is called and where `confirmTeam` is invoked.

- [ ] **Step 2: Delete `SlotCardData` import + `buildSelections`**

Remove these lines from the top of the file:

```typescript
import type { SlotCardData } from "@/components/TeamFormTree/types";
```

Find and delete the `buildSelections` helper function (likely near top of the file).

If `slotCards` is in the public hook signature, keep the parameter (typed as `unknown[]`) for backwards compat with `HomePage.tsx`'s `launchSequence.run({...})` call, but ignore it inside.

- [ ] **Step 3: Simplify the `confirmTeam` call (Phase A)**

Around line 150 of `useLaunchSequence.ts`, change:

```typescript
projectApi.confirmTeam(projectId, {
  selections,
  conversation_id: conversationId ?? undefined,
}),
```

to:

```typescript
projectApi.confirmTeam(projectId, {
  conversation_id: conversationId ?? undefined,
}),
```

Also delete the `const selections = buildSelections(slotCards);` line just above.

- [ ] **Step 4: TypeScript check**

```bash
cd /Users/prayer/yiju/frontend/.worktrees/skills-on-demand
npx tsc --noEmit 2>&1 | tail -10
```

Expected: errors might mention `confirmTeam` signature — Task 12 fixes the API layer next, but first run vitest for the hook (if a test exists):

```bash
ls src/hooks/useLaunchSequence.test.ts 2>/dev/null || echo "no test for hook"
```

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/frontend/.worktrees/skills-on-demand
git add src/hooks/useLaunchSequence.ts
git commit -m "refactor(launch): drop selections param + buildSelections helper

confirmTeam now reads Project.team_plan server-side; the client no
longer needs to assemble selections from drag-and-drop slot cards.
SlotCardData import removed."
```

---

### Task 12: `project.ts` — change `confirmTeam` signature + delete `suggestAgents*`

**Files:**
- Modify: `frontend/src/api/project.ts`

- [ ] **Step 1: Read current `confirmTeam` definition**

```bash
grep -n "export async function confirmTeam\|confirmTeam(" /Users/prayer/yiju/frontend/.worktrees/skills-on-demand/src/api/project.ts | head -5
```

Note the current signature.

- [ ] **Step 2: Replace `confirmTeam` with new signature**

Find the `export async function confirmTeam(...)` block and replace with:

```typescript
export async function confirmTeam(
  projectId: number,
  payload: { conversation_id?: string },
): Promise<{ createdAgentIds: number[]; teamMembers: TeamMember[] }> {
  const response = await apiClient.post(
    `/projects/${projectId}/confirm-team/`,
    keysToSnakeCase(payload),
  );
  return keysToCamelCase(response.data);
}
```

- [ ] **Step 3: Delete `suggestAgents`, `suggestAgentsEnhanced`, `suggestAgentsStream`**

```bash
grep -n "export async function suggestAgents\|export function suggestAgents\|export async function suggestAgentsEnhanced\|export function suggestAgentsStream" /Users/prayer/yiju/frontend/.worktrees/skills-on-demand/src/api/project.ts
```

Delete each of the three function blocks identified.

- [ ] **Step 4: Verify no remaining references**

```bash
cd /Users/prayer/yiju/frontend/.worktrees/skills-on-demand
grep -rn "suggestAgents\|suggestAgentsEnhanced\|suggestAgentsStream" src/ --include="*.ts" --include="*.tsx" 2>/dev/null
```

Expected: any remaining references will be deleted in Tasks 13–14. Note them as cleanup targets.

- [ ] **Step 5: TypeScript check + commit**

```bash
cd /Users/prayer/yiju/frontend/.worktrees/skills-on-demand
npx tsc --noEmit 2>&1 | tail -15
```

Expected: errors will exist for `TeamFormTree.tsx` and `StartProjectNot.tsx` references — they are the next two tasks. Other errors must resolve cleanly.

```bash
git add src/api/project.ts
git commit -m "refactor(api): simplify confirmTeam signature, delete suggestAgents*

confirmTeam now takes only conversation_id (server reads team_plan).
suggestAgents / suggestAgentsEnhanced / suggestAgentsStream removed —
the in-stream team_estimator covers that responsibility now."
```

---

### Task 13: Delete `TeamFormTree` directory + route + sidebar nav

> **⚠️ Plan drift recorded after implementation (commit `e3e165b`):**
> - **Scale**: actual deletion was 27 files / -7898 lines (plan estimated 5 files / 2510 lines).
> - **References**: 8 reference sites in production code, not 4. Extra references found by implementer's grep: `pages/HomeV2/modules/tabs/TeamTab.tsx` (dead code wrapping `<TeamFormTree hideBottomToolbar />`, `visibleWhen: () => false`), `pages/MonitoringPage/MonitoringPage.tsx` (`SlotCardData` type import → changed to `unknown[]`), `pages/index.ts` (re-export), `pages/OverviewHistory/OverviewHistory.tsx` (`team_building` phase navigate target).
> - **navigate target choice**: implementer changed `navigate("/teamFormTree", ...)` to `navigate("/?projectId=...", ...)` (NOT `/monitoring` as plan suggested). Reason: when navigating from sidebar / OverviewHistory in `team_building` phase, there is no monitoring data yet — the team-building activity now lives on the requirements page (in-stream team tab), so the home page is the right destination.
> - **TypeScript verification command**: this monorepo uses project references (`tsconfig.json` has `"files": []`), so plain `tsc --noEmit` returns exit 0 even on real errors. **Use `tsc -b --noEmit` (note the `-b`) for actual type-checking.** Plan's Step 6 / Task 14 verification commands need this fix.

**Files:**
- Delete: `frontend/src/components/TeamFormTree/` (entire directory)
- Modify: `frontend/src/components/index.ts`
- Modify: `frontend/src/App.tsx`
- Modify: `frontend/src/components/TwoLevelSidebar/TwoLevelSidebar.tsx`

- [ ] **Step 1: Verify no imports outside the directory**

```bash
cd /Users/prayer/yiju/frontend/.worktrees/skills-on-demand
grep -rn "from \"@/components/TeamFormTree\|from \"./TeamFormTree\|TeamFormTree" src/ --include="*.ts" --include="*.tsx" 2>/dev/null | grep -v "src/components/TeamFormTree/"
```

Expected references that must be cleaned this task: `App.tsx` (route + import), `components/index.ts` (re-export), `TwoLevelSidebar.tsx` (navigate call). Any other reference is an unexpected coupling — investigate before proceeding.

- [ ] **Step 2: Delete the directory**

```bash
cd /Users/prayer/yiju/frontend/.worktrees/skills-on-demand
rm -rf src/components/TeamFormTree
ls src/components/TeamFormTree 2>/dev/null && echo "FAIL" || echo "OK"
```

Expected: `OK`.

- [ ] **Step 3: Remove from `components/index.ts`**

```bash
cd /Users/prayer/yiju/frontend/.worktrees/skills-on-demand
sed -i '' '/export { TeamFormTree }/d' src/components/index.ts
grep -n "TeamFormTree" src/components/index.ts
```

Expected: no matches.

- [ ] **Step 4: Remove from `App.tsx`**

In `frontend/.worktrees/skills-on-demand/src/App.tsx`:
- Delete the `TeamFormTree` from the import list (line ~17)
- Delete the `<Route path="/teamFormTree" element={<TeamFormTree />} />` line (around line 100)
- Delete the `location.pathname === "/teamFormTree" || ...` condition (around line 60) — adapt the surrounding boolean if needed (e.g. `||` chains around it)

Verify:

```bash
cd /Users/prayer/yiju/frontend/.worktrees/skills-on-demand
grep -n "TeamFormTree\|teamFormTree" src/App.tsx
```

Expected: no matches.

- [ ] **Step 5: Update `TwoLevelSidebar.tsx`**

Around line 248 of `frontend/.worktrees/skills-on-demand/src/components/TwoLevelSidebar/TwoLevelSidebar.tsx`, change:

```typescript
navigate("/teamFormTree", {
  // ... state
});
```

to:

```typescript
navigate("/monitoring", {
  // ... state (drop any TeamFormTree-specific state keys)
});
```

> **Caveat:** If the original `state` object contained keys only meaningful to TeamFormTree, drop them. Read lines 240–260 first to be sure.

- [ ] **Step 6: TypeScript check + tests**

```bash
cd /Users/prayer/yiju/frontend/.worktrees/skills-on-demand
npx tsc --noEmit 2>&1 | tail -10
npx vitest run 2>&1 | tail -15
```

Expected: 0 TypeScript errors related to TeamFormTree; all pre-existing tests pass.

- [ ] **Step 7: Commit**

```bash
cd /Users/prayer/yiju/frontend/.worktrees/skills-on-demand
git add -u src/components/index.ts src/App.tsx src/components/TwoLevelSidebar/TwoLevelSidebar.tsx
git add -A src/components/TeamFormTree 2>/dev/null || true
git commit -m "remove(frontend): delete TeamFormTree page + route + sidebar nav

Approximately 2510 lines deleted. The drag-and-drop team page is
replaced by the in-stream team tab on the requirements page; sidebar
nav now goes straight to /monitoring."
```

---

### Task 14: Clean up `StartProjectNot.tsx` `suggestAgentsEnhanced` reference

**Files:**
- Modify: `frontend/src/components/StartProjectNot/StartProjectNot.tsx:94-98`

- [ ] **Step 1: Read the surrounding block**

```bash
sed -n '80,120p' /Users/prayer/yiju/frontend/.worktrees/skills-on-demand/src/components/StartProjectNot/StartProjectNot.tsx
```

Identify the function that calls `projectApi.suggestAgentsEnhanced(...)` and what it does with the response.

- [ ] **Step 2: Delete the call + downstream handler**

Replace the whole function (or just the `try { ... }` block calling `suggestAgentsEnhanced`) with a navigation to `/monitoring` for the project, or — if the button's purpose is to "立即开始 + 自动推荐角色", simply remove the API call and rely on the new in-stream estimator (the navigation should send the user to `/monitoring` and the team is determined server-side).

Concrete edit:

```typescript
// REMOVE:
//   const response = await projectApi.suggestAgentsEnhanced(project.id, {...});
//   ...handle response keys...
// REPLACE WITH:
navigate(`/monitoring?roundId=${project.id}`);
```

> **Caveat:** This component is on a low-traffic "立即开始" card path (memory: not on the main flow). If the response was used to populate a popup or other UI element, that UI element is now also obsolete and should be deleted.

- [ ] **Step 3: TypeScript check + final search sweep**

```bash
cd /Users/prayer/yiju/frontend/.worktrees/skills-on-demand
npx tsc --noEmit 2>&1 | tail -10
grep -rn "suggestAgents\|suggestAgentsEnhanced\|suggestAgentsStream\|TeamFormTree\|teamFormTree" src/ --include="*.ts" --include="*.tsx" 2>/dev/null
```

Expected: 0 TypeScript errors; 0 grep matches.

- [ ] **Step 4: Run all frontend tests**

```bash
cd /Users/prayer/yiju/frontend/.worktrees/skills-on-demand
npx vitest run 2>&1 | tail -15
```

Expected: all pre-existing tests pass; new `RequirementsLayout.test.tsx` 5 tests pass.

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/frontend/.worktrees/skills-on-demand
git add src/components/StartProjectNot/StartProjectNot.tsx
git commit -m "remove(start): drop suggestAgentsEnhanced call

The 立即开始 card now navigates straight to /monitoring; the team is
populated by the in-stream estimator triggered when the user types
their first message."
```

---

## Verification & Deployment

These steps are operational, not implementation. Run them in order after Task 14 completes.

### V1: Backend full test sweep

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/ --ignore=tests/stress 2>&1 | tail -20
```

Expected: pass rate is at least the same as the pre-branch baseline. New tests added (`team_estimator_test.py`, `confirm_team_test.py`) all pass.

### V2: Frontend full test sweep + production build

```bash
cd /Users/prayer/yiju/frontend/.worktrees/skills-on-demand
npx tsc --noEmit 2>&1 | tail -10
npx vitest run 2>&1 | tail -15
npm run build 2>&1 | tail -15
```

Expected: 0 TS errors, vitest 100% pass, vite build succeeds.

### V3: Backend staging deploy

```bash
cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
STAGING_IP=<REDACTED_SERVER_IP> bash scripts/staging-services.sh deploy
```

Watch the script output until it reports `services restarted successfully`. If anything fails, fix it before proceeding.

### V4: Frontend staging deploy

```bash
cd /Users/prayer/yiju/frontend/.worktrees/skills-on-demand
git push origin skills-on-demand
gh workflow run deploy-aliyun-oss.yaml --ref skills-on-demand -f environment=test
gh run watch
```

Wait for the workflow to finish successfully. Verify `bittest.yisuitec.com` serves the new build by checking the page-source bundle hash matches the newest dist.

### V5: e2e simple-code on bittest

Use the project's `test-e2e` skill against the staging endpoint. The skill defaults to `bit.yisuitec.com`; for staging override the SMS injection to use the staging Redis (same Aliyun host but different DB index — confirm with the staging operator if unsure) and have the Playwright runner navigate to `bittest.yisuitec.com` instead of `bit.yisuitec.com`.

Expected: simple-code scenario produces a delivery; check that the requirement-confirmation page now shows three tabs and that clicking 需求确认 transitions straight to /monitoring.

### V6: e2e medium-code on bittest

Same as V5 with scenario `medium-code`. Expected: passes the same delivery-stage gate.

### V7: User manual verification on bittest

User opens `bittest.yisuitec.com`, types a real requirement, and verifies:
1. Three tabs appear in order: 明确提及 / 猜您想要 / 团队
2. The 团队 tab fills with role cards as the SSE events arrive
3. Each role card shows name + brief + the requirements it owns
4. Clicking 需求确认 goes straight to /monitoring (no /teamFormTree flash)
5. Project.team_plan in the staging DB reflects the new schema (3 fields per role, no `library_agent` / `score` keys)

Halt and ask the user before proceeding if any of the above fails.

### STOP — V8/V9/V10 are deferred (no prod operations in this iteration)

> **CRITICAL — implementer agents must not execute V8/V9/V10.**
>
> User instruction (2026-05-10): *"现在只合 staging,不操作任何 prod"*.
>
> After V7 succeeds, the implementation is **done** for this iteration. Report success and **stop**. Do **not**:
> - merge `skills-on-demand` into `aliyun` (backend or frontend)
> - push to `origin/aliyun`
> - `ssh aliyun-hivecore` to pull/restart prod services
> - run `gh workflow run ... -f environment=prod`
> - run any command targeting `bit.yisuitec.com` / `mainapi.yisuitec.com`
> - delete the `skills-on-demand` branch or the worktrees
>
> The user will run V8 / V9 / V10 manually when they decide to promote. Until then the changes live only on `skills-on-demand` branch + staging environments (`bittest.yisuitec.com` / `testapi.yisuitec.com`).

### V8 (DEFERRED — DO NOT RUN): Promote to prod

> **Status:** Deferred until user explicitly approves. Subagent-driven implementer must skip this section entirely.

The original procedure is preserved below for the future user-triggered promotion only:

<details>
<summary>Reference only — do not execute</summary>

**Backend:**

```bash
cd /Users/prayer/yiju/backend
git fetch origin
git checkout aliyun
git merge --no-ff skills-on-demand
git push origin aliyun
ssh aliyun-hivecore "cd /opt/hivecore-backend && git pull origin aliyun && \
  sudo systemctl restart hivecore-backend hivecore-celery hivecore-celery-chat"
```

**Frontend:**

```bash
cd /Users/prayer/yiju/frontend
git fetch origin
git checkout aliyun
git merge --no-ff skills-on-demand
git push origin aliyun
gh workflow run deploy-aliyun-oss.yaml --ref aliyun -f environment=prod
gh run watch
```

</details>

### V9 (DEFERRED — DO NOT RUN): Prod smoke

> **Status:** Deferred. Will follow V8 only when user approves.

Reference: open `bit.yisuitec.com`, run `test-e2e` simple-code scenario, confirm the flow works in production. On regression: `git revert` on `aliyun` and redeploy.

### V10 (DEFERRED — DO NOT RUN): Cleanup the worktree branch

> **Status:** Deferred. Branch + worktrees stay alive throughout P-A/B/C/D as well; cleanup only after every slice in the skills-on-demand series is in prod.

Reference:

```bash
cd /Users/prayer/yiju/backend
git worktree remove .worktrees/skills-on-demand
git branch -d skills-on-demand   # only if all P-A/B/C/D are also done
cd /Users/prayer/yiju/frontend
git worktree remove .worktrees/skills-on-demand
git branch -d skills-on-demand
```

> **Note:** The `skills-on-demand` branch is the long-lived parent for P-A through P-E. P-E is just the first commit set on it. Do NOT delete the branch until P-A/B/C/D are also merged.

---

## Self-Review

**1. Spec coverage** (each spec section ↔ task):

| Spec section | Implementing task |
|---|---|
| 6.1 `team_estimator.py` | Task 1 |
| 6.2 chat_stream_task wiring | Task 2 |
| 6.3 confirm_team rewrite | Task 3 |
| 6.4 backend deletion list (suggest_agents_stream + URL + view) | Tasks 5–7 |
| 6.5 DB metadata change | Task 4 |
| 7.1 RequirementsLayout tab + role cards | Tasks 8–9 |
| 7.2 HomePage SSE handlers | Task 10 |
| 7.3 useLaunchSequence simplification | Task 11 |
| 7.4 project.ts API surface change | Task 12 |
| 7.5 frontend deletion list (TeamFormTree + suggestAgents APIs + StartProjectNot) | Tasks 13–14 |
| 8 SSE event contract | Task 2 (server) + Task 10 (client) |
| 9 Environment matrix + staging gate | V1–V7 (V8/V9/V10 deferred per user instruction) |
| 10 Edge cases | Task 1 (estimator failure) + Task 3 (fallback role) + V7 (manual verify schema) |

No gaps.

**2. Placeholder scan**: All steps ship with literal code blocks or literal commands. The only `<PASTE EXACT FUNCTION>` placeholder in Task 5 is unavoidable (the engineer must read the source file and copy verbatim) — the surrounding step explains exactly what to copy.

**3. Type consistency**:
- Backend: `estimate_team(requirements: list[dict]) -> dict[str, Any]` with `{"roles": [...], "error": str}` — used identically in Tasks 1, 2, and 3.
- Frontend: `EstimatedRole = { name; brief; assignedRequirementIds }` defined in Task 8, consumed in Tasks 9, 10. SSE event names `team_estimate_start` / `role_estimate` / `team_estimate_end` match between Task 2 (publisher) and Task 10 (consumer).
- `Project.team_plan` schema: `[{name, brief, assigned_requirement_ids}]` in 6.5, Task 2 persist, Task 3 read, Task 4 metadata — consistent.

---

## Execution Handoff

Plan complete and saved to `docs/superpowers/plans/2026-05-10-team-estimate-tab.md`. Two execution options:

**1. Subagent-Driven (recommended)** — I dispatch a fresh subagent per task, two-stage review (spec then quality) between tasks, fast iteration.

**2. Inline Execution** — Execute tasks in this session using `executing-plans`, batch execution with checkpoints for review.

Which approach?
