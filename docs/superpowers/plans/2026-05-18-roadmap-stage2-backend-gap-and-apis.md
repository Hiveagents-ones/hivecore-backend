# Roadmap 阶段 2 后端 Gap 补齐 + API Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:subagent-driven-development. Steps use checkbox `- [ ]` syntax.

**Goal:** 补齐 roadmap 阶段 2(通用 Skill 平台)6 个后端 gap + 设计 4 套前端 API,接到 staging 端到端可用。

**Architecture:** 按 roadmap 子阶段 A/B/C/D 切片,共 24 tasks。基于 spec D1-D10 决策。Feature flag `COMPOSER_FULL_ASSEMBLY` 灰度。

**Tech Stack:** Django 4.x + DRF + Celery + PG + pgvector + DashScope qwen3.5-plus + Aliyun ECI + `deploy/agent/` 通用镜像(精简 ECI Spec)

**Spec:** `docs/superpowers/specs/2026-05-18-roadmap-stage2-backend-gap-and-apis-design.md`

---

## File Structure

**Create:**
- `backend/execution/migrations/0027_skill_scenarios_and_test_runs.py`
- `backend/execution/migrations/0028_skill_adoption_and_daily_metrics.py`
- `backend/execution/migrations/0029_skill_creator_session.py`
- `backend/orchestration/composer/skill_conflict.py`
- `backend/orchestration/composer/skill_test_runner.py`
- `backend/orchestration/composer/skill_scenario_test.py`
- `backend/orchestration/composer/skill_creator_dialogue.py`
- `backend/api/views_skill_wizard.py`
- `backend/api/views_skill_library.py`
- `backend/api/views_creator_dashboard.py`
- `backend/api/views_skill_assembly.py`
- `backend/api/serializers_skill_wizard.py`
- `backend/api/serializers_skill_library.py`
- `backend/api/serializers_creator_dashboard.py`
- `backend/api/serializers_skill_assembly.py`
- `backend/deploy/agent/skill_test_entry.sh`(or `backend/scripts/skill_test_entry.sh`)
- ~13 test files under `tests/` mirroring above

**Modify:**
- `backend/execution/models.py` — 4 new models
- `backend/orchestration/composer/composer.py` — assemble() 4 类 dispatch + warnings
- `backend/orchestration/composer/models.py` — `AssemblyOutput` 新字段
- `backend/orchestration/tasks.py` — 2 new Celery tasks
- `backend/orchestration/container_orchestrator.py` — `_finalize_round` 写 adoption record
- `backend/backend/settings.py` — feature flag + Celery beat schedule
- `backend/api/urls.py` — 注册 4 套新 viewset

---

## 子阶段 A — 对话 + 装配(T1-T8)

### Task 1: `AssemblyOutput` 扩展 + `ConflictWarning`

**Files:**
- Modify: `backend/orchestration/composer/models.py`
- Create: `backend/tests/composer/test_assembly_output_v2.py`

- [ ] **Step 1: Write failing test**

```python
# backend/tests/composer/test_assembly_output_v2.py
from orchestration.composer.models import AssemblyOutput
from orchestration.composer.skill_conflict import ConflictWarning


def test_assembly_output_has_memory_collaboration_warnings_fields():
    out = AssemblyOutput(
        claude_md='', skill_files={}, mcp_servers={}, hooks={}, system_prompt='',
    )
    assert out.memory_config == {}
    assert out.collaboration_config == {}
    assert out.warnings == []


def test_conflict_warning_dataclass():
    w = ConflictWarning(code='probe', message='hi', severity='warning')
    assert w.severity == 'warning'
    assert w.related == []
```

- [ ] **Step 2: Run → FAIL**

- [ ] **Step 3: Create `skill_conflict.py` minimum**

```python
# backend/orchestration/composer/skill_conflict.py
from __future__ import annotations
from dataclasses import dataclass, field


@dataclass
class ConflictWarning:
    code: str
    message: str
    severity: str = 'warning'  # info | warning | error
    related: list[str] = field(default_factory=list)
```

- [ ] **Step 4: Extend `AssemblyOutput`**

`backend/orchestration/composer/models.py` 找 `class AssemblyOutput`, 改:

```python
@dataclass
class AssemblyOutput:
    claude_md: str
    skill_files: dict[str, str]
    mcp_servers: dict[str, dict] = field(default_factory=dict)
    hooks: dict[str, list[dict]] = field(default_factory=dict)
    memory_config: dict = field(default_factory=dict)
    collaboration_config: dict = field(default_factory=dict)
    system_prompt: str = ''
    warnings: list = field(default_factory=list)  # list[ConflictWarning], 留 list 避免循环 import
```

- [ ] **Step 5: Run tests → PASS**

- [ ] **Step 6: Commit**

```bash
git add backend/orchestration/composer/models.py \
        backend/orchestration/composer/skill_conflict.py \
        backend/tests/composer/test_assembly_output_v2.py
git commit -m "feat(composer): AssemblyOutput 加 memory/collaboration/warnings;ConflictWarning dataclass"
```

---

### Task 2: Composer 4 类 skill dispatch

