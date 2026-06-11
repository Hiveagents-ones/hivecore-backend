# Skills-on-Demand P-G.4 Phase A — User-Consent Loop Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the backend half of the skills-on-demand consent loop — orchestrator collects R4 agent skill suggestions, builds a `SkillProposal`, pauses for user approval (24h timeout), and installs only the user-approved subset before sidecars start. Same-project skills are auto-reused; platform skills auto-approve.

**Architecture:** New `SkillProposal` (per-round) + `ProjectSkillGrant` (per-project re-use ledger) ORM tables. New REST endpoints under `/api/v1/skills/` and `/api/v1/rounds/<id>/skill-proposals/`. `submit_plan` R4 tool gains `suggested_skills` field. Orchestrator gains a `_build_skill_proposal` helper and a pause-and-wait gate between consensus finalisation and Phase B.2-skills install. SSE events + Web Push subscription endpoint (frontend integration later, not in scope); SMS notification is a stub. Existing Phase B.2-skills install path is re-used — only the *source* of dynamic skills changes from `consensus.repos[].skills` to `proposal.final_skills`.

**Tech Stack:** Django 4.x · DRF · PostgreSQL · Celery · Centrifugo (SSE) · `pywebpush` (Web Push, VAPID) · tarfile · Tencent Cloud SMS SDK (stub-only)

**Related design doc:** `docs/superpowers/specs/2026-05-14-skills-on-demand-pg4-consent-loop-design.md` (P1–P7 decisions locked 2026-05-14).

**Branch:** `beta` (this is the staging workspace — do **not** push to `aliyun`).

---

## File Structure

### New files

| Path | Responsibility |
|---|---|
| `backend/execution/migrations/0021_skillrelease_author_cost.py` | Schema: SkillRelease + author / royalty / cost / desc_short |
| `backend/execution/migrations/0022_skillproposal_projectgrant.py` | Schema: SkillProposal, ProjectSkillGrant, PushSubscription |
| `backend/api/views/skills.py` | `SkillCatalogViewSet` — read-only list of tenant-visible skills |
| `backend/api/views/skill_proposals.py` | `SkillProposalViewSet` — create / list / decide |
| `backend/api/serializers/skill_catalog.py` | Serializer for SkillRelease |
| `backend/api/serializers/skill_proposal.py` | Serializers for SkillProposal create/read/decide |
| `backend/api/views/push_subscriptions.py` | `PushSubscriptionViewSet` — frontend webpush subscribe |
| `backend/observability/notifications.py` | Unified `notify_proposal_ready()` (SSE + push + sms stub) |
| `backend/observability/sms_tencent_stub.py` | Tencent Cloud SMS placeholder (`_send_sms` logs only, TODO) |
| `backend/orchestration/composer/skill_proposal_builder.py` | `_build_skill_proposal()` helper used by orchestrator |
| `backend/scripts/e2e_skills_on_demand_pg4_staging.py` | End-to-end verification script for staging |
| `backend/tests/test_skill_proposal_model.py` | Unit tests for new models |
| `backend/tests/test_skill_proposal_api.py` | API tests for catalog + proposal endpoints |
| `backend/tests/test_skill_proposal_builder.py` | Builder helper unit tests |
| `backend/tests/test_skill_proposal_pause_gate.py` | Orchestrator pause-gate behaviour tests |

### Modified files

| Path | Change |
|---|---|
| `backend/execution/models.py` | Add 4 fields to `SkillRelease`; add `SkillProposal`, `ProjectSkillGrant`, `PushSubscription` model classes |
| `backend/api/urls.py` | Register 3 new viewsets + nested proposal route |
| `backend/orchestration/container_orchestrator.py:13121-13175` | Add `suggested_skills` to `submit_plan` tool schema |
| `backend/orchestration/container_orchestrator.py:9332-9376` | Pause-and-wait gate + read `self._approved_skills` instead of `_flatten_consensus_skills()` |
| `backend/orchestration/container_orchestrator.py` (~consensus end) | Wire `_build_skill_proposal` → POST → poll → store `_approved_skills` |
| `backend/observability/centrifugo.py` | No changes — used as-is |
| `backend/.env.staging` | Add `TENCENT_SMS_SECRET_ID`, `TENCENT_SMS_SECRET_KEY`, `TENCENT_SMS_APP_ID`, `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY`, `VAPID_CONTACT_EMAIL` (all may be blank in Phase A) |
| `backend/pyproject.toml` | Add `pywebpush` to dependencies |

### Out of scope (Phase B / later)

- Frontend approval modal UI (user is not on frontend duty)
- Sidecar `_agent-requests/` write protocol (Phase B)
- `_execute_fix_round` delta proposal (Phase B)
- Actual Tencent SMS API wiring (only stub function shape ships in A)
- VAPID frontend subscription flow (only backend endpoint ships in A)

---

## Conventions

