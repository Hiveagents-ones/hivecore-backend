# Skills-on-Demand P-G.5 — Catalog Discovery + Auto-Create Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let R4 agent LLMs query catalog via `lookup_skills` tool, decide each repo's skill list with `source: catalog | create` per item, and have Phase B.2-skills run both branches (catalog → SkillProposal approval flow; create → in-container skillscreator pipeline → register as platform skill) before sidecar agents start.

**Architecture:** Same 3-process boundary as Phase A (Django+Celery / ECI orchestrator / sidecar). New surfaces: (1) ECI orchestrator R4 step becomes a multi-tool LLM loop (`lookup_skills` + `submit_plan`); (2) backend exposes `POST /api/v1/skills/` to let ECI containers register newly-created skill releases without ORM access; (3) `SkillProposal` row now carries `auto_created_skills` read-only metadata.

**Tech Stack:** Django 4.x · DRF · PostgreSQL · Celery · Anthropic-API-compatible LLM (multi-turn tool use) · tarfile (existing P-G.2 packer) · OSS

**Related design doc:** `docs/superpowers/specs/2026-05-15-skills-on-demand-pg5-discovery-and-autocreate.md` (P1–P7 locked 2026-05-15).

**Branch:** `beta` (staging workspace). Cherry-pick to `aliyun` is gated on user sign-off and a complete Phase A merge — out of scope here.

---

## File Structure

### New files

| Path | Responsibility |
|---|---|
| `backend/api/views_skill_creator.py` | `SkillCreatorViewSet` exposing `POST /api/v1/skills/` so ECI container can register a newly-created `SkillRelease` via HTTP (no ORM) |
| `backend/api/serializers_skill_creator.py` | Serializer for create endpoint (`name`, `version`, `oss_key`, `sha256`, `hivecore_type`, `hivecore_tier`, `description_short`, `for_templates`) |
| `backend/execution/migrations/0023_skillproposal_auto_created.py` | Schema: add `SkillProposal.auto_created_skills = JSONField(default=list)` |
| `backend/orchestration/composer/skill_creator_trigger.py` | `trigger_skill_creation(api_client, specs)` — async wrapper that runs skillscreator pipeline for each spec, retries on 409 conflict by passing the error reason back to the LLM-generated name suggestor |
| `backend/tests/test_skill_creator_api.py` | API tests for `POST /api/v1/skills/` (success + 409 conflict + tenant ACL) |
| `backend/tests/test_skill_creator_trigger.py` | Unit tests for `trigger_skill_creation` (success path, 409 retry, OSS fail → skip) |
| `backend/tests/test_lookup_skills_tool.py` | Tests for the new `_run_lookup_skills` orchestrator helper |
| `backend/tests/test_phase_b2_two_branch.py` | Phase B.2-skills aggregation test: feeds mock R4 plans with mixed `source: catalog | create`, verifies branching |

### Modified files

| Path | Change |
|---|---|
| `backend/api/views_skills.py` | Add `?search=<term>` param support (filters `name` / `description_short`); already has tenant-ACL + `is_current` |
| `backend/api/urls.py` | Register `SkillCreatorViewSet` at `/api/v1/skills/` (the existing `SkillCatalogViewSet` is read-only, this adds POST handler) |
| `backend/execution/models.py` | Add `SkillProposal.auto_created_skills = JSONField(default=list)` |
| `backend/api/serializers_skill_proposal.py` | Add `auto_created_skills` to `SkillProposalSerializer.Meta.fields` (read-only) |
| `backend/orchestration/container_orchestrator.py:13498-13575` | Rewrite `_plan_tool` schema: remove `subtasks[].suggested_skills`, add top-level `repos[].skills[{name, source, reason}]` |
| `backend/orchestration/container_orchestrator.py:12120+` | Inside `_run_consensus` R4 section: add `_lookup_skills_tool` + change `_call_agent_plan_tool` from single-shot to multi-turn tool-use loop (max 10 iter) |
| `backend/orchestration/container_orchestrator.py:11939+` | `_consensus_tool` (R2 Manager) remove `repos[].skills` field (deprecated; R4 owns the decision now) |
| `backend/orchestration/container_orchestrator.py:9619+` | Phase B.2-skills: aggregate `repos[].skills` instead of `subtasks[].suggested_skills`; split by `source`; catalog branch → `build_proposal` (unchanged); create branch → `trigger_skill_creation` |
| `backend/orchestration/container_orchestrator.py:8462+` | `_build_skill_install_report` add `created_skills` + `failed_create_skills` fields |
| `backend/orchestration/composer/skill_proposal_builder.py` | No change to signature — still called from Phase B.2-skills with catalog-only suggestions |
| `backend/tests/test_skill_proposal_builder.py` | Verify unchanged behavior under the new aggregation contract |
| `backend/tests/test_submit_plan_schema.py` | Tests: `repos[].skills` exists, `subtasks[].suggested_skills` removed |

### Out of scope (Phase B)

- Frontend `auto_created_skills` rendering UI(后端字段 ready,前端集成另立)
- Skill quality review / dedup / cross-tenant promotion
- Cache invalidation strategy beyond "next round"(P6 lock 已决:本 round 不可见)
- Cross-round skill reuse beyond same-tenant catalog

---

## Conventions

- Same as Phase A: no `Co-Authored-By` lines, Conventional Commits, no commit amends, sibling-module style (`api/views_skill_*.py` not `api/views/skill_*.py`).
- `DJANGO_SETTINGS_MODULE=backend.settings_test` for pytest.
- `pre-commit` not installed on staging dev env — use `python -m py_compile` for smoke checks.
- ECI container code (under `orchestration/`) must NOT `import` Django ORM directly. Use `self.api_client` HTTP. Phase A.1 fixed the builder this way; new code in P-G.5 follows same rule.

---

## Task 1: Backend — `POST /api/v1/skills/` register endpoint for ECI container

**Files:**
- Create: `backend/api/serializers_skill_creator.py`
- Create: `backend/api/views_skill_creator.py`
- Modify: `backend/api/urls.py`
- Create: `backend/tests/test_skill_creator_api.py`

**Why:** ECI container generates a skill bundle (via skillscreator pipeline) + uploads tarball to OSS. It needs a way to register a `SkillRelease` row pointing to the OSS key. The existing `register_skill_release` helper is ORM-backed and not callable from ECI. This task exposes that as HTTP. Duplicate names return 409 with a structured reason so the LLM can rename and retry (P1 decision).

### Steps

- [ ] **Step 1: Write the failing tests**

Create `backend/tests/test_skill_creator_api.py`:

```python
import pytest
from rest_framework.test import APIClient
from django.contrib.auth import get_user_model
from execution.models import SkillRelease
from tenants.models import Tenant, TenantUser

User = get_user_model()


@pytest.fixture
def tenant_user(db):
    t = Tenant.objects.create(name='t', slug='t')
    u = User.objects.create_user(username='u', email='u@x.com', password='pw')
    TenantUser.objects.create(tenant=t, user=u, role='owner')
    return t, u


@pytest.mark.django_db
def test_create_skill_registers_release_as_platform(tenant_user):
    """P-G.5 Task 1: ECI container POSTs to register a created SkillRelease."""
    _, u = tenant_user
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.post(
        '/api/v1/skills/',
        {
            'name': 'fastapi-streaming-patterns',
            'version': '2026-05-15-001',
            'oss_key': 'skills/fastapi-streaming-patterns/2026-05-15-001.tar.gz',
            'sha256': 'a' * 64,
            'hivecore_type': 'knowledge',
            'hivecore_tier': 'workshop',
            'description_short': 'FastAPI streaming patterns (SSE/WebSocket).',
            'for_templates': ['code-backend'],
        },
        format='json',
    )
    assert resp.status_code == 201, resp.content
    body = resp.json()
    assert body['name'] == 'fastapi-streaming-patterns'
    # Author is platform (None) per P-G.5 B decision.
    rel = SkillRelease.objects.get(pk=body['id'])
    assert rel.author_user_id is None
    assert rel.created_by_tenant_id is None
    assert rel.is_current is True  # auto-current within tier
    assert rel.tier == 'production'  # platform creates land on production tier


@pytest.mark.django_db
def test_create_skill_duplicate_name_returns_409_with_reason(tenant_user):
    """P-G.5 P1: duplicate name → 409 with structured reason for LLM rename."""
    _, u = tenant_user
    SkillRelease.objects.create(
        name='taken-skill', version='2026-01-01-001',
        oss_key='skills/taken-skill/v1.tar.gz',
        hivecore_type='knowledge', is_current=True, tier='production',
    )
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.post(
        '/api/v1/skills/',
        {
            'name': 'taken-skill',
            'version': '2026-05-15-001',
            'oss_key': 'skills/taken-skill/2026-05-15-001.tar.gz',
            'sha256': 'b' * 64,
            'hivecore_type': 'knowledge',
            'hivecore_tier': 'workshop',
            'description_short': 'Duplicate.',
        },
        format='json',
    )
    assert resp.status_code == 409
    body = resp.json()
    assert 'name' in body
    assert 'taken-skill' in str(body)
    # Reason text must be specific enough for LLM to act on it.
    assert 'already' in str(body).lower() or 'exists' in str(body).lower()


@pytest.mark.django_db
def test_create_skill_requires_auth():
    """Anonymous POST rejected."""
    resp = APIClient().post('/api/v1/skills/', {}, format='json')
    assert resp.status_code in (401, 403)
```

- [ ] **Step 2: Run the failing tests**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/test_skill_creator_api.py -v
```

Expected: FAIL — endpoint not registered.

- [ ] **Step 3: Create the serializer**

Create `backend/api/serializers_skill_creator.py`:

```python
"""Serializer for POST /api/v1/skills/ (P-G.5).

Used by ECI orchestrator container to register a newly-created
SkillRelease via HTTP. Platform skills only (author=None).
"""

from rest_framework import serializers

from execution.models import SkillRelease


class SkillCreateSerializer(serializers.ModelSerializer):
    """Write-only serializer for skill creation by ECI container."""

    class Meta:
        model = SkillRelease
        fields = [
            'name', 'version', 'oss_key', 'sha256',
            'hivecore_type', 'hivecore_tier',
            'description_short', 'for_templates',
        ]

    def validate_name(self, value):
        """Reject duplicate names — caller should rename and retry (P1)."""
        if SkillRelease.objects.filter(name=value).exists():
            raise serializers.ValidationError(
                f"Skill name '{value}' already exists. "
                f"Propose a more specific name (consider scope, "
                f"version, or context) and retry."
            )
        return value