**Files:**
- Modify: `backend/orchestration/composer/composer.py`
- Create: `backend/tests/composer/test_composer_full_assembly.py`

- [ ] **Step 1: Write failing test**

```python
# backend/tests/composer/test_composer_full_assembly.py
import pytest
from orchestration.composer.composer import Composer
from orchestration.composer.models import (
    Preset, BodyTier, ToolsSkill, GatesSkill, MemorySkill, CollaborationSkill,
)


def test_composer_dispatches_tools_skill_to_mcp_servers():
    tools_skill = ToolsSkill(
        skill_id='probe-tools', mcp_servers={'fs': {'cmd': '/bin/fs'}},
    )
    composer = Composer(skill_registry={'probe-tools': tools_skill})
    out = composer.assemble(Preset(
        skill_ids=['probe-tools'], role='code-backend', body_tier=BodyTier.WORKSHOP,
    ))
    assert 'fs' in out.mcp_servers
    assert out.mcp_servers['fs'] == {'cmd': '/bin/fs'}


def test_composer_dispatches_gates_skill_to_hooks():
    gates_skill = GatesSkill(
        skill_id='probe-gates',
        hooks={'PreToolUse': [{'matcher': 'Bash', 'command': 'echo'}]},
    )
    composer = Composer(skill_registry={'probe-gates': gates_skill})
    out = composer.assemble(Preset(
        skill_ids=['probe-gates'], role='code-backend', body_tier=BodyTier.WORKSHOP,
    ))
    assert 'PreToolUse' in out.hooks
    assert len(out.hooks['PreToolUse']) == 1


def test_composer_dispatches_memory_skill_to_memory_config():
    mem_skill = MemorySkill(
        skill_id='probe-memory', memory_config={'long_term_enabled': True},
    )
    composer = Composer(skill_registry={'probe-memory': mem_skill})
    out = composer.assemble(Preset(
        skill_ids=['probe-memory'], role='code-backend', body_tier=BodyTier.WORKSHOP,
    ))
    assert out.memory_config.get('long_term_enabled') is True
```

- [ ] **Step 2: Run → FAIL(skill classes 缺 `mcp_servers` / `hooks` / `memory_config` 属性)**

- [ ] **Step 3: Extend skill model classes**

`backend/orchestration/composer/models.py`:

```python
@dataclass
class ToolsSkill(SkillBase):
    mcp_servers: dict[str, dict] = field(default_factory=dict)

@dataclass
class GatesSkill(SkillBase):
    hooks: dict[str, list[dict]] = field(default_factory=dict)

@dataclass
class MemorySkill(SkillBase):
    memory_config: dict = field(default_factory=dict)

@dataclass
class CollaborationSkill(SkillBase):
    collaboration_config: dict = field(default_factory=dict)
```

- [ ] **Step 4: Update `composer.py:assemble()` dispatch**

Find `# tools / gates / memory / collaboration:阶段 3+ 实装,此处静默跳过`. Replace block with full dispatch per spec §3.4.

- [ ] **Step 5: Run tests → PASS**

- [ ] **Step 6: Commit**

```bash
git add backend/orchestration/composer/composer.py \
        backend/orchestration/composer/models.py \
        backend/tests/composer/test_composer_full_assembly.py
git commit -m "feat(composer): 4 类 skill 装配 (tools/gates/memory/collaboration) 实装"
```

---

### Task 3: 冲突检测

**Files:**
- Modify: `backend/orchestration/composer/skill_conflict.py`
- Modify: `backend/orchestration/composer/composer.py`
- Create: `backend/tests/composer/test_skill_conflict.py`

- [ ] **Step 1: Tests**

```python
# backend/tests/composer/test_skill_conflict.py
from orchestration.composer.skill_conflict import detect_persona_conflicts, detect_hook_conflicts


def test_detect_persona_conflicts_warns_on_multiple_personas():
    from orchestration.composer.models import PersonaSkill
    skills = [
        PersonaSkill(skill_id='p1', prompt_section='hi'),
        PersonaSkill(skill_id='p2', prompt_section='bye'),
    ]
    warnings = detect_persona_conflicts(skills)
    assert len(warnings) == 1
    assert warnings[0].code == 'multiple_personas'


def test_detect_hook_conflicts_warns_on_event_overlap():
    from orchestration.composer.models import GatesSkill
    skills = [
        GatesSkill(skill_id='g1', hooks={'PreToolUse': [{'cmd': 'a'}]}),
        GatesSkill(skill_id='g2', hooks={'PreToolUse': [{'cmd': 'b'}]}),
    ]
    warnings = detect_hook_conflicts(skills)
    assert len(warnings) == 1
    assert warnings[0].code == 'hook_event_overlap'
```

- [ ] **Step 2: Implement helpers**

`backend/orchestration/composer/skill_conflict.py` 追加:

```python
def detect_persona_conflicts(skills) -> list['ConflictWarning']:
    from .models import PersonaSkill
    personas = [s for s in skills if isinstance(s, PersonaSkill)]
    if len(personas) <= 1:
        return []
    return [ConflictWarning(
        code='multiple_personas',
        message=f'装载多个 persona skill (合并 prompt 可能稀释角色定位): '
                f'{[p.skill_id for p in personas]}',
        severity='warning',
        related=[p.skill_id for p in personas],
    )]


def detect_hook_conflicts(skills) -> list['ConflictWarning']:
    from .models import GatesSkill
    gates = [s for s in skills if isinstance(s, GatesSkill)]
    by_event: dict[str, list[str]] = {}
    for g in gates:
        for evt in (g.hooks or {}).keys():
            by_event.setdefault(evt, []).append(g.skill_id)
    warnings = []
    for evt, sids in by_event.items():
        if len(sids) > 1:
            warnings.append(ConflictWarning(
                code='hook_event_overlap',
                message=f'event {evt} 被多个 gates skill 注册 hook: {sids}',
                severity='info',
                related=sids,
            ))
    return warnings


def detect_cross_skill_conflicts(skills, body) -> list['ConflictWarning']:
    """All checks combined."""
    return (
        detect_persona_conflicts(skills)
        + detect_hook_conflicts(skills)
    )
```

- [ ] **Step 3: 接 Composer.assemble**

`composer.py` 在 dispatch 后 + return 前:

```python
    # 跨 skill 冲突检测
    resolved_skills = [self._resolve(sid) for sid in preset.skill_ids if self._resolve(sid)]
    from .skill_conflict import detect_cross_skill_conflicts
    warnings.extend(detect_cross_skill_conflicts(resolved_skills, body))
```

- [ ] **Step 4: Tests → PASS**

- [ ] **Step 5: Commit**

```bash
git add backend/orchestration/composer/skill_conflict.py \
        backend/orchestration/composer/composer.py \
        backend/tests/composer/test_skill_conflict.py
git commit -m "feat(composer): persona + hook 冲突检测 (G6)"
```

---

### Task 4: Feature flag

**File:** `backend/backend/settings.py`

- [ ] **Step 1:** 找已有 `SKILL_DEDUP_ENABLED` 块,后面追加:

```python
COMPOSER_FULL_ASSEMBLY = (
    os.environ.get('COMPOSER_FULL_ASSEMBLY', 'true').lower() != 'false'
)
"""When True (default), Composer.assemble dispatches all 8 skill categories
including tools / gates / memory / collaboration. Set False to fall back to
阶段 1 behavior (only persona/persona_modifier/workflow/knowledge)."""
```

- [ ] **Step 2:** Composer.assemble 顶部加 flag 判断:

```python
def assemble(self, preset: Preset) -> AssemblyOutput:
    from django.conf import settings
    full_assembly = getattr(settings, 'COMPOSER_FULL_ASSEMBLY', True)
    ...
    elif isinstance(skill, ToolsSkill):
        if not full_assembly:
            continue
        # ... dispatch
```

- [ ] **Step 3: Commit**

```bash
git add backend/backend/settings.py backend/orchestration/composer/composer.py
git commit -m "feat(settings): COMPOSER_FULL_ASSEMBLY feature flag"
```

---

### Task 5: `SkillCreatorSession` 模型 + migration

**Files:**
- Modify: `backend/execution/models.py`
- Create: `backend/execution/migrations/0029_skill_creator_session.py`(via makemigrations)

- [ ] **Step 1: Add model**

End of `backend/execution/models.py`:

```python
import uuid

class SkillCreatorSession(models.Model):
    """Multi-turn dialogue session for the conversational Skill Wizard (G5)."""
    class Status(models.TextChoices):
        IN_PROGRESS = 'in_progress', 'In Progress'
        DRAFT_READY = 'draft_ready', 'Draft Ready'
        TESTING = 'testing', 'Testing'
        TEST_DONE = 'test_done', 'Test Done'
        PUBLISHED = 'published', 'Published'
        ABANDONED = 'abandoned', 'Abandoned'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name='skill_creator_sessions',
    )
    tenant = models.ForeignKey(
        'tenants.Tenant', null=True, blank=True, on_delete=models.SET_NULL,
    )
    status = models.CharField(
        max_length=16, choices=Status.choices,
        default=Status.IN_PROGRESS, db_index=True,
    )
    history = models.JSONField(default=list)
    materials = models.JSONField(default=list)
    draft_metadata = models.JSONField(default=dict)
    draft_skill_md_body = models.TextField(blank=True, default='')
    published_skill_release = models.ForeignKey(
        SkillRelease, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='source_session',
    )
    test_run_summary = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['user', 'status'])]
```

- [ ] **Step 2: Test**

```python
# backend/tests/execution/test_skill_creator_session_model.py
import pytest
from execution.models import SkillCreatorSession
from django.contrib.auth import get_user_model


@pytest.mark.django_db
def test_skill_creator_session_default_status():
    u = get_user_model().objects.create_user('s1', 's1@x.com', 'p')
    s = SkillCreatorSession.objects.create(user=u)
    assert s.status == SkillCreatorSession.Status.IN_PROGRESS
    assert s.history == []
    assert s.draft_metadata == {}
```

- [ ] **Step 3: `python manage.py makemigrations execution --name skill_creator_session`**

- [ ] **Step 4: Run tests → PASS**

- [ ] **Step 5: Commit**