- All new code follows `_underscore` private-naming inside `hivecore_core` (per CLAUDE.md); under `api/views/` and `execution/models.py` use public PascalCase (matching existing patterns in those modules).
- All new Python imports are top-level **inside `__init__.py`** but **lazy** when introducing 3rd-party libs (`pywebpush`) — per CLAUDE.md `[MUST] Lazy Loading`.
- Tests use `pytest` (the project's pre-existing harness, see `backend/tests/`).
- Commits follow Conventional Commits: `feat(scope): subject` — kept under 72 chars; **no** `Co-Authored-By` lines.
- All commits target the `beta` branch only (this workspace's branch invariant).
- Before any commit, run `pre-commit run --all-files` and fix any failures.

---

## Task 1: Extend SkillRelease with author / royalty / cost / short-description fields

**Files:**
- Modify: `backend/execution/models.py:1205-1351` (`class SkillRelease`)
- Create: `backend/execution/migrations/0021_skillrelease_author_cost.py`
- Modify: `backend/tests/test_skill_release_model.py`

**Why:** P1 decision — author royalty is required for P-G.4 economics; `est_cost_cny` reserves a slot for the cost model (defer concrete pricing). `description_short` constrains what goes into the Claude Code `init` payload's skills list — 50 skills × free-form description can otherwise blow context budget.

### Steps

- [ ] **Step 1: Write the failing test**

Append to `backend/tests/test_skill_release_model.py`:

```python
import pytest
from decimal import Decimal
from django.contrib.auth import get_user_model
from execution.models import SkillRelease

User = get_user_model()


@pytest.mark.django_db
def test_skillrelease_has_author_royalty_cost_desc_short_fields():
    """P-G.4 Task 1: schema columns exist with documented defaults."""
    author = User.objects.create_user(
        username='royalty-author',
        email='royalty@example.com',
        password='pw',
    )
    rel = SkillRelease.objects.create(
        name='royalty-skill',
        version='2026-05-14-001',
        oss_key='skills/royalty-skill/2026-05-14-001.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.WORKFLOW,
        author_user_id=author,
        royalty_percent=Decimal('15.5'),
        est_cost_cny=Decimal('0.0200'),
        description_short='Short summary for init payload (≤500 chars).',
    )
    assert rel.author_user_id_id == author.id
    assert rel.royalty_percent == Decimal('15.5')
    assert rel.est_cost_cny == Decimal('0.0200')
    assert rel.description_short == 'Short summary for init payload (≤500 chars).'


@pytest.mark.django_db
def test_skillrelease_platform_defaults_for_new_fields():
    rel = SkillRelease.objects.create(
        name='platform-skill',
        version='2026-05-14-001',
        oss_key='skills/platform-skill/2026-05-14-001.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
    )
    assert rel.author_user_id is None
    assert rel.royalty_percent == Decimal('0')
    assert rel.est_cost_cny is None
    assert rel.description_short == ''
```

- [ ] **Step 2: Run test to verify it fails**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
pytest tests/test_skill_release_model.py::test_skillrelease_has_author_royalty_cost_desc_short_fields -v
```

Expected: FAIL with `TypeError: SkillRelease() got unexpected keyword arguments` (or similar — fields don't exist yet).

- [ ] **Step 3: Add fields to SkillRelease model**

In `backend/execution/models.py`, inside `class SkillRelease`, insert after line 1307 (`created_by_tenant`):

```python
    author_user_id = models.ForeignKey(
        'authentication.User',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='authored_skill_releases',
        help_text='User who authored this skill (royalty recipient). '
                  'NULL = platform-provided skill (no royalty).',
    )
    royalty_percent = models.DecimalField(
        max_digits=5, decimal_places=2,
        default=0,
        help_text='Author royalty percentage on each install or per-use '
                  'charge. 0..100. Combined with billing engine — billing '
                  'logic itself is out of P-G.4 scope.',
    )
    est_cost_cny = models.DecimalField(
        max_digits=10, decimal_places=4,
        null=True, blank=True,
        help_text='Estimated cost in CNY for one install/use. NULL = '
                  'undisclosed (frontend renders "成本待定"). The actual '
                  'cost model (per-install vs per-use) is deferred '
                  'beyond P-G.4 MVP.',
    )
    description_short = models.CharField(
        max_length=500, blank=True, default='',
        help_text='≤500-char summary shown in the proposal UI and '
                  'included in Claude Code init payload. Use this '
                  'instead of `description` for UI-facing text — keeps '
                  'sidecar init token cost bounded.',
    )
```

> Note: The FK string `'authentication.User'` follows the project's existing User model location. If the actual app label differs, adjust to match (verify via `git grep "class User" backend/authentication/`).

- [ ] **Step 4: Generate the migration**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
python manage.py makemigrations execution --name skillrelease_author_cost
```

Expected output: `Migrations for 'execution': execution/migrations/0021_skillrelease_author_cost.py`.

Inspect the file to ensure it contains 4 `AddField` operations for `author_user_id`, `royalty_percent`, `est_cost_cny`, `description_short`. If the auto-generated name differs from `0021_skillrelease_author_cost`, rename the file accordingly.

- [ ] **Step 5: Run migration locally and re-run the test**

```bash
python manage.py migrate execution
pytest tests/test_skill_release_model.py -v
```

Expected: All 2 new tests PASS, plus all pre-existing tests still PASS.

- [ ] **Step 6: Commit**

```bash
git add execution/models.py execution/migrations/0021_skillrelease_author_cost.py tests/test_skill_release_model.py
git commit -m "feat(execution): add SkillRelease author/royalty/cost/desc_short"
```

---

## Task 2: Add SkillProposal, ProjectSkillGrant, PushSubscription models

**Files:**
- Modify: `backend/execution/models.py` (append after `SkillRelease`)
- Create: `backend/execution/migrations/0022_skillproposal_projectgrant.py`
- Create: `backend/tests/test_skill_proposal_model.py`

**Why:** Core data plane for the consent loop. `SkillProposal` is one row per orchestrator-submitted proposal (P5: history timeline, `round_seq` distinguishes initial vs fix-round-N). `ProjectSkillGrant` is the same-project re-use ledger (P6). `PushSubscription` holds VAPID-keyed browser endpoints for Web Push (P4).

### Steps

- [ ] **Step 1: Write the failing tests**

Create `backend/tests/test_skill_proposal_model.py`:

```python
import pytest
from decimal import Decimal
from django.contrib.auth import get_user_model
from execution.models import (
    ExecutionRound, SkillProposal, ProjectSkillGrant, PushSubscription,
    SkillRelease,
)
from api.models import Project
from tenants.models import Tenant

User = get_user_model()


@pytest.fixture
def setup_tenant_project_round(db):
    tenant = Tenant.objects.create(name='t1')
    user = User.objects.create_user(
        username='u1', email='u1@x.com', password='pw', tenant=tenant,
    )
    project = Project.objects.create(name='p1', tenant=tenant, owner=user)
    er = ExecutionRound.objects.create(
        project=project, tenant=tenant, prompt='do the thing',
    )
    return tenant, user, project, er


@pytest.mark.django_db
def test_skill_proposal_create_pending(setup_tenant_project_round):
    _, _, _, er = setup_tenant_project_round
    sp = SkillProposal.objects.create(
        round=er,
        round_seq=0,
        proposed_skills=[
            {'name': 'django-orm-basics', 'est_cost_cny': '0.02',
             'requested_by_agents': ['backend-1']},
        ],
    )
    assert sp.status == SkillProposal.Status.PENDING
    assert sp.round_seq == 0
    assert sp.final_skills is None  # set by decide()
    assert sp.decided_at is None


@pytest.mark.django_db
def test_skill_proposal_decide_approves_with_final_skills(setup_tenant_project_round):
    _, user, _, er = setup_tenant_project_round
    sp = SkillProposal.objects.create(round=er, round_seq=0, proposed_skills=[])
    sp.decide(final_skills=['skill-a', 'skill-b'], decided_by=user)
    sp.refresh_from_db()
    assert sp.status == SkillProposal.Status.APPROVED
    assert sp.final_skills == ['skill-a', 'skill-b']
    assert sp.decided_by_id == user.id
    assert sp.decided_at is not None


@pytest.mark.django_db
def test_skill_proposal_decide_empty_list_is_rejected(setup_tenant_project_round):
    _, user, _, er = setup_tenant_project_round
    sp = SkillProposal.objects.create(round=er, round_seq=0, proposed_skills=[])
    sp.decide(final_skills=[], decided_by=user)
    sp.refresh_from_db()
    assert sp.status == SkillProposal.Status.REJECTED
    assert sp.final_skills == []


@pytest.mark.django_db
def test_project_skill_grant_unique_per_project_skill(setup_tenant_project_round):
    _, _, project, er = setup_tenant_project_round
    sp = SkillProposal.objects.create(round=er, round_seq=0, proposed_skills=[])
    ProjectSkillGrant.objects.create(
        project=project, skill_name='django-orm-basics', granted_by_proposal=sp,
    )
    # Same (project, skill_name) cannot be duplicated.
    with pytest.raises(Exception):
        ProjectSkillGrant.objects.create(
            project=project, skill_name='django-orm-basics', granted_by_proposal=sp,
        )


@pytest.mark.django_db
def test_push_subscription_create(setup_tenant_project_round):
    _, user, _, _ = setup_tenant_project_round
    ps = PushSubscription.objects.create(
        user=user,
        endpoint='https://fcm.googleapis.com/fcm/send/abc',
        p256dh_key='BEy...',
        auth_key='auth...',
    )
    assert ps.user_id == user.id
    assert ps.endpoint.startswith('https://')
```

- [ ] **Step 2: Run the tests to verify they fail**

```bash
pytest tests/test_skill_proposal_model.py -v
```

Expected: FAIL with `ImportError: cannot import name 'SkillProposal'`.

- [ ] **Step 3: Add the 3 models**

Append to `backend/execution/models.py` (after `SkillRelease.promote`):

```python
class SkillProposal(models.Model):
    """A skill-install proposal awaiting user decision (P-G.4).

    One row per orchestrator-submitted proposal within an ExecutionRound.
    ``round_seq`` distinguishes the initial-round proposal (0) from
    fix-round-N proposals (1, 2, ...). History is preserved (P5 — design
    doc 2026-05-14).

    Decision is captured in ``final_skills`` (the canonical authoritative
    list — P7 decision):
      * NULL → still pending
      * [] (empty list) → user rejected; round soft-fails with baked baseline
      * non-empty → user approved (possibly with edits); install this list

    The ``status`` enum is derived from ``final_skills`` + ``decided_at``
    on every ``decide()`` call. Do not write status directly.
    """

    class Status(models.TextChoices):
        PENDING = 'pending', 'Pending user decision'
        APPROVED = 'approved', 'User approved'
        REJECTED = 'rejected', 'User rejected'
        AUTO_REJECTED = 'auto_rejected', 'Auto-rejected (24h timeout)'
        AUTO_APPROVED = 'auto_approved', 'Auto-approved (all platform skills)'

    round = models.ForeignKey(
        'execution.ExecutionRound',
        on_delete=models.CASCADE,
        related_name='skill_proposals',
    )
    round_seq = models.PositiveSmallIntegerField(
        default=0,
        help_text='0 = initial-round proposal; 1, 2, ... = fix-round-N. '
                  'Unique within (round, round_seq).',
    )
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.PENDING,
        db_index=True,
    )
    proposed_skills = models.JSONField(
        default=list,
        help_text='List of {name, est_cost_cny, requested_by_agents[]} '
                  'submitted by orchestrator (platform skills excluded — '
                  'those are auto-installed without proposal).',
    )
    final_skills = models.JSONField(
        null=True, blank=True,
        help_text='Authoritative list of skill names the user wishes to '
                  'install. NULL = pending. [] = rejected. Non-empty = '
                  'approved (may differ from proposed_skills if user '
                  'edited).',
    )
    requested_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(
        'authentication.User',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='decided_skill_proposals',
    )

    class Meta:
        ordering = ['round_id', 'round_seq']
        unique_together = [('round', 'round_seq')]
        indexes = [
            models.Index(
                fields=['round', 'status'], name='sp_round_status_idx',
            ),
        ]

    def __str__(self):
        return f'SkillProposal(round={self.round_id}, seq={self.round_seq}, status={self.status})'

    def decide(self, final_skills, decided_by=None, auto=False):
        """Apply a user decision (or auto-decision).

        Args:
            final_skills (`list[str] | None`):
                Final authoritative skill-name list. Empty list means
                reject. ``None`` is invalid here (use directly on the
                ORM if you really need to clear).
            decided_by (`User | None`):
                The user who decided. NULL when ``auto=True``.
            auto (`bool`):
                Whether this is an auto-decision (timeout or platform-only
                auto-approve). Picks the appropriate AUTO_* status.
        """
        from django.utils import timezone
        if final_skills is None:
            raise ValueError('final_skills must be a list, not None')
        self.final_skills = list(final_skills)
        self.decided_at = timezone.now()
        self.decided_by = decided_by
        if not final_skills:
            self.status = (
                self.Status.AUTO_REJECTED if auto else self.Status.REJECTED
            )
        else:
            self.status = (
                self.Status.AUTO_APPROVED if auto else self.Status.APPROVED
            )
        self.save(update_fields=[
            'final_skills', 'decided_at', 'decided_by', 'status',
        ])


class ProjectSkillGrant(models.Model):
    """Per-project ledger of approved skills (P-G.4 P6 — same-project reuse).

    Once a user approves a skill in any ExecutionRound under a Project, the
    skill is automatically pre-approved for subsequent ExecutionRounds in
    the same Project. New Projects do NOT inherit grants.

    Granted by skill *name* (not version) — re-publishing a skill under
    the same name keeps the grant.
    """

    project = models.ForeignKey(
        'api.Project',
        on_delete=models.CASCADE,
        related_name='skill_grants',
    )
    skill_name = models.CharField(max_length=128, db_index=True)
    granted_at = models.DateTimeField(auto_now_add=True)
    granted_by_proposal = models.ForeignKey(
        'execution.SkillProposal',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='grants_created',
    )

    class Meta:
        unique_together = [('project', 'skill_name')]
        indexes = [
            models.Index(
                fields=['project', 'skill_name'], name='psg_proj_name_idx',
            ),
        ]

    def __str__(self):
        return f'ProjectSkillGrant({self.project_id}, {self.skill_name})'


class PushSubscription(models.Model):
    """Browser Web Push subscription (P-G.4 P4).

    Created by the frontend after the user accepts ``Notification.requestPermission()``
    and obtains a PushManager subscription. Backend uses ``pywebpush`` +
    VAPID keys to deliver "skill proposal ready" notifications.
    """

    user = models.ForeignKey(
        'authentication.User',
        on_delete=models.CASCADE,
        related_name='push_subscriptions',
    )
    endpoint = models.URLField(max_length=512, unique=True)
    p256dh_key = models.CharField(max_length=128)
    auth_key = models.CharField(max_length=64)
    user_agent = models.CharField(max_length=256, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=['user'], name='pushsub_user_idx'),
        ]
```

- [ ] **Step 4: Generate the migration**

```bash
python manage.py makemigrations execution --name skillproposal_projectgrant
```

Expected: `Migrations for 'execution': execution/migrations/0022_skillproposal_projectgrant.py`. Rename if the auto-name differs. Inspect for 3 `CreateModel` ops and the unique_together / index definitions.

- [ ] **Step 5: Run migration + tests**

```bash
python manage.py migrate execution
pytest tests/test_skill_proposal_model.py -v
```

Expected: All 5 tests PASS.

- [ ] **Step 6: Commit**

```bash
git add execution/models.py execution/migrations/0022_skillproposal_projectgrant.py tests/test_skill_proposal_model.py
git commit -m "feat(execution): add SkillProposal, ProjectSkillGrant, PushSubscription models"
```

---

## Task 3: Skill catalog API (`GET /api/v1/skills/`)

**Files:**
- Create: `backend/api/serializers/skill_catalog.py`
- Create: `backend/api/views/skills.py`
- Modify: `backend/api/urls.py` (register viewset)
- Create: `backend/tests/test_skill_catalog_api.py`

**Why:** Frontend needs the full list of skills the tenant may pick from (P7: replace can choose any skill, not just proposed ones). Read-only — publishing is governed by `register_skill_release` already.

### Steps

- [ ] **Step 1: Write the failing test**

Create `backend/tests/test_skill_catalog_api.py`:

```python
import pytest
from decimal import Decimal
from rest_framework.test import APIClient
from django.contrib.auth import get_user_model
from execution.models import SkillRelease
from tenants.models import Tenant

User = get_user_model()


@pytest.fixture
def two_tenants_with_skills(db):
    t1 = Tenant.objects.create(name='t1')
    t2 = Tenant.objects.create(name='t2')
    u1 = User.objects.create_user(
        username='u1', email='u1@x.com', password='pw', tenant=t1,
    )
    # Platform skill (no tenant) — visible to all.
    SkillRelease.objects.create(
        name='platform-skill', version='2026-05-14-001',
        oss_key='skills/platform-skill/2026-05-14-001.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        tier=SkillRelease.Tier.PRODUCTION, is_current=True,
        description_short='Platform-provided.',
        est_cost_cny=Decimal('0.0100'),
    )
    # Tenant-1 authored skill — only t1 sees.
    SkillRelease.objects.create(
        name='t1-private-skill', version='2026-05-14-001',
        oss_key='skills/t1-private-skill/2026-05-14-001.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.WORKFLOW,
        tier=SkillRelease.Tier.BETA, is_current=True,
        created_by_tenant=t1,
        description_short='Tenant 1 private.',
    )
    # Tenant-2 authored skill — t1 does NOT see.
    SkillRelease.objects.create(
        name='t2-private-skill', version='2026-05-14-001',
        oss_key='skills/t2-private-skill/2026-05-14-001.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.WORKFLOW,
        tier=SkillRelease.Tier.BETA, is_current=True,
        created_by_tenant=t2,
        description_short='Tenant 2 private.',
    )
    return t1, t2, u1


@pytest.mark.django_db
def test_catalog_returns_platform_plus_own_tenant_only(two_tenants_with_skills):
    _, _, u1 = two_tenants_with_skills
    client = APIClient()
    client.force_authenticate(user=u1)
    resp = client.get('/api/v1/skills/')
    assert resp.status_code == 200
    names = {item['name'] for item in resp.json()['results']}
    assert names == {'platform-skill', 't1-private-skill'}


@pytest.mark.django_db
def test_catalog_only_returns_current_versions(two_tenants_with_skills):
    _, _, u1 = two_tenants_with_skills
    # Add a non-current version of platform-skill.
    SkillRelease.objects.create(
        name='platform-skill', version='2026-04-01-old',
        oss_key='skills/platform-skill/2026-04-01-old.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        tier=SkillRelease.Tier.PRODUCTION, is_current=False,
    )
    client = APIClient()
    client.force_authenticate(user=u1)
    resp = client.get('/api/v1/skills/')
    assert resp.status_code == 200
    versions = {item['version'] for item in resp.json()['results']}
    assert versions == {'2026-05-14-001'}  # only the current one


@pytest.mark.django_db
def test_catalog_unauthenticated_rejected():
    resp = APIClient().get('/api/v1/skills/')
    assert resp.status_code in (401, 403)
```

- [ ] **Step 2: Run the test to verify it fails**

```bash
pytest tests/test_skill_catalog_api.py -v
```

Expected: FAIL with 404 (endpoint doesn't exist yet).

- [ ] **Step 3: Create the serializer**

Create `backend/api/serializers/skill_catalog.py`:

```python
from rest_framework import serializers
from execution.models import SkillRelease


class SkillCatalogSerializer(serializers.ModelSerializer):
    """Read-only serializer for the skill catalog endpoint.

    Exposes only fields safe + useful for the proposal UI. Hides OSS
    keys, sha256, and other operational fields.
    """

    is_platform = serializers.SerializerMethodField()

    class Meta:
        model = SkillRelease
        fields = [
            'id', 'name', 'version', 'tier',
            'hivecore_type', 'hivecore_tier',
            'description_short', 'est_cost_cny',
            'for_templates', 'is_platform',
        ]
        read_only_fields = fields

    def get_is_platform(self, obj):
        return obj.author_user_id_id is None and obj.created_by_tenant_id is None
```

- [ ] **Step 4: Create the viewset**

Create `backend/api/views/skills.py`:

```python
from rest_framework import viewsets, permissions
from rest_framework.pagination import PageNumberPagination
from django.db.models import Q

from execution.models import SkillRelease
from api.serializers.skill_catalog import SkillCatalogSerializer


class SkillCatalogPagination(PageNumberPagination):
    page_size = 100
    page_size_query_param = 'page_size'
    max_page_size = 500


class SkillCatalogViewSet(viewsets.ReadOnlyModelViewSet):
    """Read-only catalog of skills the current tenant may install.

    Returns the union of:
      * platform skills (`created_by_tenant IS NULL`)
      * skills authored by the user's tenant
    filtered to ``is_current=True`` and ``tier != retired``.
    """

    serializer_class = SkillCatalogSerializer
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = SkillCatalogPagination

    def get_queryset(self):
        user = self.request.user
        tenant = getattr(user, 'tenant', None)
        qs = SkillRelease.objects.filter(
            is_current=True,
        ).exclude(tier=SkillRelease.Tier.RETIRED)
        if tenant is not None:
            qs = qs.filter(
                Q(created_by_tenant__isnull=True) |
                Q(created_by_tenant=tenant),
            )
        else:
            qs = qs.filter(created_by_tenant__isnull=True)
        return qs.order_by('name')
```

- [ ] **Step 5: Register the route**

In `backend/api/urls.py`, add to the imports block (line 10-33):

```python
from .views.skills import SkillCatalogViewSet
```

And add to the router registrations (after line 69, `NotificationViewSet`):

```python
router.register(r"skills", SkillCatalogViewSet, basename="skill-catalog")
```

- [ ] **Step 6: Run the tests**

```bash
pytest tests/test_skill_catalog_api.py -v
```

Expected: All 3 tests PASS.

- [ ] **Step 7: Commit**

```bash
git add api/views/skills.py api/serializers/skill_catalog.py api/urls.py tests/test_skill_catalog_api.py
git commit -m "feat(api): add skill catalog endpoint with tenant filtering"
```

---

## Task 4: SkillProposal API (create / list / decide)

**Files:**
- Create: `backend/api/serializers/skill_proposal.py`
- Create: `backend/api/views/skill_proposals.py`
- Modify: `backend/api/urls.py`
- Create: `backend/tests/test_skill_proposal_api.py`

**Why:** The decision-plane endpoints. Orchestrator POSTs to create; user GETs to display; user POSTs to `/decide/` to set `final_skills`. Grants are written automatically on approve (P6).

### Steps

- [ ] **Step 1: Write the failing tests**

Create `backend/tests/test_skill_proposal_api.py`:

```python
import pytest
from rest_framework.test import APIClient
from django.contrib.auth import get_user_model
from execution.models import (
    ExecutionRound, SkillProposal, ProjectSkillGrant,
)
from api.models import Project
from tenants.models import Tenant

User = get_user_model()


@pytest.fixture
def fixture(db):
    t = Tenant.objects.create(name='t')
    u = User.objects.create_user(
        username='u', email='u@x.com', password='pw', tenant=t,
    )
    p = Project.objects.create(name='p', tenant=t, owner=u)
    er = ExecutionRound.objects.create(
        project=p, tenant=t, prompt='do it',
    )
    return t, u, p, er


@pytest.mark.django_db
def test_create_proposal(fixture):
    _, u, _, er = fixture
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.post(
        f'/api/v1/rounds/{er.id}/skill-proposals/',
        {
            'round_seq': 0,
            'proposed_skills': [
                {'name': 'django-orm-basics', 'est_cost_cny': '0.02',
                 'requested_by_agents': ['backend-1']},
            ],
        },
        format='json',
    )
    assert resp.status_code == 201, resp.content
    body = resp.json()
    assert body['status'] == 'pending'
    assert body['final_skills'] is None


@pytest.mark.django_db
def test_list_proposals_for_round(fixture):
    _, u, _, er = fixture
    SkillProposal.objects.create(round=er, round_seq=0, proposed_skills=[])
    SkillProposal.objects.create(round=er, round_seq=1, proposed_skills=[])
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.get(f'/api/v1/rounds/{er.id}/skill-proposals/')
    assert resp.status_code == 200
    seqs = [item['round_seq'] for item in resp.json()['results']]
    assert seqs == [0, 1]


@pytest.mark.django_db
def test_decide_approves_and_creates_project_grants(fixture):
    _, u, project, er = fixture
    sp = SkillProposal.objects.create(round=er, round_seq=0, proposed_skills=[])
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.post(
        f'/api/v1/rounds/{er.id}/skill-proposals/{sp.id}/decide/',
        {'final_skills': ['skill-a', 'skill-b']},
        format='json',
    )
    assert resp.status_code == 200, resp.content
    sp.refresh_from_db()
    assert sp.status == 'approved'
    assert sp.final_skills == ['skill-a', 'skill-b']
    granted = set(
        ProjectSkillGrant.objects.filter(project=project)
        .values_list('skill_name', flat=True)
    )
    assert granted == {'skill-a', 'skill-b'}


@pytest.mark.django_db
def test_decide_empty_list_rejects(fixture):
    _, u, project, er = fixture
    sp = SkillProposal.objects.create(round=er, round_seq=0, proposed_skills=[])
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.post(
        f'/api/v1/rounds/{er.id}/skill-proposals/{sp.id}/decide/',
        {'final_skills': []},
        format='json',
    )
    assert resp.status_code == 200
    sp.refresh_from_db()
    assert sp.status == 'rejected'
    assert ProjectSkillGrant.objects.filter(project=project).count() == 0


@pytest.mark.django_db
def test_decide_idempotent_only_once(fixture):
    _, u, _, er = fixture
    sp = SkillProposal.objects.create(round=er, round_seq=0, proposed_skills=[])
    client = APIClient()
    client.force_authenticate(user=u)
    client.post(
        f'/api/v1/rounds/{er.id}/skill-proposals/{sp.id}/decide/',
        {'final_skills': ['skill-a']}, format='json',
    )
    resp = client.post(
        f'/api/v1/rounds/{er.id}/skill-proposals/{sp.id}/decide/',
        {'final_skills': ['skill-b']}, format='json',
    )
    assert resp.status_code == 409  # already decided


@pytest.mark.django_db
def test_other_tenant_cannot_decide(fixture):
    t1, _, _, er = fixture
    t2 = Tenant.objects.create(name='t2')
    u2 = User.objects.create_user(
        username='u2', email='u2@x.com', password='pw', tenant=t2,
    )
    sp = SkillProposal.objects.create(round=er, round_seq=0, proposed_skills=[])
    client = APIClient()
    client.force_authenticate(user=u2)
    resp = client.post(
        f'/api/v1/rounds/{er.id}/skill-proposals/{sp.id}/decide/',
        {'final_skills': ['skill-a']}, format='json',
    )
    assert resp.status_code in (403, 404)
```

- [ ] **Step 2: Run tests to verify they fail**

```bash
pytest tests/test_skill_proposal_api.py -v
```

Expected: FAIL with 404 (endpoints not yet wired).

- [ ] **Step 3: Create the serializers**

Create `backend/api/serializers/skill_proposal.py`:

```python
from rest_framework import serializers
from execution.models import SkillProposal


class SkillProposalSerializer(serializers.ModelSerializer):
    """Read serializer for SkillProposal."""

    class Meta:
        model = SkillProposal
        fields = [
            'id', 'round', 'round_seq', 'status',
            'proposed_skills', 'final_skills',
            'requested_at', 'decided_at', 'decided_by',
        ]
        read_only_fields = [
            'id', 'status', 'final_skills',
            'requested_at', 'decided_at', 'decided_by',
        ]


class SkillProposalCreateSerializer(serializers.ModelSerializer):
    """Write serializer used only by orchestrator-side POST."""

    class Meta:
        model = SkillProposal
        fields = ['round_seq', 'proposed_skills']

    def validate_proposed_skills(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError('Must be a list.')
        for item in value:
            if not isinstance(item, dict) or 'name' not in item:
                raise serializers.ValidationError(
                    'Each item must be an object with at least "name".',
                )
        return value


class SkillProposalDecideSerializer(serializers.Serializer):
    """Decide endpoint body."""

    final_skills = serializers.ListField(
        child=serializers.CharField(max_length=128),
        allow_empty=True,
    )
```

- [ ] **Step 4: Create the viewset**

Create `backend/api/views/skill_proposals.py`:

```python
from django.db import transaction
from rest_framework import viewsets, status, permissions
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.pagination import PageNumberPagination

from execution.models import (
    ExecutionRound, SkillProposal, ProjectSkillGrant,
)
from api.serializers.skill_proposal import (
    SkillProposalSerializer,
    SkillProposalCreateSerializer,
    SkillProposalDecideSerializer,
)


class _ProposalPagination(PageNumberPagination):
    page_size = 50


class SkillProposalViewSet(viewsets.GenericViewSet):
    """CRUD + decide for ExecutionRound skill proposals.

    URL is nested under /api/v1/rounds/<round_id>/skill-proposals/.
    """

    serializer_class = SkillProposalSerializer
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = _ProposalPagination

    def _get_round_or_404(self):
        round_id = self.kwargs.get('round_id')
        user = self.request.user
        tenant = getattr(user, 'tenant', None)
        qs = ExecutionRound.objects.filter(pk=round_id)
        if tenant is not None:
            qs = qs.filter(tenant=tenant)
        er = qs.first()
        if er is None:
            from django.http import Http404
            raise Http404('round not found or not in your tenant')
        return er

    def list(self, request, round_id=None):
        er = self._get_round_or_404()
        qs = er.skill_proposals.all().order_by('round_seq')
        page = self.paginate_queryset(qs)
        return self.get_paginated_response(
            SkillProposalSerializer(page, many=True).data,
        )

    def create(self, request, round_id=None):
        er = self._get_round_or_404()
        s = SkillProposalCreateSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        sp = SkillProposal.objects.create(round=er, **s.validated_data)
        # Fire notifications now (best-effort, never block create).
        from observability.notifications import notify_proposal_ready
        try:
            notify_proposal_ready(sp)
        except Exception:
            import logging
            logging.getLogger(__name__).exception(
                'notify_proposal_ready failed for proposal=%s', sp.id,
            )
        return Response(
            SkillProposalSerializer(sp).data,
            status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=['post'], url_path='decide')
    def decide(self, request, round_id=None, pk=None):
        er = self._get_round_or_404()
        sp = er.skill_proposals.filter(pk=pk).first()
        if sp is None:
            return Response({'detail': 'not found'}, status=404)
        if sp.decided_at is not None:
            return Response(
                {'detail': 'already decided'}, status=409,
            )
        s = SkillProposalDecideSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        final_skills = s.validated_data['final_skills']
        with transaction.atomic():
            sp.decide(final_skills=final_skills, decided_by=request.user)
            if final_skills:
                project = er.project
                for name in final_skills:
                    ProjectSkillGrant.objects.get_or_create(
                        project=project,
                        skill_name=name,
                        defaults={'granted_by_proposal': sp},
                    )
        return Response(SkillProposalSerializer(sp).data, status=200)
```

- [ ] **Step 5: Register the nested route**

In `backend/api/urls.py`, after the existing router registrations (~line 70), insert:

```python
from .views.skill_proposals import SkillProposalViewSet
```

And in `urlpatterns` (~line 71), add explicit nested paths (DefaultRouter doesn't do nested resources directly; we hand-route):

```python
urlpatterns += [
    path(
        'rounds/<int:round_id>/skill-proposals/',
        SkillProposalViewSet.as_view({'get': 'list', 'post': 'create'}),
        name='round-skill-proposals',
    ),
    path(
        'rounds/<int:round_id>/skill-proposals/<int:pk>/decide/',
        SkillProposalViewSet.as_view({'post': 'decide'}),
        name='round-skill-proposal-decide',
    ),
]
```

Also stub out the notifications module so the import doesn't fail (Task 6 fleshes it out):

Create `backend/observability/notifications.py`:

```python
"""User notification fan-out (SSE + Web Push + SMS stub).

Fully wired in Task 6. This file currently only exposes the function
signature so :class:`SkillProposalViewSet.create` can import it.
"""


def notify_proposal_ready(proposal):
    """Send SSE / push / SMS notification for a new SkillProposal.

    Implemented in Task 6. Calling this no-ops gracefully for now.
    """
    return None
```

- [ ] **Step 6: Run the tests**

```bash
pytest tests/test_skill_proposal_api.py -v
```

Expected: All 6 tests PASS.

- [ ] **Step 7: Commit**

```bash
git add api/views/skill_proposals.py api/serializers/skill_proposal.py api/urls.py observability/notifications.py tests/test_skill_proposal_api.py
git commit -m "feat(api): add skill proposal endpoints with decide action"
```

---

## Task 5: Extend R4 `submit_plan` tool schema with `suggested_skills`

**Files:**
- Modify: `backend/orchestration/container_orchestrator.py:13121-13175`
- Modify: `backend/orchestration/container_orchestrator.py` (R4 LLM prompt — find via Grep)
- Create: `backend/tests/test_submit_plan_schema.py`

**Why:** Agents in R4 declare what skills they want via this tool. The Manager later aggregates these into a `SkillProposal` (Task 7). Keep the field **optional** so existing agents not aware of skills continue to work.

### Steps

- [ ] **Step 1: Write the failing test**

Create `backend/tests/test_submit_plan_schema.py`:

```python
import pytest
from unittest.mock import MagicMock, patch


@pytest.mark.django_db
def test_submit_plan_tool_schema_contains_suggested_skills():
    """The R4 submit_plan tool must expose subtasks[].suggested_skills."""
    from orchestration.container_orchestrator import ContainerOrchestrator
    # We don't need a full instance — pluck the schema literal via
    # re-importing the module and searching its source.
    import inspect, re
    src = inspect.getsource(ContainerOrchestrator)
    # The tool schema appears as a Python dict literal; check the
    # subtasks.items.properties block contains the key.
    assert "'suggested_skills'" in src or '"suggested_skills"' in src, (
        'submit_plan tool schema must include suggested_skills field'
    )


@pytest.mark.django_db
def test_submit_plan_schema_suggested_skills_is_optional():
    """suggested_skills must NOT appear in subtasks.items.required."""
    from orchestration.container_orchestrator import ContainerOrchestrator
    import inspect
    src = inspect.getsource(ContainerOrchestrator)
    # Find the subtasks items required list — should not contain
    # 'suggested_skills'. Use a regex match on the literal block.
    # This is a guardrail against accidental over-tightening.
    snippet = src[src.find('submit_plan'):src.find('submit_plan') + 4000]
    # The string '"required": ["id", "description"' marks the items.required list.
    m = snippet.find('"required": ["id", "description"')
    assert m != -1, 'expected to find submit_plan required list'
    required_block = snippet[m:m + 200]
    assert 'suggested_skills' not in required_block
```

- [ ] **Step 2: Run the tests to verify failure**

```bash
pytest tests/test_submit_plan_schema.py -v
```

Expected: FAIL on the first test — string not in source.

- [ ] **Step 3: Edit the submit_plan tool schema**

In `backend/orchestration/container_orchestrator.py`, locate the `_plan_tool` definition at line 13121-13175. Inside `subtasks.items.properties` (currently has `id`, `description`, `parent_requirements`, `files`, `depends_on`), add `suggested_skills` after `depends_on`:

```python
                                "depends_on": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "依赖的子任务 ID",
                                },
                                "suggested_skills": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": (
                                        "建议安装的 skill 名称(kebab-case),"
                                        "如 'django-orm-basics'。"
                                        "实际安装需要用户审批 — 不要假定"
                                        "提交后立即可用。可选。"
                                    ),
                                },
```

Do **not** add `suggested_skills` to the `"required"` list — it stays optional.

- [ ] **Step 4: Update the Manager / R4 prompt to mention skill suggestions**

Locate the prompt that frames `_plan_tool` for the agent LLMs. Grep for the line that says `consensus_json = json.dumps(` (around line 13184) — the prompt assembly happens shortly after. Find the f-string / template that lists what subtasks should contain. Append to the description of subtasks (model-facing text):

Search command:

```bash
grep -n "提交你的详细执行计划\|submit_plan" backend/orchestration/container_orchestrator.py | head -10
```

Locate the f-string passed to the LLM via `agent_messages` near `_plan_tool`. Append a sentence (in Chinese, matching repo style):

```
如果你的子任务需要特殊 skill 才能完成(例如 django-orm-basics、playwright-e2e、tailwind-tokens),在该子任务里填写 suggested_skills。注意:这只是建议;skills 安装需要用户审批后才可用,不要假定提交后立即生效。
```

> The exact insertion point depends on the prompt's structure. The agent doing the edit should locate the section that lists what each subtask should contain and append the sentence there. **If the prompt is built from multiple string literals or templates, choose the one that already mentions `subtasks` and `files`.**

- [ ] **Step 5: Run schema tests + sanity import**

```bash
pytest tests/test_submit_plan_schema.py -v
python -c "from orchestration.container_orchestrator import ContainerOrchestrator; print('import OK')"
```

Expected: Both tests PASS; import returns `import OK`.

- [ ] **Step 6: Commit**

```bash
git add orchestration/container_orchestrator.py tests/test_submit_plan_schema.py
git commit -m "feat(orchestration): add optional suggested_skills to submit_plan tool"
```

---

## Task 6: Notification fan-out — SSE + Web Push subscription endpoint + SMS stub

**Files:**
- Modify: `backend/observability/notifications.py` (flesh out)
- Create: `backend/observability/sms_tencent_stub.py`
- Create: `backend/api/views/push_subscriptions.py`
- Modify: `backend/api/urls.py`
- Modify: `backend/pyproject.toml` (add `pywebpush`)
- Modify: `backend/.env.staging` (VAPID + SMS env vars)
- Create: `backend/tests/test_notifications.py`

**Why:** P4 — when a proposal is created, notify the user. Backend ships:
- SSE event publish (uses existing Centrifugo client)
- Web Push subscription CRUD endpoint (so frontend can register)
- Push sender (uses `pywebpush` with VAPID)
- SMS stub function (logs only, TODO marker)

Frontend Service Worker wiring is **out of scope** (frontend team's job).

### Steps

- [ ] **Step 1: Write the failing tests**

Create `backend/tests/test_notifications.py`:

```python
import pytest
from unittest.mock import patch, MagicMock
from django.contrib.auth import get_user_model
from execution.models import (
    ExecutionRound, SkillProposal, PushSubscription,
)
from api.models import Project
from tenants.models import Tenant

User = get_user_model()


@pytest.fixture
def fixture(db):
    t = Tenant.objects.create(name='t')
    u = User.objects.create_user(
        username='u', email='u@x.com', password='pw', tenant=t,
    )
    p = Project.objects.create(name='p', tenant=t, owner=u)
    er = ExecutionRound.objects.create(project=p, tenant=t, prompt='do it')
    sp = SkillProposal.objects.create(round=er, round_seq=0, proposed_skills=[])
    return u, sp


@pytest.mark.django_db
def test_notify_publishes_sse_event(fixture):
    _, sp = fixture
    with patch(
        'observability.notifications.get_centrifugo_client',
    ) as mock_get_client:
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        from observability.notifications import notify_proposal_ready
        notify_proposal_ready(sp)
        mock_client.publish.assert_called_once()
        channel, payload = mock_client.publish.call_args.args
        assert f'execution:round-{sp.round_id}' in channel
        assert payload['event'] == 'skill_proposal_ready'
        assert payload['proposal_id'] == sp.id


@pytest.mark.django_db
def test_notify_sends_webpush_to_subscribed_users(fixture):
    user, sp = fixture
    PushSubscription.objects.create(
        user=user,
        endpoint='https://fcm.googleapis.com/fcm/send/abc',
        p256dh_key='BEy...', auth_key='auth...',
    )
    with patch(
        'observability.notifications._send_webpush',
    ) as mock_push:
        from observability.notifications import notify_proposal_ready
        notify_proposal_ready(sp)
        assert mock_push.call_count == 1
        # First positional arg is the PushSubscription.
        sub_arg = mock_push.call_args.args[0]
        assert sub_arg.user_id == user.id


@pytest.mark.django_db
def test_sms_stub_logs_and_returns_none(fixture):
    user, _ = fixture
    from observability.sms_tencent_stub import _send_sms
    result = _send_sms(
        phone='+8613800000000',
        message='测试短信',
    )
    # Stub returns a structured response.
    assert result == {'status': 'stub', 'sent': False}
```

- [ ] **Step 2: Run tests to verify failure**

```bash
pytest tests/test_notifications.py -v
```

Expected: FAIL — functions don't exist / wrong shape yet.

- [ ] **Step 3: Add `pywebpush` dependency**

Edit `backend/pyproject.toml` and add `"pywebpush"` to the dependencies list (alphabetical with the others). Then install in the active env:

```bash
cd /Users/prayer/yiju/yisui-staging/backend
pip install pywebpush
```

- [ ] **Step 4: Implement the SMS stub**

Create `backend/observability/sms_tencent_stub.py`:

```python
"""Tencent Cloud SMS — stub for P-G.4 Phase A.

The full Tencent Cloud SDK integration is TODO. This stub logs the
intent and returns a structured "stub" response so callers can be
written end-to-end and switched on later by replacing the body of
:func:`_send_sms`.
"""

import logging

logger = logging.getLogger(__name__)


def _send_sms(phone: str, message: str) -> dict:
    """Stub: pretend to send an SMS via Tencent Cloud SMS.

    Args:
        phone (`str`):
            E.164 phone number, e.g. "+8613800000000".
        message (`str`):
            UTF-8 message body (Tencent template params are resolved
            upstream once the real impl lands).

    Returns:
        `dict`:
            ``{"status": "stub", "sent": False}`` — always.

    TODO(P-G.4-followup):
        Wire to ``tencentcloud-sdk-python-sms`` once a template ID is
        registered. Read ``TENCENT_SMS_SECRET_ID`` /
        ``TENCENT_SMS_SECRET_KEY`` / ``TENCENT_SMS_APP_ID`` /
        ``TENCENT_SMS_TEMPLATE_ID`` from settings.
    """
    logger.info(
        '[sms-stub] would send to %s: %r', phone, message[:200],
    )
    return {'status': 'stub', 'sent': False}
```

- [ ] **Step 5: Implement the push subscription viewset**

Create `backend/api/views/push_subscriptions.py`:

```python
from rest_framework import viewsets, permissions, status
from rest_framework.response import Response
from rest_framework import serializers

from execution.models import PushSubscription


class _PushSubscriptionSerializer(serializers.ModelSerializer):
    class Meta:
        model = PushSubscription
        fields = ['id', 'endpoint', 'p256dh_key', 'auth_key', 'user_agent']
        read_only_fields = ['id']


class PushSubscriptionViewSet(viewsets.ModelViewSet):
    """Manage the current user's Web Push subscriptions.

    Frontend obtains a ``PushSubscription`` object via the browser's
    ``serviceWorkerRegistration.pushManager.subscribe()`` call, then
    POSTs ``{endpoint, keys: {p256dh, auth}}`` here. Backend uses these
    rows to fan out skill-proposal notifications.
    """

    serializer_class = _PushSubscriptionSerializer
    permission_classes = [permissions.IsAuthenticated]
    lookup_field = 'id'

    def get_queryset(self):
        return PushSubscription.objects.filter(user=self.request.user)

    def perform_create(self, serializer):
        # Endpoint is globally unique — collapse duplicates from the
        # same browser into one row.
        existing = PushSubscription.objects.filter(
            endpoint=serializer.validated_data['endpoint'],
        ).first()
        if existing is not None:
            existing.user = self.request.user
            existing.p256dh_key = serializer.validated_data['p256dh_key']
            existing.auth_key = serializer.validated_data['auth_key']
            existing.user_agent = serializer.validated_data.get(
                'user_agent', '',
            )
            existing.save()
            serializer.instance = existing
        else:
            serializer.save(user=self.request.user)
```

Register in `backend/api/urls.py`:

```python
from .views.push_subscriptions import PushSubscriptionViewSet
# ...
router.register(
    r"push-subscriptions", PushSubscriptionViewSet, basename="push-subscription",
)
```

- [ ] **Step 6: Implement the unified notify function**

Replace `backend/observability/notifications.py` contents with:

```python
"""Skill-proposal notification fan-out.

Called by :class:`api.views.skill_proposals.SkillProposalViewSet.create`
after a new ``SkillProposal`` is persisted. Performs three best-effort
side-effects in order — each failure is logged but does NOT propagate:

1. Centrifugo SSE publish to ``execution:round-<round_id>`` channel
2. Web Push to every ``PushSubscription`` owned by the round's owner
3. SMS via the Tencent stub (currently a no-op TODO)
"""

import logging

from execution.models import PushSubscription
from observability.centrifugo import get_centrifugo_client, make_channel
from observability.sms_tencent_stub import _send_sms

logger = logging.getLogger(__name__)


def _send_webpush(sub: PushSubscription, payload: dict) -> None:
    """Deliver ``payload`` via Web Push. Lazy-import pywebpush."""
    from django.conf import settings
    import json as _json
    try:
        from pywebpush import webpush, WebPushException  # noqa: F401
    except ImportError:
        logger.warning('[push] pywebpush not installed; skipping')
        return

    vapid_priv = getattr(settings, 'VAPID_PRIVATE_KEY', '') or ''
    vapid_contact = getattr(settings, 'VAPID_CONTACT_EMAIL', '') or ''
    if not vapid_priv:
        logger.warning('[push] VAPID_PRIVATE_KEY not set; skipping')
        return
    try:
        from pywebpush import webpush
        webpush(
            subscription_info={
                'endpoint': sub.endpoint,
                'keys': {
                    'p256dh': sub.p256dh_key,
                    'auth': sub.auth_key,
                },
            },
            data=_json.dumps(payload),
            vapid_private_key=vapid_priv,
            vapid_claims={'sub': f'mailto:{vapid_contact}'} if vapid_contact else None,
        )
    except Exception:
        logger.exception('[push] failed for sub=%s', sub.id)


def _owner_of_round(round_obj):
    """Pick the user to notify for a given ExecutionRound."""
    project = getattr(round_obj, 'project', None)
    return getattr(project, 'owner', None) if project else None


def notify_proposal_ready(proposal) -> None:
    """Fan-out a 'new proposal' notification across SSE / push / SMS."""
    round_obj = proposal.round
    payload = {
        'event': 'skill_proposal_ready',
        'proposal_id': proposal.id,
        'round_id': round_obj.id,
        'round_seq': proposal.round_seq,
        'proposed_count': len(proposal.proposed_skills or []),
    }

    # 1. SSE
    try:
        client = get_centrifugo_client()
        if client is not None:
            client.publish(
                make_channel('execution', f'round-{round_obj.id}'),
                payload,
            )
    except Exception:
        logger.exception('[notify] SSE publish failed for proposal=%s', proposal.id)

    # 2. Web Push (to round-owner's subscriptions)
    owner = _owner_of_round(round_obj)
    if owner is not None:
        for sub in PushSubscription.objects.filter(user=owner):
            _send_webpush(sub, payload)

    # 3. SMS stub
    if owner is not None:
        phone = getattr(owner, 'phone', '') or ''
        if phone:
            _send_sms(
                phone=phone,
                message=(
                    f'HiveCore: 项目 {round_obj.project_id} '
                    f'第 {proposal.round_seq} 轮有 {len(proposal.proposed_skills or [])} '
                    f'个 skill 待审批 (24h 内有效)。'
                ),
            )
```

- [ ] **Step 7: Wire env-var stubs**

Edit `backend/.env.staging` to add (any blank values are fine for Phase A):

```bash
# --- VAPID keys for Web Push (P-G.4) ---
# Generate with: vapid --gen
VAPID_PUBLIC_KEY=
VAPID_PRIVATE_KEY=
VAPID_CONTACT_EMAIL=ops@yisuitec.com

# --- Tencent Cloud SMS (P-G.4 stub; full impl deferred) ---
TENCENT_SMS_SECRET_ID=
TENCENT_SMS_SECRET_KEY=
TENCENT_SMS_APP_ID=
TENCENT_SMS_TEMPLATE_ID=
```

Also surface them in Django settings — find `backend/<project>/settings.py` (the Django settings module — likely `hivecore/settings.py` or similar; verify via `grep -r 'DJANGO_SETTINGS_MODULE' backend/ | head -3`) and append:

```python
VAPID_PUBLIC_KEY = os.environ.get('VAPID_PUBLIC_KEY', '')
VAPID_PRIVATE_KEY = os.environ.get('VAPID_PRIVATE_KEY', '')
VAPID_CONTACT_EMAIL = os.environ.get('VAPID_CONTACT_EMAIL', '')
TENCENT_SMS_SECRET_ID = os.environ.get('TENCENT_SMS_SECRET_ID', '')
TENCENT_SMS_SECRET_KEY = os.environ.get('TENCENT_SMS_SECRET_KEY', '')
TENCENT_SMS_APP_ID = os.environ.get('TENCENT_SMS_APP_ID', '')
TENCENT_SMS_TEMPLATE_ID = os.environ.get('TENCENT_SMS_TEMPLATE_ID', '')
```

- [ ] **Step 8: Run tests**

```bash
pytest tests/test_notifications.py -v
```

Expected: All 3 tests PASS.

- [ ] **Step 9: Commit**

```bash
git add observability/notifications.py observability/sms_tencent_stub.py \
        api/views/push_subscriptions.py api/urls.py \
        pyproject.toml .env.staging \
        tests/test_notifications.py
# Also add the modified settings.py — substitute its actual path.
git add <settings.py path>
git commit -m "feat(observability): proposal notifications via SSE + push + sms stub"
```

---

## Task 7: Orchestrator-side proposal builder + pause-and-wait gate

**Files:**
- Create: `backend/orchestration/composer/skill_proposal_builder.py`
- Modify: `backend/orchestration/container_orchestrator.py` (insert pause gate between consensus and Phase B.2-skills, ~line 9332)
- Create: `backend/tests/test_skill_proposal_builder.py`
- Create: `backend/tests/test_skill_proposal_pause_gate.py`

**Why:** The heart of P-G.4. Once R4 completes, orchestrator:

1. Aggregates `subtasks[].suggested_skills` from each agent's R4 plan.
2. Drops skills already granted on this project (P6) → install set.
3. Drops platform skills (`author_user_id IS NULL`) → also goes into install set.
4. The remaining (non-platform, ungranted) skills → submit as proposal.
5. If proposal is empty, skip the gate (everything auto-approved).
6. Otherwise: POST to backend → poll `status` every 10s up to 24h.
7. On `approved` (or `auto_approved`): collect `final_skills` + earlier auto-install set → `self._approved_skills`.
8. On `rejected` (or `auto_rejected`): `self._approved_skills` = auto-install set only; mark `round_result["rejected_skills"]`.

### Steps

- [ ] **Step 1: Write failing tests for the builder**

Create `backend/tests/test_skill_proposal_builder.py`:

```python
import pytest
from decimal import Decimal
from execution.models import SkillRelease, ProjectSkillGrant
from api.models import Project
from tenants.models import Tenant
from django.contrib.auth import get_user_model

User = get_user_model()


@pytest.fixture
def setup(db):
    t = Tenant.objects.create(name='t')
    u = User.objects.create_user(
        username='u', email='u@x.com', password='pw', tenant=t,
    )
    p = Project.objects.create(name='p', tenant=t, owner=u)
    SkillRelease.objects.create(
        name='django-orm-basics', version='2026-05-14-001',
        oss_key='skills/django-orm-basics/2026-05-14-001.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        tier=SkillRelease.Tier.PRODUCTION, is_current=True,
        author_user_id=None,  # platform
    )
    SkillRelease.objects.create(
        name='tenant-skill', version='2026-05-14-001',
        oss_key='skills/tenant-skill/2026-05-14-001.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.WORKFLOW,
        tier=SkillRelease.Tier.BETA, is_current=True,
        author_user_id=u,
        royalty_percent=Decimal('10'),
        est_cost_cny=Decimal('0.05'),
    )
    return p, u


@pytest.mark.django_db
def test_builder_partitions_platform_and_proposed(setup):
    p, _ = setup
    from orchestration.composer.skill_proposal_builder import build_proposal
    result = build_proposal(
        project=p,
        suggested_by_agent={
            'backend-1': ['django-orm-basics', 'tenant-skill'],
            'frontend-1': ['django-orm-basics'],
        },
    )
    assert set(result['auto_install']) == {'django-orm-basics'}
    assert len(result['to_propose']) == 1
    item = result['to_propose'][0]
    assert item['name'] == 'tenant-skill'
    assert item['requested_by_agents'] == ['backend-1']
    assert item['est_cost_cny'] == '0.0500'


@pytest.mark.django_db
def test_builder_drops_granted_skills(setup):
    p, _ = setup
    ProjectSkillGrant.objects.create(project=p, skill_name='tenant-skill')
    from orchestration.composer.skill_proposal_builder import build_proposal
    result = build_proposal(
        project=p,
        suggested_by_agent={'a': ['tenant-skill']},
    )
    assert 'tenant-skill' in result['auto_install']  # already granted
    assert result['to_propose'] == []


@pytest.mark.django_db
def test_builder_ignores_unknown_skill(setup):
    p, _ = setup
    from orchestration.composer.skill_proposal_builder import build_proposal
    result = build_proposal(
        project=p,
        suggested_by_agent={'a': ['nonexistent-skill']},
    )
    # Unknown skill is dropped (not proposed, not auto-installed) and
    # surfaced in the 'unknown' bucket so caller can log.
    assert result['unknown'] == ['nonexistent-skill']
    assert result['to_propose'] == []
    assert result['auto_install'] == []
```

- [ ] **Step 2: Run the builder tests to verify failure**

```bash
pytest tests/test_skill_proposal_builder.py -v
```

Expected: FAIL with `ImportError`.

- [ ] **Step 3: Implement the builder**

Create `backend/orchestration/composer/skill_proposal_builder.py`:

```python
"""Build a SkillProposal payload from R4 agent suggestions.

Called by ContainerOrchestrator after `_run_consensus` completes.
Splits the suggested skills into three buckets:

* ``auto_install``: platform skills + skills already granted on this
  project. Installed without user prompt (P3 + P6).
* ``to_propose``: skills the user must approve (non-platform,
  ungranted). The orchestrator POSTs this as a ``SkillProposal``.
* ``unknown``: names that don't resolve to a current SkillRelease.
  Caller logs these and drops them.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from execution.models import SkillRelease, ProjectSkillGrant


def build_proposal(
    *,
    project,
    suggested_by_agent: dict[str, list[str]],
) -> dict[str, Any]:
    """Partition suggested skills for a given project.

    Args:
        project (`api.Project`):
            The project context — drives the same-project grant lookup.
        suggested_by_agent (`dict[str, list[str]]`):
            Map of agent_id → list of skill names that agent suggested
            in its R4 submit_plan. Duplicates allowed and merged.

    Returns:
        `dict`:
            ``{'auto_install': [name, ...], 'to_propose': [{...}, ...],
            'unknown': [name, ...]}``.
    """
    # Reverse map: skill_name → list of agent_ids that asked for it
    asked_by = defaultdict(list)
    for agent_id, names in suggested_by_agent.items():
        for n in names:
            if agent_id not in asked_by[n]:
                asked_by[n].append(agent_id)

    all_names = list(asked_by.keys())
    if not all_names:
        return {'auto_install': [], 'to_propose': [], 'unknown': []}

    releases = {
        rel.name: rel for rel in SkillRelease.objects.filter(
            name__in=all_names, is_current=True,
        ).exclude(tier=SkillRelease.Tier.RETIRED)
    }
    granted_names = set(
        ProjectSkillGrant.objects.filter(
            project=project, skill_name__in=all_names,
        ).values_list('skill_name', flat=True)
    )

    auto_install: list[str] = []
    to_propose: list[dict] = []
    unknown: list[str] = []

    for name in all_names:
        rel = releases.get(name)
        if rel is None:
            unknown.append(name)
            continue
        is_platform = (
            rel.author_user_id_id is None
            and rel.created_by_tenant_id is None
        )
        is_granted = name in granted_names
        if is_platform or is_granted:
            auto_install.append(name)
        else:
            to_propose.append({
                'name': name,
                'est_cost_cny': (
                    str(rel.est_cost_cny) if rel.est_cost_cny is not None else None
                ),
                'royalty_percent': str(rel.royalty_percent),
                'description_short': rel.description_short,
                'requested_by_agents': asked_by[name],
            })

    return {
        'auto_install': sorted(auto_install),
        'to_propose': to_propose,
        'unknown': sorted(unknown),
    }
```

- [ ] **Step 4: Run builder tests**

```bash
pytest tests/test_skill_proposal_builder.py -v
```

Expected: All 3 tests PASS.

- [ ] **Step 5: Write failing tests for the pause gate**

Create `backend/tests/test_skill_proposal_pause_gate.py`:

```python
"""Tests the orchestrator pause-and-wait gate logic in isolation.

The gate function is extracted from ContainerOrchestrator into a
testable free helper. The orchestrator method delegates to it.
"""

import pytest
import time
from unittest.mock import MagicMock, patch


def test_gate_skips_when_no_proposal_needed():
    from orchestration.container_orchestrator import _wait_for_skill_approval

    client = MagicMock()
    result = _wait_for_skill_approval(
        api_client=client,
        round_id=1,
        round_seq=0,
        proposed_skills=[],
        auto_install=['platform-skill'],
        poll_interval_sec=0.01,
        timeout_sec=10,
    )
    assert result['final_skills'] == ['platform-skill']
    assert result['decided_via'] == 'auto_approved_empty'
    # We must NOT have called POST or polled.
    client.post.assert_not_called()
    client.get.assert_not_called()


def test_gate_polls_until_approved():
    from orchestration.container_orchestrator import _wait_for_skill_approval

    client = MagicMock()
    client.post.return_value = {'id': 42, 'status': 'pending'}
    client.get.side_effect = [
        {'id': 42, 'status': 'pending', 'final_skills': None},
        {'id': 42, 'status': 'pending', 'final_skills': None},
        {'id': 42, 'status': 'approved', 'final_skills': ['tenant-skill']},
    ]
    result = _wait_for_skill_approval(
        api_client=client,
        round_id=1,
        round_seq=0,
        proposed_skills=[{'name': 'tenant-skill'}],
        auto_install=['platform-skill'],
        poll_interval_sec=0.01,
        timeout_sec=10,
    )
    assert set(result['final_skills']) == {'platform-skill', 'tenant-skill'}
    assert result['decided_via'] == 'approved'
    assert client.get.call_count == 3


def test_gate_auto_rejects_on_timeout():
    from orchestration.container_orchestrator import _wait_for_skill_approval

    client = MagicMock()
    client.post.return_value = {'id': 42, 'status': 'pending'}
    client.get.return_value = {
        'id': 42, 'status': 'pending', 'final_skills': None,
    }
    client.decide_proposal = MagicMock(return_value={
        'id': 42, 'status': 'auto_rejected', 'final_skills': [],
    })
    result = _wait_for_skill_approval(
        api_client=client,
        round_id=1,
        round_seq=0,
        proposed_skills=[{'name': 'tenant-skill'}],
        auto_install=['platform-skill'],
        poll_interval_sec=0.01,
        timeout_sec=0.05,  # very short for test
    )
    assert result['final_skills'] == ['platform-skill']
    assert result['decided_via'] == 'auto_rejected_timeout'
    assert 'tenant-skill' in result['rejected_skills']


def test_gate_handles_user_reject():
    from orchestration.container_orchestrator import _wait_for_skill_approval

    client = MagicMock()
    client.post.return_value = {'id': 42, 'status': 'pending'}
    client.get.side_effect = [
        {'id': 42, 'status': 'pending', 'final_skills': None},
        {'id': 42, 'status': 'rejected', 'final_skills': []},
    ]
    result = _wait_for_skill_approval(
        api_client=client,
        round_id=1,
        round_seq=0,
        proposed_skills=[{'name': 'tenant-skill'}],
        auto_install=[],
        poll_interval_sec=0.01,
        timeout_sec=10,
    )
    assert result['final_skills'] == []
    assert result['decided_via'] == 'rejected'
    assert 'tenant-skill' in result['rejected_skills']
```

- [ ] **Step 6: Run pause-gate tests to verify failure**

```bash
pytest tests/test_skill_proposal_pause_gate.py -v
```

Expected: FAIL with `ImportError: cannot import name '_wait_for_skill_approval'`.

- [ ] **Step 7: Implement the pause gate helper**

In `backend/orchestration/container_orchestrator.py`, **at the top-level** (i.e. *not* inside `ContainerOrchestrator`), preferably just above the class definition, add:

```python
def _wait_for_skill_approval(
    *,
    api_client,
    round_id: int,
    round_seq: int,
    proposed_skills: list[dict],
    auto_install: list[str],
    poll_interval_sec: float = 10.0,
    timeout_sec: float = 24 * 3600,
) -> dict:
    """Submit a SkillProposal and block until user decides (or timeout).

    Behaviour matrix:

    +---------------------------+-----------------------------------+
    | Input                     | Return                            |
    +===========================+===================================+
    | proposed_skills == []     | auto_install as final; no POST    |
    | user approves             | auto_install ∪ final_skills       |
    | user rejects (empty list) | auto_install only; rejected list  |
    | 24h timeout               | calls decide() with [] then ↑     |
    +---------------------------+-----------------------------------+

    Returns a dict::

        {
            'final_skills': [name, ...],
            'rejected_skills': [name, ...],     # subset of proposed
            'decided_via': str,                 # one of:
              # 'auto_approved_empty', 'approved', 'auto_approved',
              # 'rejected', 'auto_rejected_timeout'
            'proposal_id': int | None,
        }

    Args:
        api_client: A duck-typed client with ``.post(path, body)``,
            ``.get(path)`` returning dicts, and
            ``.decide_proposal(round_id, proposal_id, final_skills)``.
            See ``HiveCoreAPIClient`` for the production impl.
    """
    if not proposed_skills:
        return {
            'final_skills': list(auto_install),
            'rejected_skills': [],
            'decided_via': 'auto_approved_empty',
            'proposal_id': None,
        }

    create_path = f'/api/v1/rounds/{round_id}/skill-proposals/'
    body = {'round_seq': round_seq, 'proposed_skills': proposed_skills}
    created = api_client.post(create_path, body)
    proposal_id = created['id']

    deadline = time.time() + timeout_sec
    poll_path = f'/api/v1/rounds/{round_id}/skill-proposals/'
    proposed_names = {item['name'] for item in proposed_skills}

    while time.time() < deadline:
        # Hit the list endpoint and find our proposal.  An alternative
        # detail endpoint could be added later; for MVP this is fine.
        listing = api_client.get(poll_path)
        item = next(
            (it for it in (listing.get('results') if isinstance(listing, dict) else listing)
             if it['id'] == proposal_id),
            None,
        ) if isinstance(listing, dict) and 'results' in listing else None
        if item is None and isinstance(listing, list):
            # Tests pass a plain dict, not a paginated dict — handle both.
            item = listing if listing.get('id') == proposal_id else None
        if item is None and isinstance(listing, dict) and listing.get('id') == proposal_id:
            item = listing  # tolerate non-paginated test fakes
        status = (item or {}).get('status', 'pending')

        if status in ('approved', 'auto_approved'):
            user_choice = (item or {}).get('final_skills') or []
            final = sorted(set(list(auto_install) + list(user_choice)))
            rejected = sorted(proposed_names - set(user_choice))
            return {
                'final_skills': final,
                'rejected_skills': rejected,
                'decided_via': status,
                'proposal_id': proposal_id,
            }
        if status in ('rejected', 'auto_rejected'):
            return {
                'final_skills': list(auto_install),
                'rejected_skills': sorted(proposed_names),
                'decided_via': status,
                'proposal_id': proposal_id,
            }
        time.sleep(poll_interval_sec)

    # Timeout — auto-reject via the API.
    api_client.decide_proposal(
        round_id=round_id, proposal_id=proposal_id, final_skills=[],
    )
    return {
        'final_skills': list(auto_install),
        'rejected_skills': sorted(proposed_names),
        'decided_via': 'auto_rejected_timeout',
        'proposal_id': proposal_id,
    }
```

> Note: The test fakes pass `client.get.return_value = {'id': 42, ...}` directly, not a paginated `{'results': [...]}` envelope. The helper tolerates both shapes.

- [ ] **Step 8: Run the pause-gate tests**

```bash
pytest tests/test_skill_proposal_pause_gate.py -v
```

Expected: All 4 tests PASS.

- [ ] **Step 9: Wire the gate into ContainerOrchestrator**

In `backend/orchestration/container_orchestrator.py`, locate the Phase B.2-skills block at line 9332. Replace lines 9338-9376 (the `if self._sidecar_mode and agent_configs:` block) with:

```python
        # --- Phase B.2-skills (P-G.4): consent-gated install ---
        # Source of dynamic skills changed in P-G.4 from
        # _flatten_consensus_skills(consensus) to a user-approved subset.
        # The Manager-driven consensus.repos[].skills field is no longer
        # consulted here (B.6 was deprecated by P-G.4 design 2026-05-14).
        if self._sidecar_mode and agent_configs:
            # 1. Aggregate per-agent suggested skills from R4 plans.
            from orchestration.composer.skill_proposal_builder import build_proposal

            suggested_by_agent: dict[str, list[str]] = {}
            for _cfg in agent_configs:
                _aid = _cfg.get('agent_id')
                if not _aid:
                    continue
                # The R4 plan stored in self._agent_plans (populated by
                # _run_consensus when each agent calls submit_plan).
                plan = (self._agent_plans or {}).get(_aid, {})
                names: list[str] = []
                for st in plan.get('subtasks', []) or []:
                    for s in (st.get('suggested_skills') or []):
                        if s and s not in names:
                            names.append(s)
                if names:
                    suggested_by_agent[_aid] = names

            partitioned = build_proposal(
                project=self._project,
                suggested_by_agent=suggested_by_agent,
            )
            if partitioned['unknown']:
                logger.warning(
                    '[P-G.4] dropping unknown skill names: %s',
                    partitioned['unknown'],
                )

            # 2. Pause for user approval (no-op if to_propose empty).
            decision = _wait_for_skill_approval(
                api_client=self._hivecore_api,
                round_id=self.config['round_id'],
                round_seq=self._round_seq,
                proposed_skills=partitioned['to_propose'],
                auto_install=partitioned['auto_install'],
                poll_interval_sec=10.0,
                timeout_sec=24 * 3600,
            )
            self._approved_skills = decision['final_skills']
            self._rejected_skills_for_round = decision['rejected_skills']
            logger.info(
                '[P-G.4] proposal decision: via=%s final=%s rejected=%s',
                decision['decided_via'],
                decision['final_skills'],
                decision['rejected_skills'],
            )

            # 3. Install the approved set (same as old Phase B.2-skills,
            #    but reading from self._approved_skills instead of
            #    _flatten_consensus_skills).
            if self._approved_skills:
                from orchestration.agent_home_preparer import prepare_agent_home
                # Same skills are installed for every sidecar in this MVP
                # — per-agent partitioning is a Phase B refinement.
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
                        logger.info(
                            '[P-G.4] %s: installed approved skills %s',
                            _aid, self._approved_skills,
                        )
                    except Exception:
                        logger.exception(
                            '[%s] P-G.4 dynamic prepare_agent_home failed',
                            _aid,
                        )
```

Also initialise the two new attributes in `ContainerOrchestrator.__init__` (search for `self._skill_install_reports = ` and add adjacent):

```python
        self._approved_skills: list[str] = []
        self._rejected_skills_for_round: list[str] = []
        self._round_seq: int = 0  # bumped by _execute_fix_round (Phase B)
```

> **Anti-hallucination check:** ensure `self._project`, `self._agent_plans`, `self._hivecore_api`, and `self.config['round_id']` actually exist on `ContainerOrchestrator`. If any of these names differ in the actual code, look up the real attribute name and substitute it. Run:
> ```bash
> grep -n "self._project\b\|self._agent_plans\b\|self._hivecore_api\b" orchestration/container_orchestrator.py | head
> ```
> If `_agent_plans` doesn't exist, replace with the actual storage location of submit_plan tool output (likely `self._submit_plan_results` or similar — find where R4 results land).

- [ ] **Step 10: Add `decide_proposal` to `HiveCoreAPIClient`**

Grep for `class HiveCoreAPIClient` to find the file. Add the method:

```python
    def decide_proposal(self, *, round_id: int, proposal_id: int, final_skills: list[str]) -> dict:
        return self.post(
            f'/api/v1/rounds/{round_id}/skill-proposals/{proposal_id}/decide/',
            {'final_skills': final_skills},
        )
```

- [ ] **Step 11: Add `rejected_skills` and `proposed_skills` to round result**

Locate `_build_skill_install_report` at `container_orchestrator.py:8272`. Augment the returned dict to include the new fields:

```python
        report = {
            'by_agent': by_agent,
            'missing_skills_union': sorted(missing_union),
            'failed_skills_union': sorted(failed_union),
            # P-G.4 additions:
            'approved_skills': list(getattr(self, '_approved_skills', []) or []),
            'rejected_skills': list(getattr(self, '_rejected_skills_for_round', []) or []),
        }
        return report
```

- [ ] **Step 12: Run the full test suite**

```bash
pytest tests/ -v -k "skill or proposal or notification" --maxfail=3
```

Expected: All Phase A tests so far (Tasks 1-7) PASS.

- [ ] **Step 13: Commit**

```bash
git add orchestration/composer/skill_proposal_builder.py \
        orchestration/container_orchestrator.py \
        tests/test_skill_proposal_builder.py tests/test_skill_proposal_pause_gate.py
# Add the HiveCoreAPIClient file path.
git add <hivecore_api_client.py path>
git commit -m "feat(orchestration): user-consent gate for skill install (P-G.4 Phase A)"
```

---

## Task 8: End-to-end staging verification script

**Files:**
- Create: `backend/scripts/e2e_skills_on_demand_pg4_staging.py`

**Why:** Round-trips the entire flow on the **staging** environment (never prod). Mirrors `scripts/e2e_skills_on_demand_staging.py` but exercises the P-G.4 surfaces.

### Steps

- [ ] **Step 1: Write the script**

Create `backend/scripts/e2e_skills_on_demand_pg4_staging.py`:

```python
#!/usr/bin/env python
"""End-to-end staging verification for P-G.4 Phase A.

Run as a Django shell script on aliyun-staging:

    ssh aliyun-staging "cd /opt/hivecore-backend && \
        /opt/miniconda3/envs/venv-uv/bin/python manage.py shell" \
        < backend/scripts/e2e_skills_on_demand_pg4_staging.py

The script:

1. Picks an existing test tenant + project.
2. Creates an ExecutionRound with a prompt that should trigger
   `django-orm-basics` suggestion.
3. Launches the round via the standard a2a Celery task.
4. Polls for SkillProposal creation (max 5 min).
5. Simulates a user decision via the decide endpoint (approve all).
6. Polls round.final_result for skill_install_report.
7. Verifies approved_skills + rejected_skills are populated as expected.

Outputs PASS / FAIL with detail.
"""

import json
import sys
import time

from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework.test import APIClient

from api.models import Project
from execution.models import ExecutionRound, SkillProposal
from tenants.models import Tenant

User = get_user_model()


def _log(msg: str) -> None:
    print(f'[pg4-e2e] {msg}', flush=True)


def main() -> int:
    tenant = Tenant.objects.filter(name__icontains='staging').first()
    if tenant is None:
        _log('FAIL: no staging tenant found; bootstrap one first.')
        return 1
    user = User.objects.filter(tenant=tenant, is_superuser=False).first()
    if user is None:
        _log('FAIL: no user in staging tenant.')
        return 1
    project = (
        Project.objects.filter(tenant=tenant).first()
        or Project.objects.create(
            name='pg4-e2e-' + str(int(time.time())),
            tenant=tenant, owner=user,
        )
    )
    _log(f'tenant={tenant.id} user={user.id} project={project.id}')

    er = ExecutionRound.objects.create(
        project=project, tenant=tenant,
        prompt='Build a Django REST endpoint that lists Project entries '
               'sorted by created_at, returning {id, name, created_at}. '
               'Use Django ORM querysets and DRF.',
    )
    _log(f'round={er.id} created; launching...')

    # Hand off to the standard a2a Celery launcher
    from orchestration.tasks import execute_project_a2a
    execute_project_a2a.delay(execution_round_id=er.id)
    _log('Celery task dispatched; polling for proposal...')

    proposal = None
    deadline = time.time() + 300  # 5 min
    while time.time() < deadline:
        proposal = SkillProposal.objects.filter(round=er, round_seq=0).first()
        if proposal is not None:
            break
        time.sleep(5)
    if proposal is None:
        _log('FAIL: no SkillProposal created within 5 min.')
        return 2
    _log(f'proposal={proposal.id} status={proposal.status} '
         f'proposed={[s["name"] for s in proposal.proposed_skills]}')

    # Decide: approve all proposed skills as-is.
    client = APIClient()
    client.force_authenticate(user=user)
    approve_url = (
        f'/api/v1/rounds/{er.id}/skill-proposals/{proposal.id}/decide/'
    )
    skill_names = [s['name'] for s in proposal.proposed_skills]
    resp = client.post(
        approve_url, {'final_skills': skill_names}, format='json',
    )
    if resp.status_code != 200:
        _log(f'FAIL: decide returned {resp.status_code}: {resp.content!r}')
        return 3
    _log(f'decide -> {resp.json()["status"]}')

    # Poll for final_result with skill_install_report.
    deadline = time.time() + 600  # 10 min
    while time.time() < deadline:
        er.refresh_from_db()
        final = er.final_result or {}
        if 'skill_install_report' in final:
            break
        time.sleep(10)
    final = er.final_result or {}
    report = final.get('skill_install_report')
    if not report:
        _log('FAIL: skill_install_report missing from final_result.')
        return 4
    _log(f'skill_install_report={json.dumps(report, ensure_ascii=False)}')

    if not set(report.get('approved_skills', [])) >= set(skill_names):
        _log('FAIL: approved_skills missing names we approved.')
        return 5

    _log('PASS: P-G.4 Phase A end-to-end OK.')
    return 0


sys.exit(main())
```

- [ ] **Step 2: Smoke-check the script syntax locally**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
python -m py_compile scripts/e2e_skills_on_demand_pg4_staging.py
```

Expected: No output (success).

- [ ] **Step 3: Commit**

```bash
git add scripts/e2e_skills_on_demand_pg4_staging.py
git commit -m "test(scripts): add P-G.4 Phase A staging e2e script"
```

---

## Task 9: Build + deploy bundle to staging

**Files:**
- (None — uses existing `deploy/orchestrator/push_code_staging.sh`)

**Why:** The orchestrator changes live inside the bundle ECI fetches at startup — editing `/opt/hivecore-backend/orchestration/` on the staging server alone does **not** affect new rounds. We rebuild and re-register a new BundleRelease.

### Steps

- [ ] **Step 1: Run staging deploy for the Django side**

```bash
bash /Users/prayer/yiju/backend/scripts/staging-services.sh deploy
```

This pulls `beta`, runs `migrate`, restarts hivecore + celery on the staging ECS. Expected: all 6 services restart cleanly, migrations 0021 and 0022 reported as applied.

- [ ] **Step 2: Build + push a new code bundle**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
bash deploy/orchestrator/push_code_staging.sh --tier beta --promote
```

Expected: prints `created BundleRelease(...)` and `promoted: now is_current=True within tier=beta`.

- [ ] **Step 3: Smoke-check Django health**

```bash
bash /Users/prayer/yiju/backend/scripts/staging-services.sh health
```

Expected: `https://testapi.yisuitec.com/` responds 200 (or whatever the script's health probe verifies).

- [ ] **Step 4: Run the e2e script**

```bash
ssh aliyun-staging "cd /opt/hivecore-backend && /opt/miniconda3/envs/venv-uv/bin/python manage.py shell" \
    < /Users/prayer/yiju/yisui-staging/backend/scripts/e2e_skills_on_demand_pg4_staging.py
```

Expected last line: `[pg4-e2e] PASS: P-G.4 Phase A end-to-end OK.`

If FAIL: capture container logs via
```bash
aliyun eci DescribeContainerLog --ContainerGroupId <id> --ContainerName orchestrator | tail -200
```
and the OSS round result at `oss://test-hives/deliveries/.../final_result.json`. Fix the bug and re-run.

- [ ] **Step 5: Document the outcome in the rollout runbook**

Append a "P-G.4 Phase A landed YYYY-MM-DD" subsection to `backend/docs/superpowers/runbooks/skills-on-demand-rollout.md` summarising: bundle version, migration numbers, observed `skill_install_report` from the e2e script. (No template provided — write it concisely, 5-10 lines.)

- [ ] **Step 6: Commit the runbook update**

```bash
git add docs/superpowers/runbooks/skills-on-demand-rollout.md
git commit -m "docs(runbook): P-G.4 Phase A landed and verified on staging"
```

---

## Task 10: Update P-G.4 design doc with locked decisions and pointer to plan

**Files:**
- Modify: `backend/docs/superpowers/specs/2026-05-14-skills-on-demand-pg4-consent-loop-design.md`

**Why:** The design doc's §7 currently shows P1-P7 as open. After Phase A ships, replace the "MVP suggestion" column with the locked decision and link to this plan.

### Steps

- [ ] **Step 1: Edit §7 of the design doc**

Replace the "MVP 建议" column in §7 with a "已锁定 (2026-05-14)" column. The new table contents:

| # | 问题 | 已锁定 (2026-05-14) |
|---|---|---|
| **P1** | Skill cost model | SkillRelease 加 `author_user_id` + `royalty_percent` + `est_cost_cny`(nullable);计费模型晚定 |
| **P2** | 用户超时不响应 | 24h auto-reject;orchestrator hang polling(方案 A) |
| **P3** | 预授权 | platform skills(`author_user_id=None`)免审批 |
| **P4** | 用户离线通知 | SSE + Web Push (Phase A) + Tencent SMS stub (TODO) |
| **P5** | 多次 proposal | 独立记录 + `round_seq` + 时间线 |
| **P6** | 跨 round skill 复用 | 同 project 内 `ProjectSkillGrant` 复用,新 project 重批 |
| **P7** | Reject 后 round 怎么走 | 三态合一以 `final_skills` 为准。空数组 = reject + 软 fail + `rejected_skills` 进 round_result;非空 = install |

At the very bottom of the doc, add:

```markdown
---

## 实施记录

- **Phase A plan**: [`2026-05-14-skills-on-demand-pg4-phase-a-consent-loop.md`](../plans/2026-05-14-skills-on-demand-pg4-phase-a-consent-loop.md)
- **Phase B(sidecar 申请通道)**: 未开始,等 Phase A 验证稳定后再立项
```

- [ ] **Step 2: Commit**

```bash
git add docs/superpowers/specs/2026-05-14-skills-on-demand-pg4-consent-loop-design.md
git commit -m "docs(spec): lock P1-P7 decisions and link Phase A plan"
```

---

## End-of-plan Verification Checklist

After all 10 tasks complete, run:

- [ ] `pytest tests/ --maxfail=5` — full suite passes
- [ ] `pre-commit run --all-files` — all hooks pass
- [ ] `git log --oneline beta..HEAD` — shows 10 commits matching the task structure
- [ ] Staging e2e (Task 9 Step 4) PASS line present
- [ ] OSS bucket `oss://test-hives/code-bundles/` has the new bundle
- [ ] BundleRelease table on aliyun-staging has new row with `is_current=True, tier=beta`

If any item fails, do not promote `beta` → `aliyun`. Fix and re-verify.