```

- [ ] **Step 4: Create the viewset**

Create `backend/api/views_skill_creator.py`:

```python
"""Skill creation endpoint (P-G.5).

Sibling-module style. Used by ECI orchestrator container's
skillscreator pipeline. Creates SkillRelease as platform-owned
(author_user=None, created_by_tenant=None, tier=production,
is_current=True).
"""

from __future__ import annotations

import logging

from rest_framework import permissions, status, viewsets
from rest_framework.response import Response

from api.serializers_skill_creator import SkillCreateSerializer
from execution.models import SkillRelease

logger = logging.getLogger(__name__)


class SkillCreatorViewSet(viewsets.GenericViewSet):
    """Platform-skill registration via HTTP.

    The catalog viewset (api/views_skills.py:SkillCatalogViewSet) is
    read-only by design; this one handles writes from the ECI container.
    Authentication is required but the actor is the system user driving
    the round (or a service identity in the future).
    """

    serializer_class = SkillCreateSerializer
    permission_classes = [permissions.IsAuthenticated]

    def create(self, request):
        s = SkillCreateSerializer(data=request.data)
        if not s.is_valid():
            # Duplicate-name validation error is a 409 (P1).
            name_errors = s.errors.get('name', [])
            is_duplicate = any(
                'already exists' in str(e) for e in name_errors
            )
            return Response(
                s.errors,
                status=(
                    status.HTTP_409_CONFLICT
                    if is_duplicate
                    else status.HTTP_400_BAD_REQUEST
                ),
            )
        rel = SkillRelease.objects.create(
            **s.validated_data,
            tier='production',
            is_current=True,
            author_user=None,
            created_by_tenant=None,
        )
        logger.info(
            '[skill-creator] platform skill registered: %s@%s (id=%s)',
            rel.name, rel.version, rel.id,
        )
        return Response(
            {'id': rel.id, 'name': rel.name, 'version': rel.version,
             'tier': rel.tier, 'is_current': rel.is_current},
            status=status.HTTP_201_CREATED,
        )
```

- [ ] **Step 5: Register route**

In `backend/api/urls.py`, add to imports (group with other `views_skill_*` imports):

```python
from .views_skill_creator import SkillCreatorViewSet
```

And add to `urlpatterns` (after the existing `SkillCatalogViewSet` router registration, as a flat path because POST goes to the collection endpoint):

```python
urlpatterns += [
    path(
        'skills/',
        SkillCreatorViewSet.as_view({'post': 'create'}),
        name='skill-create',
    ),
]
```

Note: This co-exists with the router-registered `r"skills"` (which provides `GET /skills/` and `GET /skills/<pk>/`). The flat `path` for `POST /skills/` is added separately because DefaultRouter is keyed to the ReadOnlyModelViewSet.

> **Caveat — verify before implementing**: Django URL resolution is order-dependent. If the router-registered `r"skills"` claims `POST /skills/` (returning 405), the flat path won't be reached. Test order in `urls.py`: put the flat path BEFORE `path("", include(router.urls))` so it matches first. If conflicts arise, alternative: extend `SkillCatalogViewSet` to also handle POST instead of a separate viewset.

- [ ] **Step 6: Run the tests**

```bash
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/test_skill_creator_api.py -v
```

Expected: All 3 tests PASS.

- [ ] **Step 7: Commit**

```bash
git add api/serializers_skill_creator.py api/views_skill_creator.py api/urls.py tests/test_skill_creator_api.py
git commit -m "feat(api): add POST /skills/ for ECI container skill registration"
```

---

## Task 2: Backend — Catalog endpoint `?search=` parameter

**Files:**
- Modify: `backend/api/views_skills.py`
- Modify: `backend/tests/test_skill_catalog_api.py`

**Why:** R4 LLM uses `lookup_skills(query)` tool which translates to `GET /api/v1/skills/?search=<query>&page_size=50`. Backend needs `search` query param.

### Steps

- [ ] **Step 1: Write the failing test**

Append to `backend/tests/test_skill_catalog_api.py`:

```python
@pytest.mark.django_db
def test_catalog_search_filters_name_and_description(two_tenants_with_skills):
    """P-G.5 Task 2: ?search=<term> matches name + description_short."""
    _, _, u1 = two_tenants_with_skills
    # Add a skill whose only match is in description_short.
    SkillRelease.objects.create(
        name='other-skill', version='2026-05-15-001',
        oss_key='skills/other-skill/2026-05-15-001.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.WORKFLOW,
        tier=SkillRelease.Tier.PRODUCTION, is_current=True,
        description_short='Streaming patterns for FastAPI.',
    )
    client = APIClient()
    client.force_authenticate(user=u1)
    resp = client.get('/api/v1/skills/?search=streaming')
    assert resp.status_code == 200
    names = {item['name'] for item in resp.json()['results']}
    assert 'other-skill' in names  # matched by description
    assert 't1-private-skill' not in names  # no match
```

- [ ] **Step 2: Run the failing test**

```bash
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/test_skill_catalog_api.py::test_catalog_search_filters_name_and_description -v
```

Expected: FAIL — search param ignored.

- [ ] **Step 3: Add `search` filter to viewset**

In `backend/api/views_skills.py:SkillCatalogViewSet.get_queryset()`, add at end of the function (after the existing `qs.filter(...)` chain, before `return qs.order_by('name')`):

```python
        # P-G.5: search-by-text (matches name OR description_short).
        # Used by R4 LLM lookup_skills tool to discover relevant skills.
        from django.db.models import Q
        search = self.request.query_params.get('search')
        if search:
            qs = qs.filter(
                Q(name__icontains=search)
                | Q(description_short__icontains=search)
            )
```

(`Q` is likely already imported; verify with `head -20 backend/api/views_skills.py`. If not, add to imports.)

- [ ] **Step 4: Run the test**

```bash
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/test_skill_catalog_api.py -v
```

Expected: All catalog tests PASS (existing + new).

- [ ] **Step 5: Commit**

```bash
git add api/views_skills.py tests/test_skill_catalog_api.py
git commit -m "feat(api): add ?search= filter to skill catalog for R4 lookup tool"
```

---

## Task 3: Backend — `SkillProposal.auto_created_skills` field

**Files:**
- Modify: `backend/execution/models.py`
- Create: `backend/execution/migrations/0023_skillproposal_auto_created.py`
- Modify: `backend/api/serializers_skill_proposal.py`
- Modify: `backend/tests/test_skill_proposal_model.py`
- Modify: `backend/tests/test_skill_proposal_api.py`

**Why:** P-G.5 §A — agent-created skills go in a read-only display section of the SkillProposal (user sees what AI auto-built, but cannot reject — P-G.4 decided non-design conversations need round-launch parity).

### Steps

- [ ] **Step 1: Write the failing test**

Append to `backend/tests/test_skill_proposal_model.py`:

```python
@pytest.mark.django_db
def test_skill_proposal_carries_auto_created_skills(setup_tenant_project_round):
    """P-G.5 Task 3: auto_created_skills is a read-only list of AI-created skill metadata."""
    _, _, _, er = setup_tenant_project_round
    sp = SkillProposal.objects.create(
        round=er, round_seq=0,
        proposed_skills=[],
        auto_created_skills=[
            {'name': 'fastapi-streaming', 'requested_by_agent': 'backend-1',
             'reason': 'SSE needs'},
            {'name': 'redis-pubsub-helpers', 'requested_by_agent': 'backend-1'},
        ],
    )
    sp.refresh_from_db()
    assert len(sp.auto_created_skills) == 2
    assert sp.auto_created_skills[0]['name'] == 'fastapi-streaming'
```

Also append to `backend/tests/test_skill_proposal_api.py`:

```python
@pytest.mark.django_db
def test_create_proposal_with_auto_created_skills(tenant_round_ctx):
    """Orchestrator POST may include auto_created_skills payload."""
    _, u, _, er = tenant_round_ctx
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.post(
        f'/api/v1/rounds/{er.id}/skill-proposals/',
        {
            'round_seq': 0,
            'proposed_skills': [{'name': 'tenant-skill'}],
            'auto_created_skills': [
                {'name': 'fastapi-streaming', 'requested_by_agent': 'backend-1'},
            ],
        },
        format='json',
    )
    assert resp.status_code == 201, resp.content
    body = resp.json()
    assert len(body['auto_created_skills']) == 1
    assert body['auto_created_skills'][0]['name'] == 'fastapi-streaming'
```

- [ ] **Step 2: Run to verify failure**

```bash
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/test_skill_proposal_model.py::test_skill_proposal_carries_auto_created_skills tests/test_skill_proposal_api.py::test_create_proposal_with_auto_created_skills -v
```

Expected: FAIL — field not on model.

- [ ] **Step 3: Add field to `SkillProposal`**

In `backend/execution/models.py`, inside `class SkillProposal`, add a field after `final_skills`:

```python
    auto_created_skills = models.JSONField(
        default=list, blank=True,
        help_text='Read-only metadata for skills that the orchestrator '
                  'auto-created via skillscreator during this round (P-G.5). '
                  'List of {name, requested_by_agent, reason?}. '
                  'User cannot reject these (they are already created); '
                  'this field exists so the UI can show them.',
    )
```

- [ ] **Step 4: Generate migration**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
python manage.py makemigrations execution --name skillproposal_auto_created
```

Expected: `Migrations for 'execution': execution/migrations/0023_skillproposal_auto_created.py` with one `AddField` op.

- [ ] **Step 5: Apply migration**

```bash
python manage.py migrate execution
```

Expected: `Applying execution.0023_skillproposal_auto_created... OK`.

- [ ] **Step 6: Expose field in serializers**

In `backend/api/serializers_skill_proposal.py`:

- `SkillProposalSerializer.Meta.fields` — add `'auto_created_skills'` to the list
- `SkillProposalSerializer.Meta.read_only_fields` — leave alone (it's writable on create — only read-only from end-user perspective)
- `SkillProposalCreateSerializer.Meta.fields` — add `'auto_created_skills'` (orchestrator may POST it)

Example diff for `SkillProposalSerializer`:

```python
class SkillProposalSerializer(serializers.ModelSerializer):
    class Meta:
        model = SkillProposal
        fields = [
            'id', 'round', 'round_seq', 'status',
            'proposed_skills', 'final_skills',
            'auto_created_skills',  # P-G.5
            'requested_at', 'decided_at', 'decided_by',
        ]
        read_only_fields = [
            'id', 'status', 'final_skills',
            'requested_at', 'decided_at', 'decided_by',
        ]


class SkillProposalCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = SkillProposal
        fields = ['round_seq', 'proposed_skills', 'auto_created_skills']  # P-G.5

    # validate_proposed_skills unchanged
```

- [ ] **Step 7: Run all proposal tests**

```bash
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/test_skill_proposal_model.py tests/test_skill_proposal_api.py -v
```

Expected: All PASS (existing + 2 new).

- [ ] **Step 8: Commit**

```bash
git add execution/models.py execution/migrations/0023_skillproposal_auto_created.py \
        api/serializers_skill_proposal.py \
        tests/test_skill_proposal_model.py tests/test_skill_proposal_api.py
git commit -m "feat(execution): SkillProposal.auto_created_skills for P-G.5 display"
```

---

## Task 4: Orchestrator — Rewrite `_plan_tool` schema (remove suggested_skills, add repos[].skills)

**Files:**
- Modify: `backend/orchestration/container_orchestrator.py:13498-13575` (the `_plan_tool` dict literal block inside `_run_consensus`)
- Modify: `backend/tests/test_submit_plan_schema.py`

**Why:** P-G.5 §D — single decision point. R4 each agent decides per-repo skills with explicit `source` label. Phase A Task 5's `subtasks[].suggested_skills` removed (P7 decision).

### Steps

- [ ] **Step 1: Write the failing tests**

Replace `backend/tests/test_submit_plan_schema.py` content (or append new tests + delete old):

```python
import inspect


def test_submit_plan_tool_has_repos_skills_field():
    """P-G.5: submit_plan must expose repos[].skills[{name, source, reason}]."""
    from orchestration.container_orchestrator import ContainerOrchestrator
    src = inspect.getsource(ContainerOrchestrator)
    # Locate the submit_plan tool dict.
    idx = src.find('"name": "submit_plan"')
    assert idx != -1, 'submit_plan tool definition not found'
    snippet = src[idx:idx + 5000]
    assert '"repos"' in snippet, (
        'repos field missing from submit_plan tool schema'
    )
    assert '"source"' in snippet, (
        'source field missing — must be on repos[].skills[] items'
    )
    # Source must constrain to catalog | create.
    assert (
        '"catalog"' in snippet and '"create"' in snippet
    ), 'source enum should include catalog and create'


def test_submit_plan_tool_no_longer_has_subtasks_suggested_skills():
    """P-G.5 P7: deprecated flat field removed."""
    from orchestration.container_orchestrator import ContainerOrchestrator
    src = inspect.getsource(ContainerOrchestrator)
    idx = src.find('"name": "submit_plan"')
    snippet = src[idx:idx + 5000]
    assert '"suggested_skills"' not in snippet, (
        'subtasks[].suggested_skills should be removed in P-G.5'
    )


def test_submit_plan_tool_repos_skills_optional():
    """repos itself is required (subtasks live there too) but skills[] is optional."""
    from orchestration.container_orchestrator import ContainerOrchestrator
    src = inspect.getsource(ContainerOrchestrator)
    idx = src.find('"name": "submit_plan"')
    snippet = src[idx:idx + 5000]
    # skills not in any "required" array inside the repos schema.
    # Find the repos block.
    repos_idx = snippet.find('"repos"')
    repos_block = snippet[repos_idx:repos_idx + 2000]
    # The inner items' required list should NOT include skills.
    # (skills are optional for each repo because not every repo needs skills.)
    inner_required_idx = repos_block.find('"required"')
    if inner_required_idx != -1:
        req_block = repos_block[inner_required_idx:inner_required_idx + 200]
        assert 'skills' not in req_block.split(']')[0]
```

- [ ] **Step 2: Run failing tests**

```bash
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/test_submit_plan_schema.py -v
```

Expected: FAIL (old `suggested_skills` still present; no `repos` field).

- [ ] **Step 3: Rewrite `_plan_tool` schema**

In `backend/orchestration/container_orchestrator.py`, locate the `_plan_tool` dict (Phase A Task 5 had it at ~13498). Read the current block to confirm exact location. The full new block:

```python
        _plan_tool = {
            "name": "submit_plan",
            "description": "提交你的详细执行计划",
            "input_schema": {
                "type": "object",
                "properties": {
                    "subtasks": {
                        "type": "array",
                        "description": "子任务列表",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "description": {"type": "string"},
                                "parent_requirements": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "对应的需求 ID 列表",
                                },
                                "files": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "涉及的文件路径",
                                },
                                "depends_on": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "依赖的子任务 ID",
                                },
                            },
                            "required": [
                                "id", "description",
                                "parent_requirements", "files",
                            ],
                        },
                    },
                    "dependencies_on_others": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "agent": {"type": "string"},
                                "what": {"type": "string"},
                                "blocking": {"type": "boolean"},
                            },
                        },
                    },
                    "estimated_files": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "repos": {
                        "type": "array",
                        "description": (
                            "你负责的每个仓库的 skill 决策。每个 repo 列出"
                            "本次需要装的 skill 列表,每项标 source: catalog "
                            "(从已有 catalog 选,需用户审批) 或 create "
                            "(catalog 没合适的,容器内现造,无需审批)。可选 — "
                            "如果不需要额外 skill,留空。"
                        ),
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {
                                    "type": "string",
                                    "description": "仓库名(对应 R2 consensus 的 repos[].name)",
                                },
                                "skills": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "name": {
                                                "type": "string",
                                                "description": (
                                                    "Skill kebab-case 名称。"
                                                    "source=catalog 时必须是 lookup_skills "
                                                    "返回过的名字;source=create 时 LLM 自定 "
                                                    "(必须是 kebab-case 且具体到使用场景)"
                                                ),
                                            },
                                            "source": {
                                                "type": "string",
                                                "enum": ["catalog", "create"],
                                                "description": (
                                                    "catalog: 装 catalog 已有 skill (走 "
                                                    "SkillProposal 让 user 审批);"
                                                    "create: catalog 没合适的,本轮容器内 "
                                                    "现造一个 (无需 user 审批,但用户能看)"
                                                ),
                                            },
                                            "reason": {
                                                "type": "string",
                                                "description": (
                                                    "为什么需要这个 skill。source=create 时,"
                                                    "这段也是 skillscreator 写 SKILL.md 的 "
                                                    "specification 输入,务必详细。"
                                                ),
                                            },
                                        },
                                        "required": ["name", "source"],
                                    },
                                },
                            },
                            "required": ["name"],
                        },
                    },
                },
                "required": ["subtasks", "estimated_files"],
            },
        }
```

Notes on this rewrite:
- `subtasks[].suggested_skills` removed (Phase A Task 5 field, P-G.5 P7 decision)
- New `repos` array at top level (matches `_consensus_tool.repos` from R2)
- `repos[].skills[]` is optional (empty array if no skills)
- `repos[].skills[].source` constrained to enum

- [ ] **Step 4: Run schema tests + import smoke**

```bash
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/test_submit_plan_schema.py -v
python -c "from orchestration.container_orchestrator import ContainerOrchestrator; print('import OK')"
python -m py_compile orchestration/container_orchestrator.py
```

Expected: All 3 schema tests PASS, import OK, no compile errors.

- [ ] **Step 5: Commit**

```bash
git add orchestration/container_orchestrator.py tests/test_submit_plan_schema.py
git commit -m "feat(orchestration): submit_plan tool repos[].skills schema (P-G.5)"
```

---

## Task 5: Orchestrator — Deprecate `_consensus_tool.repos[].skills` (R2 field)

**Files:**
- Modify: `backend/orchestration/container_orchestrator.py:11939+` (the `_consensus_tool` dict in R2 Manager call)
- Create or modify: `backend/tests/test_consensus_tool_schema.py`

**Why:** P-G.5 §D — single ownership of skill decisions at R4. R2 Manager doesn't decide skills any more. Phase A Task B.6 added `repos[].skills` here; this task removes it cleanly.

### Steps

- [ ] **Step 1: Write the failing test**

Create or append to `backend/tests/test_consensus_tool_schema.py`:

```python
import inspect


def test_consensus_tool_has_no_skills_field():
    """P-G.5 §D: R2 _consensus_tool repos[].skills removed (decision moved to R4)."""
    from orchestration.container_orchestrator import ContainerOrchestrator
    src = inspect.getsource(ContainerOrchestrator)
    idx = src.find('"name": "submit_consensus"')
    assert idx != -1, 'submit_consensus tool definition not found'
    # Look only at the consensus tool block (next 4000 chars).
    snippet = src[idx:idx + 4000]
    # The consensus tool used to have repos[].skills (Phase A Task B.6).
    # P-G.5 §D moves the decision to R4 submit_plan, so consensus tool
    # repos[] should NOT have a skills field any more.
    # Find the repos block:
    repos_idx = snippet.find('"repos"')
    if repos_idx == -1:
        # Tool may not expose repos at all — that's also fine.
        return
    repos_block = snippet[repos_idx:repos_idx + 2000]
    # Inside repos.items.properties:
    properties_idx = repos_block.find('"properties"')
    if properties_idx == -1:
        return
    properties_block = repos_block[properties_idx:properties_idx + 1000]
    assert '"skills"' not in properties_block, (
        '_consensus_tool repos[].skills should be removed per P-G.5 §D'
    )
```

- [ ] **Step 2: Run failing test**

```bash
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/test_consensus_tool_schema.py -v
```

Expected: FAIL — skills still in repos.

- [ ] **Step 3: Locate and edit `_consensus_tool`**

Find the dict (look for `"name": "submit_consensus"` near line 11939; Read 100 lines around that point to confirm exact lines). Locate `"repos"` → `"items"` → `"properties"` → `"skills"` block (Phase A Task B.6 added it). Delete just the `"skills": {...}` property entry, and remove `"skills"` from the inner `"required"` array if present. Leave `"name"`, `"path"`, etc. (other repo properties) untouched.

Example diff: if the current block looks like

```python
"properties": {
    "name": {"type": "string"},
    "path": {"type": "string"},
    "skills": {
        "type": "array",
        "items": {"type": "string"},
        "description": "...",
    },
    "language": {"type": "string"},
},
```

remove `"skills": {...},` → becomes

```python
"properties": {
    "name": {"type": "string"},
    "path": {"type": "string"},
    "language": {"type": "string"},
},
```

- [ ] **Step 4: Run tests + smoke import**

```bash
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/test_consensus_tool_schema.py -v
python -m py_compile orchestration/container_orchestrator.py
```

Expected: Test PASS.

- [ ] **Step 5: Commit**

```bash
git add orchestration/container_orchestrator.py tests/test_consensus_tool_schema.py
git commit -m "refactor(orchestration): drop _consensus_tool repos[].skills (P-G.5 §D)"
```

---

## Task 6: Orchestrator — `lookup_skills` tool + R4 LLM tool-use loop

**Files:**
- Modify: `backend/orchestration/container_orchestrator.py` (the `_call_agent_plan_tool` function around line 13574+)
- Create: `backend/tests/test_lookup_skills_tool.py`

**Why:** P-G.5 §C — R4 LLM uses `lookup_skills(query)` to discover catalog before deciding skills. Requires changing single-shot LLM call into multi-tool loop (max 10 iterations per P5).

### Steps

- [ ] **Step 1: Write the failing test**

Create `backend/tests/test_lookup_skills_tool.py`:

```python
"""Tests for the R4 lookup_skills tool helper (P-G.5).

The orchestrator must:
1. Define a `lookup_skills` tool alongside `submit_plan`
2. Multi-turn loop: handle lookup_skills tool calls by hitting catalog,
   appending results, continuing until LLM calls submit_plan or limit hit
3. Cap iterations at 10 (P5 decision)
4. Cap each lookup result at 50 items (P4 decision)
"""

from unittest.mock import MagicMock
import json


def test_run_lookup_skills_executes_catalog_query():
    """Helper makes HTTP request via api_client and returns top 50 items."""
    from orchestration.container_orchestrator import _run_lookup_skills

    api_client = MagicMock()
    api_client.get.return_value = {
        'results': [
            {'name': 'django-orm-basics', 'description_short': 'Django ORM'},
            {'name': 'python-rest', 'description_short': 'REST patterns'},
        ],
        'count': 2,
    }
    items = _run_lookup_skills(api_client=api_client, query='django')
    assert len(items) == 2
    assert items[0]['name'] == 'django-orm-basics'
    # Verify the URL passed search and page_size limit.
    call_path = api_client.get.call_args.args[0]
    assert 'search=django' in call_path
    assert 'page_size=50' in call_path


def test_run_lookup_skills_caps_at_50_items():
    """P4: lookup never returns more than 50 items even if backend doesn't paginate."""
    from orchestration.container_orchestrator import _run_lookup_skills
    api_client = MagicMock()
    api_client.get.return_value = {
        'results': [{'name': f'skill-{i}', 'description_short': f'S{i}'} for i in range(100)],
        'count': 100,
    }
    items = _run_lookup_skills(api_client=api_client, query='')
    assert len(items) == 50


def test_run_lookup_skills_tolerates_list_response_shape():
    """If backend ever returns bare list (no pagination), the helper still works."""
    from orchestration.container_orchestrator import _run_lookup_skills
    api_client = MagicMock()
    api_client.get.return_value = [
        {'name': 'a', 'description_short': 'A'},
        {'name': 'b', 'description_short': 'B'},
    ]
    items = _run_lookup_skills(api_client=api_client, query='')
    assert len(items) == 2
```

- [ ] **Step 2: Run failing test**

```bash
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/test_lookup_skills_tool.py -v
```

Expected: FAIL — `_run_lookup_skills` not defined.

- [ ] **Step 3: Add `_run_lookup_skills` helper**

In `backend/orchestration/container_orchestrator.py`, add at module top-level (above `class ContainerOrchestrator`):

```python
def _run_lookup_skills(*, api_client, query: str) -> list[dict]:
    """Execute a catalog search via HTTP, return top 50 items (P-G.5 P4).

    Used by the R4 LLM tool-use loop to let the agent discover what
    skills exist in the catalog before deciding which to suggest.

    Args:
        api_client:
            HiveCoreAPIClient with sync .get(path).
        query (`str`):
            Search term (matches name + description_short server-side).
            Empty string returns top 50 of full catalog.

    Returns:
        `list[dict]`: Each item has at minimum {name, description_short}.
            Hard-capped at 50 entries (P-G.5 P4 decision).
    """
    import urllib.parse
    safe = urllib.parse.quote(query or '', safe='')
    path = f'/api/v1/skills/?search={safe}&page_size=50'
    resp = api_client.get(path)
    if isinstance(resp, dict):
        items = resp.get('results', [])
    elif isinstance(resp, list):
        items = resp
    else:
        items = []
    return items[:50]
```

- [ ] **Step 4: Run helper tests**

```bash
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/test_lookup_skills_tool.py -v
```

Expected: All 3 helper tests PASS.

- [ ] **Step 5: Define `_lookup_skills_tool` schema + integrate into `_call_agent_plan_tool` loop**

In `backend/orchestration/container_orchestrator.py:13574+` (inside `_call_agent_plan_tool`), **rewrite** the function body to loop on tool use. Read the existing function first to understand its retry/validation logic — preserve schema validation on the final `submit_plan` invocation.

The new structure:

```python
        # Tool that lets agent LLM discover what's in the catalog.
        _lookup_skills_tool = {
            "name": "lookup_skills",
            "description": (
                "查询 catalog 中的可用 skill。返回 top 50 个匹配,每项含 "
                "{name, description_short}。先用这个工具发现你要写的代码 "
                "可能用到的 skill,再决定每个 repo 的 skills 列表填到 "
                "submit_plan 的 repos[].skills 里。"
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": (
                            "搜索关键词(在 name 或 description_short 里 "
                            "匹配)。空字符串返回 catalog 头 50 项。"
                        ),
                    },
                },
                "required": ["query"],
            },
        }

        async def _call_agent_plan_tool(
            prompt: str, system: str, *, label: str = "",
        ) -> dict | None:
            """Call agent LLM with lookup_skills + submit_plan tools.

            Multi-turn loop (max 10 iterations, P-G.5 P5):
              - Each iteration the LLM may call lookup_skills (0+ times)
                or submit_plan (once, ends the loop).
              - lookup_skills tool calls are answered with catalog results
                and we continue the loop.
              - submit_plan tool call returns the validated dict (preserves
                schema-validation retry logic from before P-G.5).
            """
            MAX_ITERATIONS = 10
            schema_retries_left = 3
            messages: list[dict] = [
                {"role": "user", "content": prompt},
            ]
            logger.info(
                "[PlanCall] %s: prompt=%d chars, starting tool loop",
                label, len(prompt),
            )
            for iteration in range(MAX_ITERATIONS):
                try:
                    _t0 = asyncio.get_event_loop().time()
                    resp = await client.messages.create(
                        model=model,
                        max_tokens=8192,
                        system=system,
                        tools=[_lookup_skills_tool, _plan_tool],
                        tool_choice={"type": "auto"},
                        messages=messages,
                    )
                    _elapsed = asyncio.get_event_loop().time() - _t0
                    _usage = getattr(resp, "usage", None)
                    logger.info(
                        "[PlanCall] %s iter=%d: %.1fs, in=%s out=%s",
                        label, iteration, _elapsed,
                        getattr(_usage, "input_tokens", "?"),
                        getattr(_usage, "output_tokens", "?"),
                    )

                    # Collect all tool_use blocks in the assistant message.
                    tool_uses = [
                        b for b in resp.content if b.type == "tool_use"
                    ]
                    if not tool_uses:
                        logger.warning(
                            "[PlanCall] %s iter=%d: no tool_use, retrying",
                            label, iteration,
                        )
                        messages.append({
                            "role": "assistant", "content": list(resp.content),
                        })
                        messages.append({
                            "role": "user",
                            "content": (
                                "请使用 lookup_skills 工具查 catalog,"
                                "然后调用 submit_plan 提交执行计划。"
                            ),
                        })
                        continue

                    # Persist the assistant turn (with all tool calls).
                    messages.append({
                        "role": "assistant",
                        "content": list(resp.content),
                    })

                    # Process tool calls in order.
                    tool_results: list[dict] = []
                    submit_plan_data: dict | None = None
                    for block in tool_uses:
                        data = block.input
                        if isinstance(data, str):
                            data = json.loads(data)
                        if block.name == "lookup_skills":
                            try:
                                q = data.get("query", "") if isinstance(data, dict) else ""
                                items = _run_lookup_skills(
                                    api_client=self.api_client,
                                    query=str(q),
                                )
                                tool_results.append({
                                    "type": "tool_result",
                                    "tool_use_id": block.id,
                                    "content": json.dumps(
                                        {"count": len(items), "items": items},
                                        ensure_ascii=False,
                                    ),
                                })
                            except Exception as _exc:
                                logger.exception(
                                    "[PlanCall] %s lookup_skills failed: %r",
                                    label, _exc,
                                )
                                tool_results.append({
                                    "type": "tool_result",
                                    "tool_use_id": block.id,
                                    "content": json.dumps({"error": str(_exc)}),
                                    "is_error": True,
                                })
                        elif block.name == "submit_plan":
                            submit_plan_data = (
                                _unwrap_tool_input(data)
                                if isinstance(data, dict) else None
                            )
                        else:
                            logger.warning(
                                "[PlanCall] %s: unknown tool %r",
                                label, block.name,
                            )

                    # If lookup happened, send results and continue loop.
                    if tool_results and submit_plan_data is None:
                        messages.append({
                            "role": "user",
                            "content": tool_results,
                        })
                        continue

                    # If submit_plan called, validate and return.
                    if submit_plan_data is not None:
                        sts = submit_plan_data.get("subtasks")
                        valid = (
                            isinstance(sts, list)
                            and all(isinstance(s, dict) for s in sts)
                            and len(sts) > 0
                        )
                        if valid:
                            return submit_plan_data
                        # Schema-invalid: retry within iteration budget.
                        schema_retries_left -= 1
                        if schema_retries_left <= 0:
                            logger.error(
                                "[PlanCall] %s: schema-invalid submit_plan, "
                                "no retries left", label,
                            )
                            return None
                        messages.append({
                            "role": "user",
                            "content": (
                                "subtasks 必须是 list-of-dict 且非空。"
                                "请重新调用 submit_plan。"
                            ),
                        })
                        continue

                except Exception as _outer:
                    logger.exception(
                        "[PlanCall] %s iter=%d: LLM call failed: %r",
                        label, iteration, _outer,
                    )
                    # Don't retry on unrecoverable errors.
                    if iteration >= 2:
                        return None
                    continue

            logger.warning(
                "[PlanCall] %s: max iterations (%d) reached without submit_plan",
                label, MAX_ITERATIONS,
            )
            return None
```

Notes:
- Replaces the existing `for attempt in range(max_retries):` loop.
- Tool list now has 2 items: `_lookup_skills_tool` + `_plan_tool` (must be defined before this function, which they will be since they're in the same enclosing function scope).
- Schema validation on `submit_plan` preserved.
- `_unwrap_tool_input` reused (assumed already defined; if not, use `data` directly).
- Iteration budget = 10 (P5).

- [ ] **Step 6: Verify helper tests still pass + skim sanity**

```bash
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/test_lookup_skills_tool.py tests/test_submit_plan_schema.py -v
python -m py_compile orchestration/container_orchestrator.py
python -c "from orchestration.container_orchestrator import ContainerOrchestrator, _run_lookup_skills; print('OK')"
```

Expected: All PASS, imports OK.

- [ ] **Step 7: Commit**

```bash
git add orchestration/container_orchestrator.py tests/test_lookup_skills_tool.py
git commit -m "feat(orchestration): R4 lookup_skills tool + multi-turn LLM loop"
```

---

## Task 7: Orchestrator — `trigger_skill_creation` (HTTP-based skill creator wrapper)

**Files:**
- Create: `backend/orchestration/composer/skill_creator_trigger.py`
- Create: `backend/tests/test_skill_creator_trigger.py`

**Why:** Phase B.2-skills calls this with per-spec data; the helper drives skillscreator pipeline + POSTs to `/api/v1/skills/` to register. On 409 (duplicate name), the helper signals back to the caller to let LLM rename. Since R4 already finished and we don't have an LLM here, **409 in this loop is rare** — but we still handle it (skip the skill, record failure). The LLM-rename retry happens at R4 phase, not here.

**Decision clarification (P1)**: P1 said LLM should rename on 409 at R4. But by the time `trigger_skill_creation` runs (Phase B.2-skills, after R4 ended), we can't re-invoke LLM economically. So: if 409 happens here, we just **skip** the skill and add it to `failed_create_skills` (same path as creator-fail per P2). Better LLM-rename happens at R4 by **pre-checking the catalog before deciding** — `lookup_skills` results tell LLM what's taken.

### Steps

- [ ] **Step 1: Write the failing tests**

Create `backend/tests/test_skill_creator_trigger.py`:

```python
"""Tests for trigger_skill_creation (P-G.5 §4.6)."""

import pytest
from unittest.mock import MagicMock, AsyncMock, patch


@pytest.mark.asyncio
async def test_trigger_creates_skill_and_returns_metadata():
    """Happy path: LLM writes SKILL.md, OSS upload OK, backend register OK."""
    from orchestration.composer.skill_creator_trigger import trigger_skill_creation

    api_client = MagicMock()
    api_client.post.return_value = {
        'id': 1, 'name': 'fastapi-streaming',
        'version': '2026-05-15-001', 'tier': 'production',
    }

    fake_creator = MagicMock()
    # Mock creator.create_bundle to write a fake bundle dir we control.
    import tempfile, os
    workdir = tempfile.mkdtemp()
    bundle_dir = os.path.join(workdir, 'fastapi-streaming')
    os.makedirs(bundle_dir, exist_ok=True)
    with open(os.path.join(bundle_dir, 'SKILL.md'), 'w') as f:
        f.write('# Fake SKILL.md\n')
    fake_creator.create_bundle.return_value = bundle_dir

    with patch(
        'orchestration.composer.skill_creator_trigger._upload_to_oss'
    ) as mock_upload:
        mock_upload.return_value = (
            'skills/fastapi-streaming/2026-05-15-001.tar.gz',  # oss_key
            'a' * 64,  # sha256
        )
        results = await trigger_skill_creation(
            api_client=api_client,
            specs=[
                {
                    'name': 'fastapi-streaming',
                    'reason': 'Need SSE',
                    'requested_by_agent': 'backend-1',
                },
            ],
            creator=fake_creator,
            workdir_factory=lambda: workdir,
        )

    assert len(results['created']) == 1
    assert results['created'][0]['name'] == 'fastapi-streaming'
    assert results['failed'] == []
    api_client.post.assert_called_once()


@pytest.mark.asyncio
async def test_trigger_skips_on_409_duplicate():
    """P-G.5 §Task 7 note: on 409, skip + record failure (LLM-rename was at R4)."""
    from orchestration.composer.skill_creator_trigger import trigger_skill_creation

    api_client = MagicMock()
    # Simulate 409 conflict on POST /skills/.
    from httpx import HTTPStatusError, Response, Request
    fake_req = Request('POST', 'http://x/api/v1/skills/')
    err_resp = Response(409, json={'name': ['already exists']}, request=fake_req)
    api_client.post.side_effect = HTTPStatusError(
        'conflict', request=fake_req, response=err_resp,
    )

    fake_creator = MagicMock()
    import tempfile, os
    workdir = tempfile.mkdtemp()
    bundle_dir = os.path.join(workdir, 'name-clash')
    os.makedirs(bundle_dir, exist_ok=True)
    with open(os.path.join(bundle_dir, 'SKILL.md'), 'w') as f:
        f.write('# x')
    fake_creator.create_bundle.return_value = bundle_dir

    with patch(
        'orchestration.composer.skill_creator_trigger._upload_to_oss'
    ) as mock_upload:
        mock_upload.return_value = ('skills/name-clash/v1.tar.gz', 'a' * 64)
        results = await trigger_skill_creation(
            api_client=api_client,
            specs=[{'name': 'name-clash', 'reason': '...', 'requested_by_agent': 'a'}],
            creator=fake_creator,
            workdir_factory=lambda: workdir,
        )

    assert results['created'] == []
    assert len(results['failed']) == 1
    assert results['failed'][0]['name'] == 'name-clash'
    assert '409' in results['failed'][0]['reason'] or 'exists' in results['failed'][0]['reason']


@pytest.mark.asyncio
async def test_trigger_skips_on_oss_failure():
    """P2: creator/upload failure → skip + record."""
    from orchestration.composer.skill_creator_trigger import trigger_skill_creation

    api_client = MagicMock()
    fake_creator = MagicMock()
    fake_creator.create_bundle.side_effect = RuntimeError('LLM unavailable')

    results = await trigger_skill_creation(
        api_client=api_client,
        specs=[{'name': 'sk-1', 'reason': '...', 'requested_by_agent': 'a'}],
        creator=fake_creator,
        workdir_factory=lambda: '/tmp/x',
    )
    assert results['created'] == []
    assert len(results['failed']) == 1
    assert 'LLM unavailable' in results['failed'][0]['reason']


@pytest.mark.asyncio
async def test_trigger_dedups_same_name_specs():
    """P3: two agents requesting the same skill share one creator call."""
    from orchestration.composer.skill_creator_trigger import trigger_skill_creation

    api_client = MagicMock()
    api_client.post.return_value = {
        'id': 1, 'name': 'shared', 'version': '2026-05-15-001',
        'tier': 'production',
    }

    fake_creator = MagicMock()
    import tempfile, os
    workdir = tempfile.mkdtemp()
    bundle_dir = os.path.join(workdir, 'shared')
    os.makedirs(bundle_dir, exist_ok=True)
    with open(os.path.join(bundle_dir, 'SKILL.md'), 'w') as f:
        f.write('# x')
    fake_creator.create_bundle.return_value = bundle_dir

    with patch(
        'orchestration.composer.skill_creator_trigger._upload_to_oss'
    ) as mock_upload:
        mock_upload.return_value = ('skills/shared/v1.tar.gz', 'a' * 64)
        results = await trigger_skill_creation(
            api_client=api_client,
            specs=[
                {'name': 'shared', 'reason': 'r1', 'requested_by_agent': 'a1'},
                {'name': 'shared', 'reason': 'r2', 'requested_by_agent': 'a2'},
            ],
            creator=fake_creator,
            workdir_factory=lambda: workdir,
        )

    # Only one bundle was created.
    assert fake_creator.create_bundle.call_count == 1
    assert len(results['created']) == 1
    assert results['created'][0]['name'] == 'shared'
    # Both requesting agents recorded.
    assert set(results['created'][0]['requested_by_agents']) == {'a1', 'a2'}
```

(`pytest-asyncio` should already be installed; if not, add to dev deps. Test file uses `@pytest.mark.asyncio`.)

- [ ] **Step 2: Run failing tests**

```bash
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/test_skill_creator_trigger.py -v
```

Expected: FAIL — module not found.

- [ ] **Step 3: Implement the trigger helper**

Create `backend/orchestration/composer/skill_creator_trigger.py`:

```python
"""Trigger in-container skill creation + register via HTTP (P-G.5).

Called by Phase B.2-skills inside ECI container after R4 completes,
when `source: create` skills need to be auto-generated. Wraps the
existing P-G.2 skillscreator pipeline (which writes the bundle) +
the new POST /api/v1/skills/ endpoint (which registers the release).

This module deliberately does NOT import any Django ORM — it runs in
the ECI container and talks to backend over HTTP via the api_client.
"""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
from collections import defaultdict
from typing import Any, Callable

logger = logging.getLogger(__name__)


def _upload_to_oss(bundle_dir: str, name: str, version: str) -> tuple[str, str]:
    """Pack a bundle dir and upload to OSS; return (oss_key, sha256).

    Reuses the existing pack_skill_bundle helper from skill_registry.
    OSS upload is implemented via OSS SDK if available, else falls
    back to raising NotImplementedError (caller will record failure).
    """
    from orchestration.composer.skill_registry import pack_skill_bundle
    blob, sha = pack_skill_bundle(bundle_dir)
    oss_key = f'skills/{name}/{version}.tar.gz'
    # The actual OSS PUT call lives in skill_registry.upload_skill_bundle
    # for the backend Django side. For ECI we need a parallel path.
    # If skill_registry.upload_skill_bundle is import-safe in ECI
    # (no ORM transitives), use it. Otherwise implement a slim
    # SDK call here.
    from orchestration.composer.skill_registry import upload_skill_bundle
    upload_skill_bundle(blob=blob, oss_key=oss_key)
    return oss_key, sha


async def trigger_skill_creation(
    *,
    api_client,
    specs: list[dict],
    creator: Any | None = None,
    workdir_factory: Callable[[], str] | None = None,
) -> dict:
    """Create and register each skill spec, dedup by name (P3).

    Args:
        api_client:
            Sync HiveCoreAPIClient (we wrap into thread to keep this async).
        specs:
            List of {name, reason, requested_by_agent}.
        creator:
            SkillsCreator instance. If None, builds production default
            using current LLM credentials.
        workdir_factory:
            Returns a writable dir per spec; default uses
            tempfile.mkdtemp(). Tests inject a controlled dir.

    Returns:
        ``{'created': [{name, version, requested_by_agents}, ...],
            'failed': [{name, reason}, ...]}``
    """
    if not specs:
        return {'created': [], 'failed': []}

    # P3: dedup by name, merge requested_by_agent into a list.
    by_name: dict[str, dict] = {}
    for spec in specs:
        name = spec['name']
        if name not in by_name:
            by_name[name] = {
                'name': name,
                'reason': spec.get('reason', ''),
                'requested_by_agents': [spec.get('requested_by_agent', '?')],
            }
        else:
            by_name[name]['requested_by_agents'].append(
                spec.get('requested_by_agent', '?'),
            )

    if creator is None:
        # Build a real SkillsCreator. The exact constructor depends on
        # how P-G.2 built it. This is best-effort — failure here lands
        # in `failed` for every skill.
        try:
            from orchestration.composer.skill_creator.creator import (
                SkillsCreator,
            )
            creator = SkillsCreator()  # uses ambient LLM config
        except Exception as exc:
            logger.exception('[skill-creator] failed to build SkillsCreator')
            return {
                'created': [],
                'failed': [
                    {'name': n, 'reason': f'creator-init: {exc!r}',
                     'requested_by_agents': v['requested_by_agents']}
                    for n, v in by_name.items()
                ],
            }

    if workdir_factory is None:
        workdir_factory = lambda: tempfile.mkdtemp(prefix='skill-creator-')

    created: list[dict] = []
    failed: list[dict] = []
    version = _make_version_string()

    for name, info in by_name.items():
        workdir = workdir_factory()
        try:
            # 1. Build SKILL.md + supporting files. We don't import
            # CreatorMetadata at module-load — only here, so a failed
            # import per-spec doesn't tank everything else.
            from orchestration.composer.skill_creator.creator import (
                CreatorMetadata, Material,
            )
            metadata = CreatorMetadata(
                name=name,
                description_hint=info['reason'],
                hivecore_type='knowledge',
                hivecore_tier='workshop',
                intended_templates=[],  # universal
            )
            # Material list is empty — reason text alone drives generation.
            materials: list[Material] = [
                Material(filename='requirements.md', content=info['reason']),
            ]
            # creator.create_bundle is sync — wrap in thread.
            bundle_dir = await asyncio.to_thread(
                creator.create_bundle,
                materials=materials,
                metadata=metadata,
                output_root=workdir,
            )
            # 2. Pack + upload + return (oss_key, sha256).
            oss_key, sha256 = await asyncio.to_thread(
                _upload_to_oss, bundle_dir, name, version,
            )
            # 3. Register via backend HTTP.
            register_payload = {
                'name': name,
                'version': version,
                'oss_key': oss_key,
                'sha256': sha256,
                'hivecore_type': 'knowledge',
                'hivecore_tier': 'workshop',
                'description_short': info['reason'][:500],
                'for_templates': [],
            }
            try:
                resp = await asyncio.to_thread(
                    api_client.post, '/api/v1/skills/', register_payload,
                )
                created.append({
                    'name': resp['name'],
                    'version': resp['version'],
                    'requested_by_agents': info['requested_by_agents'],
                })
                logger.info(
                    '[skill-creator] created %s@%s for %s',
                    name, version, info['requested_by_agents'],
                )
            except Exception as register_exc:
                # 409 (duplicate) handled the same as any other failure
                # at this point — see Task 7 note in plan.
                logger.warning(
                    '[skill-creator] register failed for %s: %r',
                    name, register_exc,
                )
                failed.append({
                    'name': name,
                    'reason': f'register: {register_exc!r}',
                    'requested_by_agents': info['requested_by_agents'],
                })
        except Exception as creator_exc:
            logger.exception('[skill-creator] failed for %s', name)
            failed.append({
                'name': name,
                'reason': f'create: {creator_exc!r}',
                'requested_by_agents': info['requested_by_agents'],
            })

    return {'created': created, 'failed': failed}


def _make_version_string() -> str:
    """YYYY-MM-DD-NNN — Plan §D1 versioning convention."""
    import datetime
    today = datetime.date.today().strftime('%Y-%m-%d')
    # NNN: ms-level uniqueness within a single second is unlikely here.
    import time
    return f'{today}-{int(time.time()) % 1000:03d}'
```

- [ ] **Step 4: Verify the existing skill_registry has `upload_skill_bundle`**

```bash
grep -n "def upload_skill_bundle\b" /Users/prayer/yiju/yisui-staging/backend/orchestration/composer/skill_registry.py
```

Expected: function found (P-G.2 should have shipped this). If not, you'll need to add it — implementing the OSS PUT call. Look at how `register_skill_release` does it (P-G.2 should have created the upload primitive).

**If `upload_skill_bundle` doesn't exist** — abort this task and report as BLOCKED so we can dispatch a sub-task to add it first. Don't reinvent OSS upload logic.

- [ ] **Step 5: Run trigger tests**

```bash
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/test_skill_creator_trigger.py -v
```

Expected: All 4 tests PASS.

- [ ] **Step 6: Commit**

```bash
git add orchestration/composer/skill_creator_trigger.py tests/test_skill_creator_trigger.py
git commit -m "feat(orchestration): trigger_skill_creation helper for P-G.5 create branch"
```

---

## Task 8: Orchestrator — Phase B.2-skills two-branch aggregation

**Files:**
- Modify: `backend/orchestration/container_orchestrator.py:9619+` (the current Phase B.2-skills block from Phase A Task 7 / P-G.5 hotfix `307eb654`)
- Create: `backend/tests/test_phase_b2_two_branch.py`

**Why:** Wire the new R4 `repos[].skills` output through:
- catalog source → existing build_proposal flow (unchanged)
- create source → new trigger_skill_creation
- aggregated final_skills includes both approved-catalog AND created-skills

### Steps

- [ ] **Step 1: Write the failing test**

Create `backend/tests/test_phase_b2_two_branch.py`:

```python
"""Integration test for Phase B.2-skills double-branch aggregation (P-G.5)."""

import pytest
from unittest.mock import MagicMock, AsyncMock, patch


def _make_plan(repos_skills_per_agent):
    """Make a dict that looks like the orchestrator's `consensus_plans`."""
    plans = {}
    for agent_id, repos in repos_skills_per_agent.items():
        plans[agent_id] = {
            'subtasks': [
                {'id': 'st-1', 'description': 'x',
                 'parent_requirements': [], 'files': []},
            ],
            'estimated_files': [],
            'repos': repos,
        }
    return plans


def test_aggregate_repos_skills_splits_by_source():
    """P-G.5 §4.4: aggregator separates catalog vs create skills across agents."""
    from orchestration.container_orchestrator import _split_skill_sources

    plans = _make_plan({
        'backend-1': [
            {'name': 'backend', 'skills': [
                {'name': 'django-orm-basics', 'source': 'catalog',
                 'reason': 'query'},
                {'name': 'fastapi-streaming', 'source': 'create',
                 'reason': 'SSE needed'},
            ]},
        ],
        'frontend-1': [
            {'name': 'frontend', 'skills': [
                {'name': 'django-orm-basics', 'source': 'catalog'},  # shared
                {'name': 'redis-pubsub-helpers', 'source': 'create',
                 'reason': 'multi-channel pubsub'},
            ]},
        ],
    })

    catalog_by_agent, create_specs = _split_skill_sources(plans)

    # catalog: per-agent dict (used by build_proposal)
    assert set(catalog_by_agent['backend-1']) == {'django-orm-basics'}
    assert set(catalog_by_agent['frontend-1']) == {'django-orm-basics'}

    # create: list of {name, reason, requested_by_agent}
    create_names = {s['name'] for s in create_specs}
    assert create_names == {'fastapi-streaming', 'redis-pubsub-helpers'}


def test_split_handles_no_repos_field():
    """An R4 plan that didn't fill repos[].skills shouldn't crash."""
    from orchestration.container_orchestrator import _split_skill_sources

    plans = {'a': {'subtasks': [{}], 'estimated_files': []}}  # no repos key
    catalog, create = _split_skill_sources(plans)
    assert catalog == {} and create == []


def test_split_drops_invalid_source():
    """Unknown `source` value is logged and skipped (not crash)."""
    from orchestration.container_orchestrator import _split_skill_sources

    plans = _make_plan({
        'a': [
            {'name': 'r1', 'skills': [
                {'name': 'mystery-skill', 'source': '????'},
            ]},
        ],
    })
    catalog, create = _split_skill_sources(plans)
    assert catalog == {} and create == []
```

- [ ] **Step 2: Run failing tests**

```bash
DJANGO_SETTINGS_MODULE=backend.settings_test pytest tests/test_phase_b2_two_branch.py -v
```

Expected: FAIL — `_split_skill_sources` not defined.

- [ ] **Step 3: Add `_split_skill_sources` helper**

In `backend/orchestration/container_orchestrator.py`, top-level (above `class ContainerOrchestrator`):

```python
def _split_skill_sources(plans: dict) -> tuple[dict[str, list[str]], list[dict]]:
    """Split R4 repos[].skills into (catalog_by_agent, create_specs).

    Args:
        plans:
            Map of agent_id → submit_plan dict (R4 output).

    Returns:
        Tuple of:
          - catalog_by_agent: dict[agent_id, list[skill_name]] for the
            catalog branch. Same shape as build_proposal expects.
          - create_specs: list of {name, reason, requested_by_agent} for
            trigger_skill_creation. Same agent may be listed multiple
            times if it asked for multiple create-skills, but dedup by
            name is the trigger's responsibility (P3).
    """
    catalog_by_agent: dict[str, list[str]] = {}
    create_specs: list[dict] = []
    for agent_id, plan in (plans or {}).items():
        for repo in plan.get('repos', []) or []:
            for skill in repo.get('skills', []) or []:
                name = skill.get('name')
                source = skill.get('source')
                if not name or not source:
                    continue
                if source == 'catalog':
                    catalog_by_agent.setdefault(agent_id, []).append(name)
                elif source == 'create':
                    create_specs.append({
                        'name': name,
                        'reason': skill.get('reason', ''),
                        'requested_by_agent': agent_id,
                    })
                else:
                    logger.warning(
                        '[P-G.5] unknown skill source %r on %s/%s, skipping',
                        source, agent_id, name,
                    )
    return catalog_by_agent, create_specs
```

- [ ] **Step 4: Rewrite Phase B.2-skills block**

Locate the current Phase B.2-skills block (line ~9619, the `if self._sidecar_mode and agent_configs:` block from Phase A.1 hotfix `307eb654`). Replace its skill-source aggregation logic. The new flow:

```python
        # --- Phase B.2-skills (P-G.5): two-branch processing ---
        if self._sidecar_mode and agent_configs:
            from orchestration.composer.skill_proposal_builder import build_proposal
            from orchestration.composer.skill_creator_trigger import trigger_skill_creation

            # Split R4 output by source.
            catalog_by_agent, create_specs = _split_skill_sources(consensus_plans)
            logger.info(
                '[P-G.5] R4 skill sources: %d agents asked catalog, '
                '%d create specs',
                len(catalog_by_agent), len(create_specs),
            )

            # === create branch (no user approval; runs first or in parallel) ===
            create_result = {'created': [], 'failed': []}
            if create_specs:
                try:
                    create_result = await trigger_skill_creation(
                        api_client=self.api_client,
                        specs=create_specs,
                    )
                    logger.info(
                        '[P-G.5] create result: %d created, %d failed',
                        len(create_result['created']),
                        len(create_result['failed']),
                    )
                except Exception:
                    logger.exception('[P-G.5] trigger_skill_creation crashed')

            # Names that successfully landed in catalog (newly created).
            newly_created_names = [c['name'] for c in create_result['created']]

            # === catalog branch (existing Phase A flow + adds created skills) ===
            partitioned = build_proposal(
                api_client=self.api_client,
                project_id=int(self.project_id) if self.project_id else None,
                suggested_by_agent=catalog_by_agent,
            )
            if partitioned['unknown']:
                logger.warning(
                    '[P-G.5] catalog branch had unknown skill names: %s',
                    partitioned['unknown'],
                )

            # Pause-gate (Phase A): wait for user approval if any proposed.
            decision = await _asyncio.to_thread(
                _wait_for_skill_approval,
                api_client=self.api_client,
                round_id=self.execution_round_id,
                round_seq=self._round_seq,
                proposed_skills=partitioned['to_propose'],
                auto_install=partitioned['auto_install'] + newly_created_names,
                auto_created_skills=[                  # P-G.5: read-only display
                    {'name': c['name'],
                     'requested_by_agents': c['requested_by_agents']}
                    for c in create_result['created']
                ],
                poll_interval_sec=10.0,
                timeout_sec=24 * 3600,
            )
            self._approved_skills = decision['final_skills']
            self._rejected_skills_for_round = decision['rejected_skills']
            self._created_skills_for_round = newly_created_names
            self._failed_create_skills_for_round = create_result['failed']
            logger.info(
                '[P-G.5] decision: via=%s final=%s rejected=%s '
                'created=%s failed_create=%s',
                decision['decided_via'],
                decision['final_skills'],
                decision['rejected_skills'],
                newly_created_names,
                [f['name'] for f in create_result['failed']],
            )

            # Install (all approved + all created) to each agent's home.
            if self._approved_skills:
                from orchestration.agent_home_preparer import prepare_agent_home
                for _cfg in agent_configs:
                    _aid = _cfg.get('agent_id')
                    if not _aid:
                        continue
                    try:
                        _report = prepare_agent_home(
                            agent_id=_aid,
                            home_root=self._agent_home_dir(_aid),
                            baked_paths=[],
                            dynamic_skills=list(self._approved_skills),
                        )
                        self._skill_install_reports[_aid] = (
                            _merge_skill_install_reports(
                                self._skill_install_reports.get(_aid),
                                _report,
                            )
                        )
                    except Exception:
                        logger.exception(
                            '[%s] P-G.5 install failed', _aid,
                        )
```

Notes:
- `auto_created_skills` arg passed to `_wait_for_skill_approval` is new — that helper has to accept and forward it (next step in this task).
- Init attrs `_created_skills_for_round`, `_failed_create_skills_for_round` added to `__init__` (next step too).

- [ ] **Step 5: Update `_wait_for_skill_approval` to accept `auto_created_skills`**

Locate `_wait_for_skill_approval` (top-level, ~line 3298+). Add `auto_created_skills: list[dict] | None = None` kwarg and include it in the POST body:

```python
def _wait_for_skill_approval(
    *,
    api_client,
    round_id,
    round_seq: int,
    proposed_skills: list[dict],
    auto_install: list[str],
    auto_created_skills: list[dict] | None = None,  # P-G.5
    poll_interval_sec: float = 10.0,
    timeout_sec: float = 24 * 3600,
) -> dict:
    """[existing docstring — append:]
    
    P-G.5: auto_created_skills are read-only metadata about skills the
    orchestrator auto-created via skillscreator during this round. They
    go into the SkillProposal payload for UI display; user cannot reject
    them (already created).
    """
    auto_created_skills = auto_created_skills or []
    if not proposed_skills:
        # If only created skills exist (and no catalog proposals), we
        # still want to record them — POST a "noop proposal" with the
        # auto_created_skills payload but no user approval needed.
        if auto_created_skills:
            try:
                api_client.post(
                    f'/api/v1/rounds/{round_id}/skill-proposals/',
                    {
                        'round_seq': round_seq,
                        'proposed_skills': [],
                        'auto_created_skills': auto_created_skills,
                    },
                )
            except Exception:
                logger.warning(
                    '[P-G.5] noop proposal POST for auto_created failed',
                )
        return {
            'final_skills': list(auto_install),
            'rejected_skills': [],
            'decided_via': 'auto_approved_empty',
            'proposal_id': None,
        }

    # ... existing POST body construction, just add auto_created_skills ...
    create_path = f'/api/v1/rounds/{round_id}/skill-proposals/'
    body = {
        'round_seq': round_seq,
        'proposed_skills': proposed_skills,
        'auto_created_skills': auto_created_skills,  # P-G.5
    }
    created = api_client.post(create_path, body)
    # ... rest of the function unchanged ...
```

- [ ] **Step 6: Add init attrs**

In `ContainerOrchestrator.__init__`, add adjacent to `_approved_skills`:

```python
        self._approved_skills: list[str] = []
        self._rejected_skills_for_round: list[str] = []
        self._created_skills_for_round: list[str] = []         # P-G.5
        self._failed_create_skills_for_round: list[dict] = []  # P-G.5
        self._round_seq: int = 0
```

- [ ] **Step 7: Update `_build_skill_install_report` (Phase A Task 7 file:~8462)**

Add to the returned dict:

```python
        report = {
            'by_agent': by_agent,
            'missing_skills_union': sorted(missing_union),
            'failed_skills_union': sorted(failed_union),
            'approved_skills': list(getattr(self, '_approved_skills', []) or []),
            'rejected_skills': list(getattr(self, '_rejected_skills_for_round', []) or []),
            # P-G.5 additions:
            'created_skills': list(getattr(self, '_created_skills_for_round', []) or []),
            'failed_create_skills': [
                {'name': f['name'], 'reason': f.get('reason', '')}
                for f in (getattr(self, '_failed_create_skills_for_round', []) or [])
            ],
        }
```

- [ ] **Step 8: Run integration tests**

```bash
DJANGO_SETTINGS_MODULE=backend.settings_test pytest \
    tests/test_phase_b2_two_branch.py \
    tests/test_skill_proposal_pause_gate.py \
    tests/composer/test_round_missing_skills_report.py \
    -v
```

Expected: All PASS. `test_round_missing_skills_report.py::test_build_report_empty` may need updating (its dict equality changes because we added 2 keys); make the same fix Phase A Task 7 needed — add the new keys to the expected dict.

- [ ] **Step 9: Commit**

```bash
git add orchestration/container_orchestrator.py tests/test_phase_b2_two_branch.py
# also any test_round_missing_skills_report.py update
git add tests/composer/test_round_missing_skills_report.py
git commit -m "feat(orchestration): Phase B.2-skills two-branch (P-G.5 §4.4)"
```

---

## Task 9: Bundle build + deploy + bootstrap test catalog

**Files:**
- (No new code; deployment + verification only)

**Why:** Push new ECI orchestrator bundle so the R4 multi-tool LLM loop, the create-branch trigger, and the registration endpoint are all reachable end-to-end on staging.

### Steps

- [ ] **Step 1: Run full skill test suite + smoke imports**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
DJANGO_SETTINGS_MODULE=backend.settings_test pytest \
    tests/test_skill_proposal_builder.py \
    tests/test_skill_proposal_pause_gate.py \
    tests/test_lookup_skills_tool.py \
    tests/test_skill_creator_trigger.py \
    tests/test_phase_b2_two_branch.py \
    tests/test_notifications.py \
    tests/test_skill_proposal_api.py \
    tests/test_skill_catalog_api.py \
    tests/test_skill_creator_api.py \
    tests/test_skill_grants_api.py \
    tests/test_skill_proposal_model.py \
    tests/test_skill_release_model.py \
    tests/test_submit_plan_schema.py \
    tests/test_consensus_tool_schema.py -v 2>&1 | tail -10
```

Expected: ~60+ passing (Phase A's 52 + new P-G.5 tests).

- [ ] **Step 2: Push beta to origin**

```bash
git push origin beta
```

- [ ] **Step 3: Deploy backend (Django + Celery)**

```bash
ssh aliyun-staging "cd /opt/hivecore-backend && git pull origin beta 2>&1 | tail -5 && /opt/miniconda3/envs/venv-uv/bin/python manage.py migrate --noinput 2>&1 | tail -5 && sudo systemctl restart hivecore-backend hivecore-celery hivecore-celery-chat hivecore-celery-exec 2>&1 | tail -3 && systemctl is-active hivecore-backend hivecore-celery hivecore-celery-chat hivecore-celery-exec"
```

Expected: migration 0023 applied; 4 services active.

- [ ] **Step 4: Build + promote new bundle**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
bash deploy/orchestrator/push_code_staging.sh --tier beta --promote
```

Expected: new bundle vBeta-<sha> uploaded + promoted to beta-current. Then promote to production tier as well so non-pinned rounds use it:

```bash
ssh aliyun-staging "cd /opt/hivecore-backend && /opt/miniconda3/envs/venv-uv/bin/python manage.py shell -c \"
from execution.models import BundleRelease
new_b = BundleRelease.objects.filter(tier='beta', is_current=True).first()
if new_b:
    new_b.promote('production')
    print(f'promoted: now prod-current = {BundleRelease.objects.get(tier=\\\"production\\\", is_current=True).version}')
\""
```

- [ ] **Step 5: Bootstrap a non-platform skill for end-to-end test**

```bash
ssh aliyun-staging "cd /opt/hivecore-backend && /opt/miniconda3/envs/venv-uv/bin/python manage.py shell -c \"
from django.contrib.auth import get_user_model
from execution.models import SkillRelease
U = get_user_model()
author = U.objects.get(username='phone_15312909181')
rel, created = SkillRelease.objects.get_or_create(
    name='python-rest-best-practices',
    version='2026-05-15-001',
    defaults={
        'oss_key': 'skills/python-rest-best-practices/2026-05-15-001.tar.gz',
        'hivecore_type': SkillRelease.HivecoreType.KNOWLEDGE,
        'tier': SkillRelease.Tier.BETA, 'is_current': True,
        'author_user': author, 'royalty_percent': 10,
        'description_short': 'Best practices for Python REST APIs with DRF.',
    },
)
print('non-platform bootstrap:', rel.name, 'is_platform=', rel.author_user_id is None and rel.created_by_tenant_id is None)
\""
```

- [ ] **Step 6: Trigger a test round via Django shell (or UI walk)**

(Either backend trigger or UI: choose backend for speed.)

```bash
ssh aliyun-staging "cd /opt/hivecore-backend && /opt/miniconda3/envs/venv-uv/bin/python manage.py shell -c \"
from execution.models import ExecutionRound, BundleRelease
from tenants.models import TenantUser
from django.contrib.auth import get_user_model
from api.models import Project, Conversation
U = get_user_model()
u = U.objects.get(username='phone_15312909181')
tenant = TenantUser.objects.get(user=u).tenant
conv = Conversation.objects.filter(created_by=u, project__isnull=False).order_by('-id').first()
bundle = BundleRelease.objects.get(tier='beta', is_current=True)
er = ExecutionRound.objects.create(
    project=conv.project, tenant=tenant,
    requirement_text='Build a Django REST API listing Project rows; needs FastAPI-style async pattern docs.',
    bundle_version=bundle.version,
)
print(f'round={er.id} bundle={bundle.version}')
from orchestration.tasks import execute_project_a2a
t = execute_project_a2a.apply_async(args=[str(er.id)], queue='staging-execution')
print(f'task={t.id}')
\""
```

- [ ] **Step 7: Verify after 3-5 min**

Find the ECI container id:
```bash
ssh aliyun-staging "cd /opt/hivecore-backend && /opt/miniconda3/envs/venv-uv/bin/python manage.py shell -c \"
from execution.models import ExecutionRound, SkillProposal
er = ExecutionRound.objects.latest('created_at')
print(f'round={er.id} status={er.status} container={er.ecs_context.get(\\\"container_group_id\\\")}')
print(f'SkillProposals: {SkillProposal.objects.filter(round=er).count()}')
for sp in SkillProposal.objects.filter(round=er):
    print(f'  sp={sp.id} status={sp.status} proposed={[s.get(\\\"name\\\") for s in sp.proposed_skills]} auto_created={[s.get(\\\"name\\\") for s in sp.auto_created_skills]}')
\""
```

Then read container logs:
```bash
aliyun eci DescribeContainerLog --RegionId cn-hangzhou --ContainerGroupId <container-id> --ContainerName orchestrator --Tail 200 2>&1 | grep -E 'lookup_skills|trigger_skill_creation|P-G.5|proposal decision' | tail -30
```

Expected indicators of success:
- `lookup_skills` tool was called by R4 LLM (we'll see calls to `_run_lookup_skills` in logs)
- `[P-G.5] R4 skill sources: N agents asked catalog, M create specs`
- If create_specs > 0: `[P-G.5] create result: X created, Y failed`
- `[P-G.5] decision: via=...` shows the final aggregated state
- SkillProposal row created (if catalog branch had non-platform/non-granted skills)

- [ ] **Step 8: Document the bundle version + verification result in the runbook**

Append to `backend/docs/superpowers/runbooks/skills-on-demand-rollout.md`:

```markdown
## P-G.5 (Phase A.2) landed YYYY-MM-DD

**Bundle**: vBeta-<sha> promoted to staging beta+production tier.
**Migrations**: `execution.0023_skillproposal_auto_created`.

**Verified end-to-end on staging:**
- R4 LLM `lookup_skills` tool invocation seen in container logs
- `repos[].skills` schema accepted by LLM (no fallback retries)
- create branch trigger ran (or didn't, if R4 chose all catalog)
- SkillProposal row contains `auto_created_skills` field

**Known issues**: <fill in if any>
```

- [ ] **Step 9: Commit runbook update**

```bash
git add docs/superpowers/runbooks/skills-on-demand-rollout.md
git commit -m "docs(runbook): P-G.5 Phase A.2 landed on staging"
```

---

## End-of-plan Verification Checklist

After all 9 tasks complete:

- [ ] Full skill-suite tests passing locally: 60+ tests
- [ ] `pre-commit run --all-files` passes (or `python -m py_compile` on touched files)
- [ ] `git log --oneline beta..HEAD` shows 9 commits matching task structure
- [ ] Bundle promoted on staging RDS (`tier=beta`, `tier=production`, both `is_current=True`)
- [ ] At least one staging round contains a SkillProposal with non-null `auto_created_skills` OR `proposed_skills` reflecting the new R4 → catalog/create flow
- [ ] ECI container logs show `lookup_skills` tool calls and `[P-G.5]` markers

If any item fails, **do not promote beta → aliyun**. Fix in beta first.

---

## Self-Review Notes

**Spec coverage (against `docs/superpowers/specs/2026-05-15-skills-on-demand-pg5-discovery-and-autocreate.md`):**

| Spec section | Plan task |
|---|---|
| §2.1 R4 owns skills decision | Task 4 (rewrite submit_plan), Task 5 (drop _consensus_tool field) |
| §2.2 Two-branch B.2-skills | Task 8 |
| §2.3 LLM tool-based catalog discovery | Task 6 |
| §2.4 platform-author auto-create | Task 1 (POST endpoint sets author=None), Task 7 (trigger doesn't pass author) |
| §4.1 submit_plan schema rewrite | Task 4 |
| §4.2 lookup_skills tool + LLM loop | Task 6 |
| §4.3 catalog search param | Task 2 |
| §4.4 B.2-skills two-branch | Task 8 |
| §4.5 auto_created_skills field | Task 3 |
| §4.6 trigger_skill_creation wrapper | Task 7 |
| §4.7 R2 _consensus_tool prune | Task 5 |
| §5 P1 LLM rename on 409 | Task 1 (409 with reason) — Task 7 note explains LLM-rename happens at R4 not here |
| §5 P2 creator fail → skip | Task 7 (failed bucket); Task 8 (records to round_result) |
| §5 P3 dedup same-name | Task 7 |
| §5 P4 lookup max 50 | Task 6 (`_run_lookup_skills` caps at 50) |
| §5 P5 LLM loop max 10 | Task 6 (MAX_ITERATIONS = 10) |
| §5 P6 next-round visibility | Implicit: lookup queries hit live catalog, which only updates *after* this round's create branch posts; so within-round LLM can't see what it just created. Verified by §2.2 timing (Phase B.2-skills runs after R4 ends). |
| §5 P7 delete suggested_skills | Task 4 |
| §8 e2e validation | Task 9 |

No spec section is uncovered.

**Type / name consistency:**
- `_run_lookup_skills` used in Task 6 (def) and Task 6 (call site within `_call_agent_plan_tool`) — consistent.
- `_split_skill_sources` defined in Task 8, called in Task 8 — consistent.
- `trigger_skill_creation` returns `{created: [...], failed: [...]}` — Task 7 def matches Task 8 usage.
- `auto_created_skills` field name consistent across model (Task 3), serializer (Task 3), API tests (Task 3), `_wait_for_skill_approval` arg (Task 8), Phase B.2 wiring (Task 8).
- `_created_skills_for_round` and `_failed_create_skills_for_round` attrs defined in `__init__` (Task 8 Step 6) and used in `_build_skill_install_report` (Task 8 Step 7).

**Placeholder scan:** No "TBD", no "implement later", no "similar to Task N". All code blocks are concrete (test fixtures, route registrations, dict literals).

**Risk acknowledgments embedded inline:**
- Task 1 Step 5 caveat about Django URL routing order
- Task 7 Step 4 explicit BLOCKED instruction if `upload_skill_bundle` doesn't exist
- Task 7 Step 1 P1 note: 409 in trigger is rare because LLM rename happens at R4
- Task 8 Step 8 note about existing test that needs dict-equality update