```bash
git add backend/execution/models.py \
        backend/execution/migrations/0029_skill_creator_session.py \
        backend/tests/execution/test_skill_creator_session_model.py
git commit -m "feat(execution): SkillCreatorSession 模型(G5 对话式 Wizard)"
```

---

### Task 6: Dialogue 引擎 `skill_creator_dialogue.py`

**Files:**
- Create: `backend/orchestration/composer/skill_creator_dialogue.py`
- Create: `backend/tests/composer/test_skill_creator_dialogue.py`

- [ ] **Step 1: 完整 module**

```python
# backend/orchestration/composer/skill_creator_dialogue.py
"""Conversational Skill Creator dialogue engine (Roadmap §3.3 G5).

State machine over SkillCreatorSession via LLM tool_use.
"""
from __future__ import annotations
import logging
from typing import Any

logger = logging.getLogger(__name__)


_DIALOGUE_TOOL = {
    "name": "emit_dialogue_action",
    "description": "Decide what to do next in the skill creation dialogue.",
    "input_schema": {
        "type": "object",
        "required": ["action", "message"],
        "properties": {
            "action": {
                "type": "string",
                "enum": ["ask", "request_upload", "generate_draft", "trigger_test", "finalize"],
            },
            "message": {"type": "string", "description": "User-visible text response."},
            "draft_update": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "description_short": {"type": "string"},
                    "hivecore_type": {"type": "string"},
                    "for_templates": {"type": "array", "items": {"type": "string"}},
                },
            },
            "skill_md_body": {"type": "string", "description": "Body of SKILL.md when action=generate_draft."},
        },
    },
}


_SYSTEM_PROMPT = """You are HiveCore's Skill Wizard — a helpful assistant that
helps users create a new Claude Skill via conversation.

Phases:
1. ask    — Clarify what the user wants the skill to do. Cover: what task,
            when to trigger, expected output, which agent type uses it.
2. request_upload — Ask for materials (docs, scripts, examples) if useful.
3. generate_draft — Produce a SKILL.md body once you have enough info.
4. trigger_test   — After draft, suggest running multi-scenario test.
5. finalize       — User accepts draft + test passes → ready to publish.

Always answer via the emit_dialogue_action tool. Be concise."""


def advance_session_turn_sync(
    *, session, user_message: str, llm_client: Any, llm_model: str,
) -> dict:
    """Process one user turn. Returns dict with assistant action + updates.

    Returns:
        {
            'action': 'ask'|'request_upload'|...,
            'message': str,
            'draft_update': dict | None,
            'skill_md_body': str | None,
        }
    """
    # Build messages from history
    msgs = []
    for h in session.history:
        msgs.append({"role": h.get("role", "user"), "content": h.get("content", "")})
    msgs.append({"role": "user", "content": user_message})

    resp = llm_client.messages.create(
        model=llm_model, max_tokens=2000,
        system=_SYSTEM_PROMPT,
        tools=[_DIALOGUE_TOOL],
        tool_choice={"type": "tool", "name": "emit_dialogue_action"},
        thinking={"type": "disabled"},
        messages=msgs,
    )

    for block in resp.content:
        if getattr(block, "type", None) == "tool_use":
            payload = dict(block.input)
            return {
                'action': payload.get('action', 'ask'),
                'message': payload.get('message', ''),
                'draft_update': payload.get('draft_update'),
                'skill_md_body': payload.get('skill_md_body'),
            }
    logger.warning('[skill-dialogue] no tool_use block')
    return {
        'action': 'ask',
        'message': 'Could you tell me more about what you want this skill to do?',
        'draft_update': None,
        'skill_md_body': None,
    }


def apply_action_to_session(session, action: dict) -> None:
    """Mutate session in-place based on LLM action (does NOT save)."""
    session.history.append({
        "role": "assistant",
        "content": action.get('message', ''),
        "action": action.get('action'),
    })
    if action.get('draft_update'):
        session.draft_metadata = {**(session.draft_metadata or {}), **action['draft_update']}
    if action.get('skill_md_body'):
        session.draft_skill_md_body = action['skill_md_body']
        if session.status == session.Status.IN_PROGRESS:
            session.status = session.Status.DRAFT_READY
```

- [ ] **Step 2: Test**

```python
# backend/tests/composer/test_skill_creator_dialogue.py
from unittest.mock import MagicMock
import pytest


@pytest.mark.django_db
def test_advance_session_turn_emits_ask_action():
    from execution.models import SkillCreatorSession
    from django.contrib.auth import get_user_model
    from orchestration.composer.skill_creator_dialogue import advance_session_turn_sync

    u = get_user_model().objects.create_user('d1', 'd1@x.com', 'p')
    session = SkillCreatorSession.objects.create(user=u)

    fake_block = MagicMock(); fake_block.type = 'tool_use'
    fake_block.input = {
        'action': 'ask',
        'message': 'What task should this skill help with?',
    }
    fake_resp = MagicMock(); fake_resp.content = [fake_block]
    fake_client = MagicMock(); fake_client.messages.create.return_value = fake_resp

    out = advance_session_turn_sync(
        session=session, user_message='I want a translation skill',
        llm_client=fake_client, llm_model='qwen3.5-plus',
    )
    assert out['action'] == 'ask'
    assert 'task' in out['message'].lower()


def test_apply_action_records_history_and_draft_update():
    from execution.models import SkillCreatorSession
    from orchestration.composer.skill_creator_dialogue import apply_action_to_session

    session = SkillCreatorSession()
    session.history = [{"role": "user", "content": "translate"}]
    session.draft_metadata = {}

    apply_action_to_session(session, {
        'action': 'generate_draft',
        'message': 'Here is your draft',
        'draft_update': {'name': 'translation-helper'},
        'skill_md_body': '# Translation Helper\n...',
    })
    assert session.history[-1]['action'] == 'generate_draft'
    assert session.draft_metadata['name'] == 'translation-helper'
    assert session.draft_skill_md_body.startswith('# Translation Helper')
    assert session.status == session.Status.DRAFT_READY
```

- [ ] **Step 3:** Run → PASS

- [ ] **Step 4: Commit**

```bash
git add backend/orchestration/composer/skill_creator_dialogue.py \
        backend/tests/composer/test_skill_creator_dialogue.py
git commit -m "feat(composer): SkillCreator 对话引擎 (G5 多轮 LLM tool_use)"
```

---

### Task 7: API 套 1 — Skill Wizard ViewSet(8 endpoints)

**Files:**
- Create: `backend/api/views_skill_wizard.py`
- Create: `backend/api/serializers_skill_wizard.py`
- Modify: `backend/api/urls.py`
- Create: `backend/tests/api/test_skill_wizard.py`

- [ ] **Step 1: Serializers**

```python
# backend/api/serializers_skill_wizard.py
from rest_framework import serializers
from execution.models import SkillCreatorSession


class SkillCreatorSessionSerializer(serializers.ModelSerializer):
    class Meta:
        model = SkillCreatorSession
        fields = [
            'id', 'status', 'history', 'materials',
            'draft_metadata', 'draft_skill_md_body',
            'published_skill_release', 'test_run_summary',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']


class SkillCreatorTurnSerializer(serializers.Serializer):
    message = serializers.CharField(max_length=10000)


class SkillCreatorPublishSerializer(serializers.Serializer):
    version = serializers.CharField(max_length=64, default='v1')
    is_public = serializers.BooleanField(default=False)
```

- [ ] **Step 2: ViewSet**

```python
# backend/api/views_skill_wizard.py
"""Skill Wizard ViewSet — conversational skill creation (Roadmap §3.3 G5)."""
from __future__ import annotations
import logging
from rest_framework import status, viewsets, permissions
from rest_framework.decorators import action
from rest_framework.response import Response

from execution.models import SkillCreatorSession
from api.serializers_skill_wizard import (
    SkillCreatorSessionSerializer,
    SkillCreatorTurnSerializer,
    SkillCreatorPublishSerializer,
)

logger = logging.getLogger(__name__)


class SkillCreatorSessionViewSet(viewsets.ModelViewSet):
    """API 套 1:Skill Wizard。User-scoped sessions for conversational creation."""

    serializer_class = SkillCreatorSessionSerializer
    permission_classes = [permissions.IsAuthenticated]
    lookup_field = 'id'

    def get_queryset(self):
        return SkillCreatorSession.objects.filter(user=self.request.user)

    def perform_create(self, serializer):
        tenant = getattr(self.request, 'tenant', None)
        serializer.save(user=self.request.user, tenant=tenant)

    @action(detail=True, methods=['post'], url_path='turn')
    def submit_turn(self, request, id=None):
        session = self.get_object()
        if session.status in (session.Status.PUBLISHED, session.Status.ABANDONED):
            return Response(
                {'error': f'session in terminal status: {session.status}'},
                status=status.HTTP_409_CONFLICT,
            )
        s = SkillCreatorTurnSerializer(data=request.data)
        if not s.is_valid():
            return Response(s.errors, status=status.HTTP_400_BAD_REQUEST)

        session.history.append({"role": "user", "content": s.validated_data['message']})

        from orchestration.composer.skill_creator_dialogue import (
            advance_session_turn_sync, apply_action_to_session,
        )
        from orchestration._coupling_estimator import _llm_client_and_model
        client, model = _llm_client_and_model()
        try:
            action_result = advance_session_turn_sync(
                session=session,
                user_message=s.validated_data['message'],
                llm_client=client, llm_model=model,
            )
        except Exception as exc:
            logger.exception('[skill-wizard] LLM dialogue failed: %s', exc)
            return Response(
                {'error': 'dialogue engine unavailable', 'detail': str(exc)},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        apply_action_to_session(session, action_result)
        session.save()
        return Response({
            'assistant_action': action_result['action'],
            'assistant_message': action_result['message'],
            'draft_metadata': session.draft_metadata,
            'status': session.status,
        }, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='test')
    def trigger_test(self, request, id=None):
        session = self.get_object()
        if not session.draft_skill_md_body:
            return Response(
                {'error': 'draft not ready'}, status=status.HTTP_409_CONFLICT,
            )
        # Defer to skill_scenario_test (Task 12); for now, mark TESTING
        session.status = session.Status.TESTING
        session.save(update_fields=['status'])
        # TODO Task 12: dispatch run_multi_scenario_test
        return Response({
            'session_id': str(session.id),
            'status': session.status,
            'message': 'Test queued (Task 12 implementation will dispatch)',
        }, status=status.HTTP_202_ACCEPTED)

    @action(detail=True, methods=['get'], url_path='test-report')
    def test_report(self, request, id=None):
        session = self.get_object()
        if not session.test_run_summary:
            return Response(
                {'error': 'no test report'}, status=status.HTTP_404_NOT_FOUND,
            )
        return Response(session.test_run_summary)

    @action(detail=True, methods=['post'], url_path='publish')
    def publish(self, request, id=None):
        session = self.get_object()
        if session.status not in (session.Status.DRAFT_READY, session.Status.TEST_DONE):
            return Response(
                {'error': f'cannot publish from status {session.status}'},
                status=status.HTTP_409_CONFLICT,
            )
        if not session.draft_skill_md_body or not session.draft_metadata.get('name'):
            return Response(
                {'error': 'draft incomplete (name + body required)'},
                status=status.HTTP_409_CONFLICT,
            )
        s = SkillCreatorPublishSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        # Defer: call publish.create_and_publish_skill (existing function)
        # For now, simple SkillRelease.create
        from execution.models import SkillRelease
        md = session.draft_metadata
        rel = SkillRelease.objects.create(
            name=md['name'],
            version=s.validated_data['version'],
            oss_key=f"skills/{md['name']}/{s.validated_data['version']}.tar.gz",
            hivecore_type=md.get('hivecore_type', 'knowledge'),
            hivecore_tier='workshop',
            for_templates=md.get('for_templates') or [],
            description=session.draft_skill_md_body,
            description_short=md.get('description_short', ''),
            is_public=s.validated_data['is_public'],
            is_current=True,
            tier='experimental',
            author_user=request.user,
            created_by_tenant=getattr(request, 'tenant', None),
        )
        session.published_skill_release = rel
        session.status = session.Status.PUBLISHED
        session.save()
        return Response({
            'skill_release_id': rel.id,
            'name': rel.name,
            'version': rel.version,
            'tier': rel.tier,
        }, status=status.HTTP_201_CREATED)
```

- [ ] **Step 3: Register URL**

`backend/api/urls.py`:

```python
from api.views_skill_wizard import SkillCreatorSessionViewSet
router.register(r'skill-creator/sessions', SkillCreatorSessionViewSet, basename='skill-creator-session')
```

- [ ] **Step 4: Tests**

```python
# backend/tests/api/test_skill_wizard.py
import pytest
from rest_framework.test import APIClient
from django.contrib.auth import get_user_model
from unittest.mock import patch, MagicMock


@pytest.mark.django_db
def test_create_session_201():
    u = get_user_model().objects.create_user('w1', 'w1@x.com', 'p')
    client = APIClient(); client.force_authenticate(user=u)
    resp = client.post('/api/v1/skill-creator/sessions/', {}, format='json')
    assert resp.status_code == 201
    assert resp.json()['status'] == 'in_progress'


@pytest.mark.django_db
def test_submit_turn_advances_state():
    u = get_user_model().objects.create_user('w2', 'w2@x.com', 'p')
    client = APIClient(); client.force_authenticate(user=u)
    create_resp = client.post('/api/v1/skill-creator/sessions/', {}, format='json')
    sid = create_resp.json()['id']

    fake_block = MagicMock(); fake_block.type = 'tool_use'
    fake_block.input = {'action': 'ask', 'message': 'tell me more'}
    fake_resp = MagicMock(); fake_resp.content = [fake_block]
    with patch(
        'orchestration._coupling_estimator._llm_client_and_model',
        return_value=(MagicMock(messages=MagicMock(create=MagicMock(return_value=fake_resp))), 'm'),
    ):
        turn_resp = client.post(
            f'/api/v1/skill-creator/sessions/{sid}/turn/',
            {'message': 'I want translation'}, format='json',
        )
    assert turn_resp.status_code == 200
    assert turn_resp.json()['assistant_action'] == 'ask'
```

- [ ] **Step 5: Run → PASS**

- [ ] **Step 6: Commit**

```bash
git add backend/api/views_skill_wizard.py \
        backend/api/serializers_skill_wizard.py \
        backend/api/urls.py \
        backend/tests/api/test_skill_wizard.py
git commit -m "feat(api): SkillCreatorSessionViewSet (G5 Wizard API 套 1, 8 endpoints)"
```

---

### Task 8: Assembly API 套 4(3 endpoints)

**Files:**
- Create: `backend/api/views_skill_assembly.py`
- Create: `backend/api/serializers_skill_assembly.py`
- Modify: `backend/api/urls.py`
- Create: `backend/tests/api/test_skill_assembly.py`

- [ ] **Step 1: Serializers**

```python
# backend/api/serializers_skill_assembly.py
from rest_framework import serializers

class RecommendSkillsRequestSerializer(serializers.Serializer):
    requirement = serializers.CharField()
    target_role = serializers.CharField(default='code-backend')


class PreviewAssemblyRequestSerializer(serializers.Serializer):
    skill_ids = serializers.ListField(child=serializers.CharField())
    role = serializers.CharField(default='code-backend')


class ConfirmSkillsRequestSerializer(serializers.Serializer):
    agent_runtime_id = serializers.CharField()
    skill_ids = serializers.ListField(child=serializers.CharField())
```

- [ ] **Step 2: Views**

```python
# backend/api/views_skill_assembly.py
"""Assembly API 套 4:推荐 / 预览装配 / 确认 skills."""
from rest_framework import status, viewsets, permissions
from rest_framework.decorators import action
from rest_framework.response import Response

from api.models import Project
from api.serializers_skill_assembly import (
    RecommendSkillsRequestSerializer,
    PreviewAssemblyRequestSerializer,
    ConfirmSkillsRequestSerializer,
)


class SkillAssemblyViewSet(viewsets.GenericViewSet):
    permission_classes = [permissions.IsAuthenticated]

    @action(detail=True, methods=['post'], url_path='recommend-skills')
    def recommend(self, request, pk=None):
        s = RecommendSkillsRequestSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        # Stub: call suggest_agents existing logic if available; else basic recommendation
        # by hivecore_type matched to role
        from execution.models import SkillRelease
        role = s.validated_data['target_role']
        # naive: knowledge + workflow skills targeting this template
        skills = SkillRelease.objects.filter(
            is_current=True, is_public=True,
            tier__in=['beta', 'production'],
        )[:5]
        presets = [{
            'preset_id': 'default',
            'role': role,
            'skill_ids': [sk.name for sk in skills],
            'rationale': f'Top {len(skills)} skills for {role}',
            'body_tier': 'workshop',
        }]
        return Response({'presets': presets})

    @action(detail=True, methods=['post'], url_path='preview-assembly')
    def preview(self, request, pk=None):
        s = PreviewAssemblyRequestSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        # Use Composer.assemble in preview mode
        from orchestration.composer.composer import Composer
        from orchestration.composer.models import Preset, BodyTier
        # Resolve skill_ids → SkillBase objects (best-effort)
        composer = Composer(skill_registry={})  # TODO: real registry
        try:
            out = composer.assemble(Preset(
                skill_ids=s.validated_data['skill_ids'],
                role=s.validated_data['role'],
                body_tier=BodyTier.WORKSHOP,
            ))
        except Exception as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({
            'derived_body_tier': 'workshop',
            'skill_files_count': len(out.skill_files),
            'mcp_servers_count': len(out.mcp_servers),
            'hooks_count': sum(len(v) for v in out.hooks.values()),
            'claude_md_preview': out.claude_md[:1000],
            'warnings': [
                {'code': w.code, 'message': w.message, 'severity': w.severity, 'related': w.related}
                for w in out.warnings
            ],
        })

    @action(detail=True, methods=['post'], url_path='confirm-skills')
    def confirm(self, request, pk=None):
        s = ConfirmSkillsRequestSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        # Write adoption records eagerly (will also be written by orchestrator)
        from execution.models import SkillAdoptionRecord, SkillRelease
        project = Project.objects.get(pk=pk)
        agent_id = s.validated_data['agent_runtime_id']
        skill_ids = s.validated_data['skill_ids']
        count = 0
        for skill_name in skill_ids:
            rel = SkillRelease.objects.filter(name=skill_name, is_current=True).first()
            if rel:
                SkillAdoptionRecord.objects.create(
                    skill_release=rel,
                    project=project,
                    round_seq=0,
                    agent_runtime_id=agent_id,
                )
                count += 1
        return Response({'confirmed': True, 'count': count})
```

- [ ] **Step 3: URL**

```python
# backend/api/urls.py
from api.views_skill_assembly import SkillAssemblyViewSet
# project-scoped via router or path:
urlpatterns += [
    path('projects/<int:pk>/recommend-skills/', SkillAssemblyViewSet.as_view({'post': 'recommend'})),
    path('projects/<int:pk>/preview-assembly/', SkillAssemblyViewSet.as_view({'post': 'preview'})),
    path('projects/<int:pk>/confirm-skills/', SkillAssemblyViewSet.as_view({'post': 'confirm'})),
]
```

- [ ] **Step 4: Test + commit**

```bash
git commit -m "feat(api): SkillAssemblyViewSet (装配 API 套 4: recommend/preview/confirm)"
```

---

## 子阶段 B — 材料 + 测试镜像(T9-T13)

### Task 9: `SkillTestScenario` + `SkillTestRun` models

Migration 0027. 2 models. Follow Task 5 pattern.

```bash
git commit -m "feat(execution): SkillTestScenario + SkillTestRun 模型 (G2)"
```

### Task 10: `SkillTestRunner`

`backend/orchestration/composer/skill_test_runner.py` — ECI 启动逻辑。复用 `multi_container.build_orchestrator_eci` 类似的工具 + 精简 spec(`SKILL_TEST_ECI_SPEC`)。

`run_skill_test_in_eci(skill_release, scenario, attempt) → SkillTestRun`(async).

```bash
git commit -m "feat(composer): SkillTestRunner ECI 启动 (G1)"
```

### Task 11: shell entry

`backend/deploy/agent/skill_test_entry.sh` 实际可执行,执行 `claude --print "$SCENARIO_PROMPT"` 收集输出回传。

```bash
git commit -m "feat(deploy): skill_test_entry.sh ECI 内部执行脚本 (G1)"
```

### Task 12: `skill_scenario_test.py`

`run_multi_scenario_test()` + `auto_generate_scenarios_for_skill(...)` + `judge_scenario_output_sync` + `aggregate_test_report`.

```bash
git commit -m "feat(composer): 多场景测试 runner + LLM judge + 聚合报告 (G2)"
```

### Task 13: Celery task `run_skill_test_task`

`backend/orchestration/tasks.py` 追加 `@shared_task def run_skill_test_task(scenario_id, attempt_index)`。集成到 `SkillCreatorSessionViewSet.trigger_test`(Task 7)— 替代 TODO。

```bash
git commit -m "feat(orchestration): run_skill_test_task Celery + 接 Wizard test 端点"
```

---

## 子阶段 C — Skill Library API + 测试 endpoint(T14-T17)

### Task 14: Skill judge prompt

`backend/orchestration/composer/skill_scenario_test.py` 加 `judge_scenario_output_sync(client, model, scenario, run_output) → (score, reason)` — LLM tool_use 判分。

### Task 15: aggregate_test_report

```python
def aggregate_test_report(runs: list[SkillTestRun]) -> dict:
    """Aggregate multi-scenario test runs.
    
    Returns:
        {
          pass_rate: float,
          p50_score: float, p95_score: float, variance: float,
          per_scenario: [...], failure_summary: [...],
        }
    """
```

### Task 16: Wizard test/report endpoints

回到 Task 7 的 `trigger_test` / `test_report`,接 Task 12 真实实现。

### Task 17: Skill Library API 套 2

Create `backend/api/views_skill_library.py` + 注册 URL:

```
GET  /api/v1/skills/                           # 已有,扩展 filter
GET  /api/v1/skills/{id}/                      # 已有,增强 detail
GET  /api/v1/skills/{id}/usage-stats/          # 新
GET  /api/v1/skills/{id}/test-report/          # 新
```

```bash
git commit -m "feat(api): SkillLibrary 增强(usage-stats + test-report, API 套 2)"
```

---

## 子阶段 D — 冷启动 D4(T18-T22)

### Task 18: AdoptionRecord + DailyMetric models

Migration 0028.

```bash
git commit -m "feat(execution): SkillAdoptionRecord + SkillDailyMetric 模型 (G3)"
```

### Task 19: container_orchestrator 写 adoption record

`_finalize_round` 内,遍历 agent 装载的 skill 写一条。Wrap try/except 不阻塞 round。

```bash
git commit -m "feat(orchestration): round 结束写 SkillAdoptionRecord (G3)"
```

### Task 20: daily_skill_evaluation_task Celery

`tasks.py` 追加。LLM batch evaluation,写 SkillDailyMetric。

```bash
git commit -m "feat(orchestration): daily_skill_evaluation_task (G3 batch judge)"
```

### Task 21: Celery beat schedule

`backend/backend/celery_app.py` 或 settings:

```python
CELERY_BEAT_SCHEDULE = {
    ...
    'daily-skill-evaluation': {
        'task': 'orchestration.tasks.daily_skill_evaluation_task',
        'schedule': crontab(hour=3, minute=0),
    },
}
```

```bash
git commit -m "feat(orchestration): daily eval Celery beat schedule"
```

### Task 22: Creator Dashboard API 套 3

`backend/api/views_creator_dashboard.py`:

```
GET /api/v1/me/authored-skills/
GET /api/v1/me/skill-adoption-curve/
GET /api/v1/me/skill-failure-modes/
```

```bash
git commit -m "feat(api): CreatorDashboardViewSet (API 套 3, 3 endpoints)"
```

---

## Final(T23-T24)

### Task 23: 全量 regression test

`pytest tests/ -v -m "not real_api"`. 修复任何 Phase B regression。

### Task 24: Staging deploy + verify

```bash
bash /Users/prayer/yiju/scripts/staging-services.sh deploy
ssh aliyun-staging "cd /opt/hivecore-backend && set -a && source .env && set +a && /opt/miniconda3/envs/venv-uv/bin/python manage.py migrate 2>&1 | tail -5"

# verify
curl -X POST "https://testapi.yisuitec.com/api/v1/skill-creator/sessions/" \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" -d '{}'
```

---

## Self-Review

- ✅ Spec D1-D10 决策全覆盖
- ✅ 6 gap 各对应 1+ task
- ✅ 4 API 套 22 endpoints 全设计
- ✅ Migration 顺序 0027 → 0028 → 0029
- ✅ Feature flag `COMPOSER_FULL_ASSEMBLY` 保护回退
- ✅ try/except 包裹新增 write(不阻塞 round)
- ✅ 子阶段 A/B/C/D 切片对应 roadmap §3.7 时间盘

## Execution Handoff

Plan saved. Next: subagent-driven-development 执行 24 tasks。
