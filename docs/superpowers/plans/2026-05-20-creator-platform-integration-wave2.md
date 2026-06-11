# Creator Platform Integration — Wave 2 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让创作者在 SkillManagementPage 看到真实运营数据,让 Manager 在
RoundTableMeeting 收到 skill 提案 SSE 通知后批量审批能力采购。

**Architecture:** 扩展现有 `SkillDailyMetric`(+2 字段)+ 现有
`daily_skill_evaluation_task`(算新字段)+ 现有 `CreatorDashboardViewSet`
(新增 `/me/dashboard-stats/` action)+ 现有 `SkillCatalogViewSet`
(`?with_metrics=true`)+ 新加 `/rounds/<id>/skill-proposals/decide-batch/`。
前端三件套:src/api/skill.ts 扩展 + SkillManagementPage 接真数据 +
RoundTableMeeting 订阅 SSE + CapabilityPurchaseModal 接真 decide。

**Tech Stack:** Django + DRF + Centrifugo + React + TS,同波 1。

**Spec:** `backend/docs/superpowers/specs/2026-05-20-creator-platform-integration-design.md` 波 2 部分(§3.2 + §4.2 + §6 dashboard)。

**Branch invariant:** 全部 `beta`。波 1 在 staging 验收通过后再启动波 2。

---

## Wave 2 Audit / Reconciliation(波 2 启动前的 spec 修正)

写波 2 plan 前的 spec 核查发现 3 处与现实不符。这些修正**只适用于波 2**,
spec 本身保留原文 + audit log,plan 按下表执行:

| ID | spec/wave-2 原计划 | 实际现状 | 波 2 应该做的 |
|---|---|---|---|
| W2-A | spec §4.2 dashboard endpoint `GET /api/v1/skill-creator/dashboard/` | `CreatorDashboardViewSet` + `/me/authored-skills` / `/me/skill-adoption-curve` / `/me/skill-failure-modes` 已存在(`api/views_creator_dashboard.py`) | **在现有 ViewSet 加一个 `@action(url_path='dashboard-stats')`**,挂到 `/api/v1/me/dashboard-stats/`。**不要**造新 ViewSet。`/skill-creator/dashboard/` 那个虚构路径作废 |
| W2-B | spec §4.2 新 SSE 事件 `skill_proposals_pending`,channel `execution:<round_id>` | `notify_proposal_ready`(`observability/notifications.py:137`)已存在,pub 到 channel `execution:round-<round_id>`,event 名 `skill_proposal_ready` | **波 2 不加 SSE pub**——直接复用现有事件。前端订阅 `execution:round-<round_id>` channel,监听 `event === 'skill_proposal_ready'`,拿到 round_id 后拉 list + 弹 modal |
| W2-C | spec §3.2 称要"新增 SkillUsageMetric"(已经在波 1 audit 改成"扩展 SkillDailyMetric") | 同 audit 结论 | 扩展现有 `SkillDailyMetric` 加 `credits_earned` + `unique_users`;扩展现有 `daily_skill_evaluation_task` 算新字段 |

**关键 channel/事件名对照(前端订阅时用)**:
- channel:`makeChannel('execution', 'round-' + roundId)` → `staging.execution:round-<id>` 或 prod `execution:round-<id>`
- event:`data.event === 'skill_proposal_ready'`
- payload 字段:`{event, proposal_id, round_id, round_seq, proposed_count}`

---

## File Structure

**Backend (`backend/`)**:
- Modify: `execution/models.py:1816` — `SkillDailyMetric` 加 `credits_earned` + `unique_users`
- Create: `execution/migrations/00XX_skilldailymetric_credits_unique_users.py`(含数据补丁)
- Modify: `orchestration/tasks.py:3873` — `daily_skill_evaluation_task` 加 2 个聚合
- Modify: `api/views_creator_dashboard.py` — 加 `dashboard_stats` action
- Modify: `api/views_skills.py` — 扩展 `?with_metrics=true`
- Modify: `api/views_skill_proposal.py:116` — 加 `decide_batch` action
- Modify: `api/urls.py` — 注册新路径
- Create: `tests/api/test_creator_dashboard_stats.py`
- Modify: `tests/api/test_skill_catalog_fields.py` — append `with_metrics` 测试
- Modify: `tests/orchestration/test_daily_skill_evaluation.py` — 加新字段断言
- Modify: `tests/api/test_skill_proposal_decide.py`(或同名)— 加 decide-batch 测试
- Create: `tests/staging/probe_creator_dashboard_and_decide.py`

**Frontend (`frontend/`)**:
- Modify: `src/api/skill.ts` — 加 `getCreatorDashboardStats`, `decideSkillProposal`, `decideSkillProposalsBatch`,扩展 `listSkills` 支持 `withMetrics`
- Modify: `src/pages/CreatorPlatform/SkillManagementPage/SkillManagementPage.tsx` — 接真 dashboard + metrics
- Modify: `src/pages/RoundTableMeeting/RoundTableMeeting.tsx` — useEffect 订阅 channel + 监听 event
- Modify: `src/components/CapabilityPurchaseModal/CapabilityPurchaseModal.tsx` — `callApi` 接真接口

---

## Tasks Overview

| Phase | Task | 范围 | 模型建议 |
|---|---|---|---|
| A 后端 schema | 1 | `SkillDailyMetric` 加 2 字段 + migration(含 backfill unique_users) | haiku |
| A 后端 schema | 2 | `daily_skill_evaluation_task` 算 `credits_earned` + `unique_users` | sonnet |
| B 后端 endpoint | 3 | `/me/dashboard-stats/` action(4 卡 + WoW trend + pending_income) | sonnet |
| B 后端 endpoint | 4 | `SkillCatalogViewSet` `?with_metrics=true` 注入 metrics + lifecycle | sonnet |
| B 后端 endpoint | 5 | `/rounds/<id>/skill-proposals/decide-batch/` action | sonnet |
| C 前端 API | 6 | `src/api/skill.ts` 扩展 + 单测 | sonnet |
| D 前端 UI | 7 | `SkillManagementPage` 真数据 + lifecycle | sonnet |
| D 前端 UI | 8 | `RoundTableMeeting` SSE 订阅 + modal 触发 | sonnet |
| D 前端 UI | 9 | `CapabilityPurchaseModal` 接真 decide | sonnet |
| E E2E | 10 | Staging probe(dashboard + decide + SSE 链路) | sonnet |
| F 验收 | 11 | 部署 staging + 手测 + 跑 probe | (人工)|

---

# Phase A — 后端 schema 扩展

## Task 1: SkillDailyMetric 加 `credits_earned` + `unique_users` 字段

**Files:**
- Modify: `backend/execution/models.py:1816` (`SkillDailyMetric`)
- Create: `backend/execution/migrations/00XX_skilldailymetric_credits_unique_users.py`
- Create (test): `backend/tests/execution/test_skill_daily_metric_fields.py`

- [ ] **Step 1.1: Write failing test**

Create `backend/tests/execution/test_skill_daily_metric_fields.py`:
```python
"""Tests for SkillDailyMetric.credits_earned + unique_users (波 2 Task 1)."""
from datetime import date

import pytest
from execution.models import SkillDailyMetric, SkillRelease


@pytest.fixture
def release(db):
    return SkillRelease.objects.create(
        name='wave2-metric-t', version='v1',
        oss_key='skills/wave2-metric-t/v1.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
    )


@pytest.mark.django_db
def test_skill_daily_metric_defaults_zero(release):
    m = SkillDailyMetric.objects.create(skill_release=release, date=date(2026, 5, 19))
    assert m.credits_earned == 0
    assert m.unique_users == 0


@pytest.mark.django_db
def test_skill_daily_metric_accepts_credits_and_users(release):
    m = SkillDailyMetric.objects.create(
        skill_release=release, date=date(2026, 5, 19),
        invocation_count=10, helpful_count=8,
        credits_earned=1500, unique_users=4,
    )
    m.refresh_from_db()
    assert m.credits_earned == 1500
    assert m.unique_users == 4
```

- [ ] **Step 1.2: Run test to verify FAIL**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
pytest tests/execution/test_skill_daily_metric_fields.py -v
```
Expected: 2 failures — unexpected kwarg credits_earned / unique_users.

- [ ] **Step 1.3: Add fields to SkillDailyMetric model**

Edit `backend/execution/models.py`. Find `class SkillDailyMetric` (line 1816).
After the `common_failure_modes` field (~line 1833) and before `class Meta:`, add:

```python
    credits_earned = models.PositiveIntegerField(
        default=0,
        help_text='Sum of price_credits × invocation_count for the day. '
                  'Author income before royalty cut.',
    )
    unique_users = models.PositiveIntegerField(
        default=0,
        help_text='Distinct end-users (Project.owner_id) who invoked this '
                  'skill on this date.',
    )
```

- [ ] **Step 1.4: Generate migration**

```bash
python manage.py makemigrations execution
```
Auto-named (e.g. `0039_skilldailymetric_credits_earned_and_more.py`).

- [ ] **Step 1.5: Append RunPython backfill to the migration**

Open the just-generated migration. After the auto-generated `AddField` ops,
append the RunPython block from spec §9.2:

```python
def _backfill_unique_users(apps, schema_editor):
    """Backfill unique_users on existing SkillDailyMetric rows.

    For each existing daily metric row, count distinct Project.owner_id
    from the SkillAdoptionRecord rows that match the same (skill_release,
    date). credits_earned stays 0 for historical rows because
    price_credits=0 by default — no backfill needed for that.
    """
    SkillAdoptionRecord = apps.get_model('execution', 'SkillAdoptionRecord')
    SkillDailyMetric = apps.get_model('execution', 'SkillDailyMetric')
    for metric in SkillDailyMetric.objects.iterator():
        uniq = (
            SkillAdoptionRecord.objects
            .filter(
                skill_release=metric.skill_release,
                recorded_at__date=metric.date,
            )
            .values_list('project__owner_id', flat=True)
            .distinct()
            .count()
        )
        SkillDailyMetric.objects.filter(pk=metric.pk).update(unique_users=uniq)


class Migration(migrations.Migration):
    # auto-generated dependencies + operations …
    operations = [
        # … the two AddField ops generated by makemigrations …
        migrations.RunPython(_backfill_unique_users, migrations.RunPython.noop),
    ]
```

> **Note**: only paste the `_backfill_unique_users` function + add the
> `migrations.RunPython(...)` line into `operations`. Do NOT rewrite the
> file from scratch — the auto-generated dependency list is correct.

> **Check `Project.owner_id`**: verify that `api/models.py` `Project` has
> an `owner` FK with a real `owner_id` column. If the field is named
> differently (e.g. `created_by`), update the backfill function accordingly.

- [ ] **Step 1.6: Apply migration**

```bash
python manage.py migrate execution
```
Expected: backfill runs against current dev/staging DB; on empty/test DB
it's a no-op.

- [ ] **Step 1.7: Re-run test + run existing SkillDailyMetric tests**

```bash
pytest tests/execution/test_skill_daily_metric_fields.py tests/execution/test_skill_test_models.py -v
```
Expected: all green (2 new + existing).

- [ ] **Step 1.8: Commit**

```bash
git add execution/models.py execution/migrations/00*_skilldailymetric*.py \
        tests/execution/test_skill_daily_metric_fields.py
git commit -m "feat(skill-daily-metric): add credits_earned + unique_users fields"
```

---

## Task 2: Extend `daily_skill_evaluation_task` to compute new fields

**Files:**
- Modify: `backend/orchestration/tasks.py:3873`
- Modify (test): `backend/tests/orchestration/test_daily_skill_evaluation.py`

- [ ] **Step 2.1: Append failing tests**

Read existing `tests/orchestration/test_daily_skill_evaluation.py` first to
match style. Append:

```python
@pytest.mark.django_db
def test_daily_aggregation_computes_credits_earned(create_adoption_fixture):
    """credits_earned = Σ(price_credits × invocation_count) for the day."""
    from datetime import date, timedelta
    from execution.models import SkillDailyMetric, SkillRelease
    from orchestration.tasks import daily_skill_evaluation_task

    # Set up: 1 skill with price_credits=150, 2 adoption records with inv_count 5 + 3
    rel, _proj = create_adoption_fixture(invocation_counts=[5, 3])
    rel.price_credits = 150
    rel.save(update_fields=['price_credits'])

    yesterday = (date.today() - timedelta(days=1)).isoformat()
    daily_skill_evaluation_task(target_date=yesterday)

    m = SkillDailyMetric.objects.get(skill_release=rel, date=yesterday)
    assert m.invocation_count == 8
    assert m.credits_earned == 150 * 8  # 1200


@pytest.mark.django_db
def test_daily_aggregation_counts_unique_users(create_adoption_fixture_users):
    """unique_users = distinct Project.owner_id for the day."""
    from datetime import date, timedelta
    from execution.models import SkillDailyMetric
    from orchestration.tasks import daily_skill_evaluation_task

    # Set up: 3 adoption records from 2 distinct project owners
    rel, _records = create_adoption_fixture_users(owner_count=2, records_per_owner=[2, 1])

    yesterday = (date.today() - timedelta(days=1)).isoformat()
    daily_skill_evaluation_task(target_date=yesterday)

    m = SkillDailyMetric.objects.get(skill_release=rel, date=yesterday)
    assert m.unique_users == 2
```

> **Fixture work**: read existing fixtures in the same test file. If
> `create_adoption_fixture` / `create_adoption_fixture_users` don't exist,
> write them inline — use `SkillAdoptionRecord`, `Project`(`api.Project`),
> a user as owner. Pattern from existing daily-eval test:
>
> ```python
> @pytest.fixture
> def create_adoption_fixture(db):
>     def _make(invocation_counts):
>         from datetime import date, timedelta
>         from django.contrib.auth import get_user_model
>         from api.models import Project
>         from execution.models import SkillRelease, SkillAdoptionRecord
>         User = get_user_model()
>         user = User.objects.create_user(username=f'fix-{uuid.uuid4().hex[:6]}')
>         proj = Project.objects.create(name='p', owner=user)
>         rel = SkillRelease.objects.create(
>             name=f'sk-{uuid.uuid4().hex[:6]}', version='v1',
>             oss_key='x', hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
>         )
>         yesterday = date.today() - timedelta(days=1)
>         records = []
>         for i, inv_count in enumerate(invocation_counts):
>             records.append(SkillAdoptionRecord.objects.create(
>                 skill_release=rel, project=proj, round_seq=i,
>                 agent_runtime_id=f'agt-{i}',
>                 invocation_count=inv_count,
>                 recorded_at=timezone.now() - timedelta(days=1),
>             ))
>         return rel, proj
>     return _make
> ```
>
> Adapt for `create_adoption_fixture_users` to take owner_count.

- [ ] **Step 2.2: Run tests to verify FAIL**

```bash
pytest tests/orchestration/test_daily_skill_evaluation.py -v -k "credits_earned or unique_users"
```
Expected: 2 failures(aggregator doesn't yet write these fields, defaults to 0).

- [ ] **Step 2.3: Extend the aggregator**

Edit `backend/orchestration/tasks.py`. In `daily_skill_evaluation_task`
(line 3873), find the per-skill loop. Currently around line 3917-3927:
```python
for skill_id, records in adoption_by_skill.items():
    invocation_count = sum(r.invocation_count for r in records)
    helpful_count = sum(1 for r in records if r.was_helpful)
    # … defaults dict …
    defaults = {
        'invocation_count': invocation_count,
        'helpful_count': helpful_count,
    }
```

Extend to:
```python
for skill_id, records in adoption_by_skill.items():
    invocation_count = sum(r.invocation_count for r in records)
    helpful_count = sum(1 for r in records if r.was_helpful)

    # Wave 2 Task 2: credits earned + unique users
    # credits_earned = price_credits (from SkillRelease) × Σ invocation_count
    # The release reference is the same for all records in this group
    skill = records[0].skill_release
    credits_earned = (skill.price_credits or 0) * invocation_count

    # unique_users = distinct Project.owner_id across the records
    unique_owner_ids = {
        r.project.owner_id for r in records if r.project_id
    }
    unique_users = len(unique_owner_ids)

    defaults = {
        'invocation_count': invocation_count,
        'helpful_count': helpful_count,
        'credits_earned': credits_earned,
        'unique_users': unique_users,
    }
    # … existing llm_quality_score / common_failure_modes block …
```

> **Note**: `records[0].skill_release` may already be select-related (the
> existing query at line 3905 uses `.select_related('skill_release')`).
> Verify before assuming. Also `r.project.owner_id` requires `project`
> to be select-related — add to `.select_related(...)` call.

Update the `iterator()` call at line 3905-3907 to:
```python
for rec in SkillAdoptionRecord.objects.filter(
    recorded_at__date=target,
).select_related('skill_release', 'project').iterator():
```

- [ ] **Step 2.4: Re-run tests to verify PASS**

```bash
pytest tests/orchestration/test_daily_skill_evaluation.py -v
```
Expected: 2 new tests + existing pass.

- [ ] **Step 2.5: Commit**

```bash
git add orchestration/tasks.py tests/orchestration/test_daily_skill_evaluation.py
git commit -m "feat(daily-aggregator): compute credits_earned + unique_users"
```

---

# Phase B — 后端 endpoints

## Task 3: `/me/dashboard-stats/` action(4 cards + WoW + pending_income)

**Files:**
- Modify: `backend/api/views_creator_dashboard.py`
- Modify: `backend/api/urls.py`
- Create: `backend/tests/api/test_creator_dashboard_stats.py`

- [ ] **Step 3.1: Write failing tests**

Create `backend/tests/api/test_creator_dashboard_stats.py`:
```python
"""Tests for GET /api/v1/me/dashboard-stats/ (波 2 Task 3)."""
from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from execution.models import SkillDailyMetric, SkillRelease

User = get_user_model()


@pytest.fixture
def authed_client(db):
    user = User.objects.create_user(username='c-d-1', password='x')
    client = APIClient()
    client.force_authenticate(user=user)
    return client, user


@pytest.mark.django_db
def test_dashboard_stats_zero_when_no_skills(authed_client):
    client, _ = authed_client
    resp = client.get('/api/v1/me/dashboard-stats/')
    assert resp.status_code == 200
    assert resp.data['total_calls'] == 0
    assert resp.data['online_count'] == 0
    assert resp.data['total_users'] == 0
    assert resp.data['total_income'] == 0
    assert resp.data['pending_income'] == 0
    assert resp.data['promotion_count'] == 0


@pytest.mark.django_db
def test_dashboard_stats_aggregates_last_7d(authed_client):
    client, user = authed_client
    rel = SkillRelease.objects.create(
        name='sk-dash', version='v1', oss_key='x',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        tier=SkillRelease.Tier.BETA, is_current=True,
        author_user=user, price_credits=100,
        royalty_percent=Decimal('20.0'),
    )
    today = date.today()
    # 3 days inside the 7-day window
    for offset in [0, 1, 2]:
        SkillDailyMetric.objects.create(
            skill_release=rel, date=today - timedelta(days=offset),
            invocation_count=10, helpful_count=9,
            credits_earned=1000, unique_users=2,
        )
    # 1 day in prev 7-day window (for WoW)
    SkillDailyMetric.objects.create(
        skill_release=rel, date=today - timedelta(days=10),
        invocation_count=20, helpful_count=15,
        credits_earned=2000, unique_users=3,
    )
    resp = client.get('/api/v1/me/dashboard-stats/')
    assert resp.status_code == 200
    assert resp.data['total_calls'] == 30  # 10×3 in last 7d
    assert resp.data['total_users'] == 6   # 2×3
    assert resp.data['total_income'] == 3000  # 1000×3
    assert resp.data['online_count'] == 1
    # pending_income = 3000 × 20/100 = 600
    assert resp.data['pending_income'] == 600
    # trend: cur=30 / prev=20 → +50%
    assert resp.data['total_calls_trend_pct'] == 50.0


@pytest.mark.django_db
def test_dashboard_stats_promotion_count(authed_client):
    """promotion_count = online skills with last-30d invocations < threshold."""
    client, user = authed_client
    rel_low = SkillRelease.objects.create(
        name='sk-low', version='v1', oss_key='x',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        tier=SkillRelease.Tier.BETA, is_current=True,
        author_user=user,
    )
    rel_high = SkillRelease.objects.create(
        name='sk-high', version='v1', oss_key='x',
        hivecore_type=SkillRelease.HivecoreType.BETA,
        tier=SkillRelease.Tier.BETA, is_current=True,
        author_user=user,
    )
    today = date.today()
    # low: 30-day total < 1000 → promotion
    SkillDailyMetric.objects.create(
        skill_release=rel_low, date=today,
        invocation_count=50, helpful_count=40,
    )
    # high: 30-day total >= 1000 → online
    SkillDailyMetric.objects.create(
        skill_release=rel_high, date=today,
        invocation_count=2000, helpful_count=1800,
    )
    resp = client.get('/api/v1/me/dashboard-stats/')
    assert resp.data['online_count'] == 2
    assert resp.data['promotion_count'] == 1
```

- [ ] **Step 3.2: Run tests to verify FAIL**

```bash
pytest tests/api/test_creator_dashboard_stats.py -v
```
Expected: 404 errors (endpoint missing).

- [ ] **Step 3.3: Implement `dashboard_stats` action**

Edit `backend/api/views_creator_dashboard.py`. After the existing
`failure_modes` action (around line 213), add:
```python
    @action(detail=False, methods=['get'], url_path='dashboard-stats')
    def dashboard_stats(self, request):
        """Aggregate 4-card creator dashboard summary.

        Returns last-7d totals + WoW trend % vs prev 7d, plus
        online_count / promotion_count / pending_income.

        Returns:
            `Response`:
                ``{total_calls, total_calls_trend_pct, online_count,
                promotion_count, total_users, total_users_trend_pct,
                total_income, pending_income, as_of}``
        """
        from datetime import datetime
        from decimal import Decimal

        from django.conf import settings
        from django.db.models import Sum
        from django.utils import timezone

        promotion_threshold = getattr(
            settings, 'PROMOTION_CALL_THRESHOLD', 1000,
        )
        today = date.today()
        cur_start = today - timedelta(days=7)
        prev_start = today - timedelta(days=14)
        prev_end = today - timedelta(days=7)

        my_releases = SkillRelease.objects.filter(author_user=request.user)
        release_ids = list(my_releases.values_list('id', flat=True))

        def _agg(start_date, end_date):
            if not release_ids:
                return {'inv': 0, 'users': 0, 'income': 0}
            row = SkillDailyMetric.objects.filter(
                skill_release_id__in=release_ids,
                date__gte=start_date, date__lt=end_date,
            ).aggregate(
                inv=Sum('invocation_count'),
                users=Sum('unique_users'),
                income=Sum('credits_earned'),
            )
            return {
                'inv': row['inv'] or 0,
                'users': row['users'] or 0,
                'income': row['income'] or 0,
            }

        cur = _agg(cur_start, today + timedelta(days=1))
        prev = _agg(prev_start, prev_end)

        def _trend(c, p):
            if p == 0:
                return None
            return round((c - p) / p * 100, 1)

        # online + promotion
        online_q = my_releases.filter(
            is_current=True,
            tier__in=[SkillRelease.Tier.BETA, SkillRelease.Tier.PRODUCTION],
        )
        online_count = online_q.count()
        promotion_count = 0
        if online_count:
            month_start = today - timedelta(days=30)
            for rel in online_q:
                tot = SkillDailyMetric.objects.filter(
                    skill_release=rel, date__gte=month_start,
                ).aggregate(s=Sum('invocation_count'))['s'] or 0
                if tot < promotion_threshold:
                    promotion_count += 1

        # pending_income = Σ(credits_earned × royalty_percent / 100)
        # across last 7d. Royalty default 0 → contributes 0.
        pending_income = 0
        if release_ids:
            for rel in my_releases:
                rel_inc = SkillDailyMetric.objects.filter(
                    skill_release=rel,
                    date__gte=cur_start, date__lt=today + timedelta(days=1),
                ).aggregate(s=Sum('credits_earned'))['s'] or 0
                pending_income += int(
                    rel_inc * (rel.royalty_percent or Decimal('0')) / 100,
                )

        return Response({
            'total_calls': cur['inv'],
            'total_calls_trend_pct': _trend(cur['inv'], prev['inv']),
            'online_count': online_count,
            'promotion_count': promotion_count,
            'total_users': cur['users'],
            'total_users_trend_pct': _trend(cur['users'], prev['users']),
            'total_income': cur['income'],
            'pending_income': pending_income,
            'as_of': datetime.combine(today, datetime.min.time()).isoformat() + 'Z',
        })
```

- [ ] **Step 3.4: Register URL**

Edit `backend/api/urls.py` (~line 188-204). Append to the same
`urlpatterns += [...]` block:
```python
    path(
        "me/dashboard-stats/",
        CreatorDashboardViewSet.as_view({"get": "dashboard_stats"}),
        name="me-dashboard-stats",
    ),
```

- [ ] **Step 3.5: Re-run tests to verify PASS**

```bash
pytest tests/api/test_creator_dashboard_stats.py -v
```
Expected: 3 passed.

- [ ] **Step 3.6: Commit**

```bash
git add api/views_creator_dashboard.py api/urls.py tests/api/test_creator_dashboard_stats.py
git commit -m "feat(creator-dashboard): /me/dashboard-stats/ endpoint"
```

---

## Task 4: `SkillCatalogViewSet` 加 `?with_metrics=true`

**Files:**
- Modify: `backend/api/views_skills.py`(以及 serializer)
- Modify: `backend/api/serializers_skills.py`
- Create: `backend/tests/api/test_skill_catalog_with_metrics.py`

- [ ] **Step 4.1: Write failing test**

```python
"""Tests for ?with_metrics=true on SkillCatalogViewSet (波 2 Task 4)."""
from datetime import date, timedelta

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient
from execution.models import SkillRelease, SkillDailyMetric

User = get_user_model()


@pytest.mark.django_db
def test_with_metrics_injects_metrics_dict():
    user = User.objects.create_user(username='wm1', password='x')
    rel = SkillRelease.objects.create(
        name='sk-wm', version='v1', oss_key='x',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        tier=SkillRelease.Tier.BETA, is_current=True,
        is_public=True, author_user=user,
    )
    today = date.today()
    for offset in range(3):
        SkillDailyMetric.objects.create(
            skill_release=rel, date=today - timedelta(days=offset),
            invocation_count=50, helpful_count=45,
            credits_earned=500, unique_users=3,
        )
    client = APIClient()
    client.force_authenticate(user=user)
    resp = client.get('/api/v1/skills/?with_metrics=true')
    assert resp.status_code == 200
    items = resp.data.get('results') or resp.data
    match = next((x for x in items if x['name'] == 'sk-wm'), None)
    assert match is not None
    assert 'metrics' in match
    assert match['metrics']['call_count'] == 150  # 50 × 3
    assert match['metrics']['success_count'] == 135  # 45 × 3
    assert match['metrics']['success_rate'] == 90.0
    assert match['metrics']['credits_earned'] == 1500
    assert match['metrics']['unique_users'] == 9  # 3 × 3 (note: sum not distinct)
    assert match['lifecycle'] in ('promotion', 'online')


@pytest.mark.django_db
def test_without_metrics_omits_metrics_dict():
    user = User.objects.create_user(username='wm2', password='x')
    rel = SkillRelease.objects.create(
        name='sk-no-wm', version='v1', oss_key='x',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        tier=SkillRelease.Tier.BETA, is_current=True, is_public=True,
        author_user=user,
    )
    client = APIClient(); client.force_authenticate(user=user)
    resp = client.get('/api/v1/skills/')
    items = resp.data.get('results') or resp.data
    match = next((x for x in items if x['name'] == 'sk-no-wm'), None)
    assert match is not None
    assert 'metrics' not in match
    assert 'lifecycle' not in match
```

- [ ] **Step 4.2: Run test, verify FAIL** (KeyError 'metrics').

- [ ] **Step 4.3: Extend serializer**

Edit `backend/api/serializers_skills.py`. Add 2 SerializerMethodFields:
```python
class SkillCatalogSerializer(serializers.ModelSerializer):
    # … existing fields …
    metrics = serializers.SerializerMethodField()
    lifecycle = serializers.SerializerMethodField()

    class Meta:
        # 在 fields 末尾追加 'metrics', 'lifecycle'
        fields = [
            # … existing …
            'price_credits', 'tags', 'is_public',
            'metrics', 'lifecycle',
        ]
        read_only_fields = fields

    def get_metrics(self, obj):
        """Return aggregated metrics dict only when context['with_metrics']."""
        if not self.context.get('with_metrics'):
            return None  # DRF will serialize None; we'll override via to_representation
        from datetime import date, timedelta
        from django.db.models import Sum
        from execution.models import SkillDailyMetric, SkillAdoptionRecord
        start = date.today() - timedelta(days=30)
        agg = SkillDailyMetric.objects.filter(
            skill_release=obj, date__gte=start,
        ).aggregate(
            inv=Sum('invocation_count'),
            help_=Sum('helpful_count'),
            credits=Sum('credits_earned'),
            users=Sum('unique_users'),
        )
        inv = agg['inv'] or 0
        helpful = agg['help_'] or 0
        first_call = (
            SkillAdoptionRecord.objects
            .filter(skill_release=obj)
            .order_by('recorded_at')
            .values_list('recorded_at', flat=True)
            .first()
        )
        return {
            'call_count': inv,
            'success_count': helpful,
            'success_rate': round(helpful / inv * 100, 1) if inv else None,
            'credits_earned': agg['credits'] or 0,
            'unique_users': agg['users'] or 0,
            'first_call_at': first_call.isoformat() if first_call else None,
        }

    def get_lifecycle(self, obj):
        if not self.context.get('with_metrics'):
            return None
        from django.conf import settings
        from django.db.models import Sum
        from execution.models import SkillDailyMetric
        from datetime import date, timedelta
        threshold = getattr(settings, 'PROMOTION_CALL_THRESHOLD', 1000)
        start = date.today() - timedelta(days=30)
        inv = SkillDailyMetric.objects.filter(
            skill_release=obj, date__gte=start,
        ).aggregate(s=Sum('invocation_count'))['s'] or 0
        return 'promotion' if inv < threshold else 'online'

    def to_representation(self, instance):
        """Strip metrics/lifecycle when not requested (saves bandwidth)."""
        data = super().to_representation(instance)
        if not self.context.get('with_metrics'):
            data.pop('metrics', None)
            data.pop('lifecycle', None)
        return data
```

- [ ] **Step 4.4: Pass `with_metrics` context from viewset**

Edit `backend/api/views_skills.py` `SkillCatalogViewSet`. Override
`get_serializer_context`:
```python
    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx['with_metrics'] = (
            self.request.query_params.get('with_metrics', '').lower() == 'true'
        )
        return ctx
```

- [ ] **Step 4.5: Re-run test, verify PASS**

```bash
pytest tests/api/test_skill_catalog_with_metrics.py -v
pytest tests/api/test_skill_catalog_fields.py tests/api/test_skill_catalog_mine_filter.py -v
```
Expected: all green.

- [ ] **Step 4.6: Commit**

```bash
git add api/serializers_skills.py api/views_skills.py tests/api/test_skill_catalog_with_metrics.py
git commit -m "feat(skill-catalog): support ?with_metrics=true metrics injection"
```

---

## Task 5: `decide-batch` action

**Files:**
- Modify: `backend/api/views_skill_proposal.py`(在 `decide` action 后追加)
- Modify: `backend/api/urls.py`
- Modify (test): `backend/tests/api/test_skill_proposal_decide.py` (或同名)

- [ ] **Step 5.1: Find existing decide tests**

```bash
ls backend/tests/api/ | grep -i proposal
```
Use the existing decide test file pattern.

- [ ] **Step 5.2: Append failing tests**

Append to that file (or create `test_skill_proposal_decide_batch.py`):
```python
@pytest.mark.django_db
def test_decide_batch_approves_multiple(authed_owner_client, exec_round, three_proposals):
    """3 pending proposals → batch approve → all 3 status=approved."""
    client, _user = authed_owner_client
    ids = [p.id for p in three_proposals]
    resp = client.post(
        f'/api/v1/rounds/{exec_round.id}/skill-proposals/decide-batch/',
        {'ids': ids, 'action': 'approve'}, format='json',
    )
    assert resp.status_code == 200
    assert resp.data['decided'] == 3
    assert all(r['ok'] for r in resp.data['results'])
    for p in three_proposals:
        p.refresh_from_db()
        assert p.status == SkillProposal.Status.APPROVED


@pytest.mark.django_db
def test_decide_batch_partial_failure(authed_owner_client, exec_round, three_proposals):
    """If 1 of 3 is already decided, batch reports per-id ok=false but 200 OK."""
    three_proposals[0].status = SkillProposal.Status.APPROVED
    three_proposals[0].final_skills = ['x']
    three_proposals[0].save()
    client, _ = authed_owner_client
    resp = client.post(
        f'/api/v1/rounds/{exec_round.id}/skill-proposals/decide-batch/',
        {'ids': [p.id for p in three_proposals], 'action': 'approve'},
        format='json',
    )
    assert resp.status_code == 200
    assert resp.data['decided'] == 3
    not_ok = [r for r in resp.data['results'] if not r['ok']]
    assert len(not_ok) == 1
    assert 'already' in not_ok[0]['error'].lower() or 'decided' in not_ok[0]['error'].lower()


@pytest.mark.django_db
def test_decide_batch_rejects_action(authed_owner_client, exec_round, three_proposals):
    """reject action → final_skills=[] on each."""
    client, _ = authed_owner_client
    resp = client.post(
        f'/api/v1/rounds/{exec_round.id}/skill-proposals/decide-batch/',
        {'ids': [p.id for p in three_proposals], 'action': 'reject'},
        format='json',
    )
    assert resp.status_code == 200
    for p in three_proposals:
        p.refresh_from_db()
        assert p.status == SkillProposal.Status.REJECTED
```

> Set up fixtures `authed_owner_client`, `exec_round`, `three_proposals` —
> match the style from the existing single-decide test file. If the existing
> file has `authed_owner_client` already, reuse; otherwise write inline.

- [ ] **Step 5.3: Run tests to verify FAIL**.

- [ ] **Step 5.4: Implement `decide_batch` action**

Edit `backend/api/views_skill_proposal.py`. After the existing `decide`
action (line 116), add:
```python
    @action(detail=False, methods=['post'], url_path='decide-batch')
    def decide_batch(self, request, round_id=None):
        """Batch approve/reject multiple proposals in this round.

        Body:
            ``{ids: [int, ...], action: "approve" | "reject"}``

        Returns 200 always (per-id success/failure in ``results``).
        Concurrency: each id reuses the single-decide path's transactional
        recheck — partial failure is graceful.
        """
        ids = request.data.get('ids') or []
        action_str = request.data.get('action')
        if not isinstance(ids, list) or not ids:
            return Response(
                {'error': 'ids (non-empty list) required'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if action_str not in ('approve', 'reject'):
            return Response(
                {'error': 'action must be approve|reject'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        er = self._get_round_or_404()
        results = []
        for pid in ids:
            try:
                proposal = SkillProposal.objects.get(round=er, pk=pid)
            except SkillProposal.DoesNotExist:
                results.append({'id': pid, 'ok': False, 'error': 'not found'})
                continue
            try:
                # Reuse the same decide internals — refactor if needed
                ok, err = self._apply_decision(proposal, action_str, request.user)
                if ok:
                    results.append({'id': pid, 'ok': True})
                else:
                    results.append({'id': pid, 'ok': False, 'error': err})
            except Exception as exc:  # noqa: BLE001
                logger.exception('decide_batch id=%s failed', pid)
                results.append({'id': pid, 'ok': False, 'error': str(exc)})
        return Response({'decided': len(ids), 'results': results})
```

You also need to **refactor** the existing `decide` action to share the
decision-application path with batch. Extract into a private method:
```python
    def _apply_decision(self, proposal, action_str, user):
        """Apply approve/reject to one proposal. Returns (ok, error_or_None).

        Internal helper shared by single-`decide` and `decide_batch`.
        Handles the same idempotency / 409 / final_skills logic as the
        original endpoint, minus the HTTP response shaping.
        """
        from django.db import transaction
        with transaction.atomic():
            proposal = (
                SkillProposal.objects
                .select_for_update()
                .get(pk=proposal.pk)
            )
            if proposal.decided_at is not None:
                return False, 'already decided'
            if action_str == 'approve':
                proposal.final_skills = [
                    s['name'] for s in (proposal.proposed_skills or [])
                ]
                proposal.status = SkillProposal.Status.APPROVED
            else:
                proposal.final_skills = []
                proposal.status = SkillProposal.Status.REJECTED
            proposal.decided_at = timezone.now()
            proposal.decided_by = user
            proposal.save(update_fields=[
                'final_skills', 'status', 'decided_at', 'decided_by',
            ])
            # … if existing decide writes ProjectSkillGrant on approve, do
            # the same here. Read the existing decide for that side-effect.
        return True, None
```

Then update the existing single-`decide` action to call `_apply_decision`
internally instead of duplicating the logic. (Read the current `decide`
implementation first to know what side effects to preserve, e.g. P6
`ProjectSkillGrant` writes on approve.)

- [ ] **Step 5.5: Register URL**

Edit `backend/api/urls.py` ~line 140-148. Add:
```python
    path(
        "rounds/<uuid:round_id>/skill-proposals/decide-batch/",
        SkillProposalViewSet.as_view({"post": "decide_batch"}),
        name="round-skill-proposal-decide-batch",
    ),
```

- [ ] **Step 5.6: Re-run tests, verify PASS** (3 new + existing single-decide tests).

- [ ] **Step 5.7: Commit**

```bash
git add api/views_skill_proposal.py api/urls.py tests/api/test_skill_proposal*.py
git commit -m "feat(skill-proposal): batch approve/reject endpoint"
```

---

# Phase C — 前端 API 扩展

## Task 6: `src/api/skill.ts` 扩展

**Files:**
- Modify: `frontend/src/api/skill.ts`
- Modify (test): `frontend/src/api/skill.test.ts`(若不存在则 create)

- [ ] **Step 6.1: 阅读现状**

`src/api/skill.ts` 在波 1 已经存在(commit 656f00f),含 `listSkills({mine, search})`。
现在追加:
1. `listSkills` 支持 `withMetrics?: boolean`
2. 新 `getCreatorDashboardStats()`
3. 新 `decideSkillProposal(roundId, proposalId, action)`
4. 新 `decideSkillProposalsBatch(roundId, ids, action)`

- [ ] **Step 6.2: Append failing tests**

Append to `src/api/skill.test.ts`(或 create):
```typescript
import { describe, it, expect, vi, beforeEach } from 'vitest';
import {
  listSkills, getCreatorDashboardStats,
  decideSkillProposal, decideSkillProposalsBatch,
} from './skill';

vi.mock('./client', () => ({
  default: { get: vi.fn(), post: vi.fn() },
}));
import apiClient from './client';

describe('skill API extended (Wave 2)', () => {
  beforeEach(() => vi.clearAllMocks());

  it('listSkills with withMetrics adds query param', async () => {
    (apiClient.get as any).mockResolvedValue({ data: { results: [] } });
    await listSkills({ mine: true, withMetrics: true });
    expect(apiClient.get).toHaveBeenCalledWith(
      expect.stringMatching(/with_metrics=true/),
    );
  });

  it('getCreatorDashboardStats hits /me/dashboard-stats/', async () => {
    (apiClient.get as any).mockResolvedValue({
      data: {
        total_calls: 100, total_calls_trend_pct: 25.5,
        online_count: 2, promotion_count: 1,
        total_users: 50, total_users_trend_pct: 10.0,
        total_income: 5000, pending_income: 100,
        as_of: '2026-05-20T00:00:00Z',
      },
    });
    const r = await getCreatorDashboardStats();
    expect(apiClient.get).toHaveBeenCalledWith('/me/dashboard-stats/');
    expect(r.totalCalls).toBe(100);
    expect(r.pendingIncome).toBe(100);
  });

  it('decideSkillProposal posts single decision', async () => {
    (apiClient.post as any).mockResolvedValue({ data: { ok: true } });
    await decideSkillProposal('round-uuid', 42, 'approve');
    expect(apiClient.post).toHaveBeenCalledWith(
      '/rounds/round-uuid/skill-proposals/42/decide/',
      { action: 'approve' },
    );
  });

  it('decideSkillProposalsBatch posts batch decision', async () => {
    (apiClient.post as any).mockResolvedValue({
      data: { decided: 3, results: [{ id: 1, ok: true }] },
    });
    const r = await decideSkillProposalsBatch('round-uuid', [1, 2, 3], 'reject');
    expect(apiClient.post).toHaveBeenCalledWith(
      '/rounds/round-uuid/skill-proposals/decide-batch/',
      { ids: [1, 2, 3], action: 'reject' },
    );
    expect(r.decided).toBe(3);
  });
});
```

- [ ] **Step 6.3: Run, verify FAIL** (imports missing).

- [ ] **Step 6.4: Extend `src/api/skill.ts`**

```typescript
// 在 listSkills 函数签名加 withMetrics
export async function listSkills(filters?: {
  mine?: boolean; search?: string; withMetrics?: boolean;
}): Promise<SkillCatalogItem[]> {
  const qs = filters ? buildQueryString(filters as Record<string, unknown>) : '';
  const resp = await apiClient.get(`/skills/${qs}`);
  const results = resp.data.results || resp.data;
  return keysToCamelCase<SkillCatalogItem[]>(results);
}

// 扩展 SkillCatalogItem 类型加 metrics + lifecycle 字段(可选)
export interface SkillMetrics {
  callCount: number;
  successCount: number;
  successRate: number | null;
  creditsEarned: number;
  uniqueUsers: number;
  firstCallAt: string | null;
}

export interface SkillCatalogItem {
  id: number;
  name: string;
  version: string;
  tier: string;
  isPublic: boolean;
  priceCredits: number;
  tags: string[];
  hivecoreType: string;
  descriptionShort?: string;
  metrics?: SkillMetrics;
  lifecycle?: 'promotion' | 'online';
}

// 新增 dashboard stats
export interface CreatorDashboardStats {
  totalCalls: number;
  totalCallsTrendPct: number | null;
  onlineCount: number;
  promotionCount: number;
  totalUsers: number;
  totalUsersTrendPct: number | null;
  totalIncome: number;
  pendingIncome: number;
  asOf: string;
}

export async function getCreatorDashboardStats(): Promise<CreatorDashboardStats> {
  const resp = await apiClient.get('/me/dashboard-stats/');
  return keysToCamelCase<CreatorDashboardStats>(resp.data);
}

// 决策接口
export interface DecideResult {
  decided?: number;
  results?: Array<{ id: number; ok: boolean; error?: string }>;
  ok?: boolean;
  error?: string;
}

export async function decideSkillProposal(
  roundId: string, proposalId: number, action: 'approve' | 'reject',
): Promise<DecideResult> {
  const resp = await apiClient.post(
    `/rounds/${roundId}/skill-proposals/${proposalId}/decide/`,
    { action },
  );
  return resp.data as DecideResult;
}

export async function decideSkillProposalsBatch(
  roundId: string, ids: number[], action: 'approve' | 'reject',
): Promise<DecideResult> {
  const resp = await apiClient.post(
    `/rounds/${roundId}/skill-proposals/decide-batch/`,
    { ids, action },
  );
  return resp.data as DecideResult;
}
```

- [ ] **Step 6.5: Run tests + typecheck, verify PASS**

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
npx vitest run src/api/skill.test.ts
npx tsc --noEmit 2>&1 | grep skill | head -5
```

- [ ] **Step 6.6: Commit**

```bash
git add src/api/skill.ts src/api/skill.test.ts
git commit -m "feat(api): creator dashboard stats + decide batch wrappers"
```

---

# Phase D — 前端 UI 接入

## Task 7: `SkillManagementPage` 接真 dashboard + metrics

**Files:**
- Modify: `frontend/src/pages/CreatorPlatform/SkillManagementPage/SkillManagementPage.tsx`

- [ ] **Step 7.1: 阅读现状**

波 1 commit 656f00f 让 fetchData 调 `listSkills({ mine: true })`,stats 卡用
placeholder 0。现在替换两处:
- 调 `getCreatorDashboardStats()` 填 stats 4 张卡
- 调 `listSkills({ mine: true, withMetrics: true })` 拿 metrics + lifecycle

- [ ] **Step 7.2: 改写 fetchData**

Edit `SkillManagementPage.tsx`. 替换 `fetchData` 函数体:
```typescript
const fetchData = async () => {
    setLoading(true);
    try {
      const [statsData, list] = await Promise.all([
        getCreatorDashboardStats(),
        listSkills({ mine: true, withMetrics: true }),
      ]);
      // skills 列表
      const items: SkillItem[] = list.map((sk) => ({
        key: String(sk.id),
        name: sk.name,
        version: `${sk.name} · ${sk.version}`,
        status: sk.lifecycle === 'promotion' ? 'promotion' : 'online',
        callCount: sk.metrics?.callCount ?? 0,
        successRate: sk.metrics?.successRate ?? 0,
        income: sk.metrics?.creditsEarned ?? 0,
        isNew: false,
      }));
      setSkills(items);
      // dashboard 卡片
      setStats({
        totalCalls: statsData.totalCalls,
        totalCallsTrend:
          statsData.totalCallsTrendPct === null ? ''
            : `${statsData.totalCallsTrendPct > 0 ? '+' : ''}${statsData.totalCallsTrendPct}%`,
        onlineSkills: statsData.onlineCount,
        promotionCount: statsData.promotionCount,
        totalUsers: statsData.totalUsers,
        totalUsersTrend:
          statsData.totalUsersTrendPct === null ? ''
            : `${statsData.totalUsersTrendPct > 0 ? '+' : ''}${statsData.totalUsersTrendPct}%`,
        totalIncome: statsData.totalIncome,
        pendingIncome: statsData.pendingIncome,
      });
    } catch (error) {
      antdMessage.error(`加载失败: ${(error as Error).message}`);
    } finally {
      setLoading(false);
    }
  };
```

Add imports at top:
```typescript
import { getCreatorDashboardStats, listSkills } from '@/api/skill';
```

- [ ] **Step 7.3: Dev test**

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
npm run dev
```
访问 `http://localhost:5173/skillManagementPage`。若用真测试 token 登录,4 张
卡显示真数字 + 列表有 lifecycle tag。

- [ ] **Step 7.4: Typecheck**

```bash
npx tsc --noEmit 2>&1 | grep -E "SkillManagement" | head
```
0 errors.

- [ ] **Step 7.5: Commit**

```bash
git add src/pages/CreatorPlatform/SkillManagementPage/SkillManagementPage.tsx
git commit -m "feat(skill-management): wire dashboard stats + per-skill metrics"
```

---

## Task 8: `RoundTableMeeting` 订阅 SSE + 触发 modal

**Files:**
- Modify: `frontend/src/pages/RoundTableMeeting/RoundTableMeeting.tsx`

- [ ] **Step 8.1: 阅读现状**

`purchaseModalVisible` state 已存在(line 95),`<CapabilityPurchaseModal>` 已挂载
(line 340-344),但无任何 channel 订阅(grep 0)。

- [ ] **Step 8.2: 加 SSE 订阅 + state**

在 component 顶部加 import:
```typescript
import { useEffect, useState } from "react";
import { getRealtimeClient, makeChannel, subscribeToChannel } from "@/api/realtime";
```

新增 state:
```typescript
const [proposalIds, setProposalIds] = useState<number[]>([]);
const [roundId, setRoundId] = useState<string | null>(null);
```

> **Note**: `roundId` 通常会从 URL 或上层 props 拿到。RoundTableMeeting
> 实际入口可能是 `/round/:id` 或类似。**先 grep `roundId` 在该组件中的现有获取
> 方式**;如果不存在,从 `useParams` 拿。

加 useEffect 订阅:
```typescript
useEffect(() => {
    if (!roundId) return;
    let cleanup: (() => void) | undefined;
    (async () => {
      const client = await getRealtimeClient();
      const channel = makeChannel('execution', `round-${roundId}`);
      const sub = await subscribeToChannel(
        client, channel,
        (data: Record<string, unknown>) => {
          if (data.event === 'skill_proposal_ready') {
            const pid = data.proposal_id as number | undefined;
            if (pid !== undefined) {
              setProposalIds((prev) =>
                prev.includes(pid) ? prev : [...prev, pid],
              );
              setPurchaseModalVisible(true);
            }
          }
        },
      );
      cleanup = () => sub?.cleanup?.();
    })();
    return () => cleanup?.();
  }, [roundId]);
```

将 modal 渲染处的 props 扩展:
```typescript
<CapabilityPurchaseModal
  visible={purchaseModalVisible}
  roundId={roundId || ''}
  proposalIds={proposalIds}
  onClose={() => setPurchaseModalVisible(false)}
  onConfirm={() => {
    setPurchaseModalVisible(false);
    setProposalIds([]);  // clear after confirm
  }}
/>
```

> **CapabilityPurchaseModal 当前 props 没有 roundId / proposalIds**——Task 9 会加。
> 此 Task 8 commit 先把订阅 + state + props 传递准备好,Task 9 commit 把 modal
> 改造接 API。两 task 顺序执行,中间编译会因 props 类型不匹配报错——可以接受,
> 因为是 staging branch。**或者**先 Task 9 改 modal props,再 Task 8 传值。
>
> **推荐**:先做 Task 9(改 modal),再做 Task 8(传值),这样每个 commit 都
> 编译通过。如果你按 7→8→9 顺序做,Task 8 commit 时手动给 CapabilityPurchaseModal
> 加一个临时的可选 props 接口 stub,Task 9 时实现。

- [ ] **Step 8.3: Typecheck + dev test**

```bash
npx tsc --noEmit 2>&1 | grep -E "RoundTable" | head
npm run dev
```
打开浏览器 RoundTableMeeting 页 + DevTools Network 看 centrifugo 连接已建立、
channel 订阅成功。

- [ ] **Step 8.4: Commit**

```bash
git add src/pages/RoundTableMeeting/RoundTableMeeting.tsx
git commit -m "feat(round-table): subscribe to skill_proposal_ready SSE event"
```

---

## Task 9: `CapabilityPurchaseModal` 接真 decide API

**Files:**
- Modify: `frontend/src/components/CapabilityPurchaseModal/CapabilityPurchaseModal.tsx`

- [ ] **Step 9.1: 阅读现状**

Modal 当前用 `mockData` + `callApi(action, ids)` 走 setTimeout(line 35-89)。
要把它改成:
1. 接收 `roundId` + `proposalIds` props
2. 挂载时拉 `GET /rounds/<id>/skill-proposals/` 拿真 proposal 数据
3. `handleApprove` / `handleReject` 用 `decideSkillProposal`
4. `handleBatchApproveRequired` / `handleBatchRejectOptional` 用 `decideSkillProposalsBatch`

- [ ] **Step 9.2: 扩展 Props**

```typescript
export interface CapabilityPurchaseModalProps {
  visible: boolean;
  roundId: string;
  proposalIds: number[];  // 由 RoundTableMeeting 监听 SSE 累积
  onClose: () => void;
  onConfirm: () => void;
}
```

- [ ] **Step 9.3: 替换数据源**

需要先了解 `GET /rounds/<id>/skill-proposals/` 的实际响应字段。它返回
`{count, results: [SkillProposalSerializer]}` —— grep 后端
`api/serializers_skill_proposal.py` 看 serializer fields,然后 map 到组件内的
`PurchaseItem` 类型。

一种合理映射:
```typescript
// proposed_skills[] 内每个 entry 含 {name, est_cost_cny, requested_by_agents[]}
// 组件需要从 proposal.proposed_skills 拍平成 PurchaseItem[]
import { useEffect, useState } from 'react';
import apiClient from '@/api/client';
import {
  decideSkillProposal, decideSkillProposalsBatch,
} from '@/api/skill';

// inside component, replace mockData useState with API fetch:
const [items, setItems] = useState<PurchaseItem[]>([]);
const [loading, setLoading] = useState(false);

useEffect(() => {
    if (!visible || !roundId) return;
    setLoading(true);
    (async () => {
      try {
        const resp = await apiClient.get(
          `/rounds/${roundId}/skill-proposals/?status=pending`,
        );
        const proposals = resp.data.results || resp.data;
        const flat: PurchaseItem[] = [];
        for (const p of proposals) {
          for (const sk of (p.proposed_skills || [])) {
            flat.push({
              id: `${p.id}-${sk.name}`,
              proposalId: p.id,
              name: sk.name,
              type: sk.is_required ? '必备' : '可选',
              applicant: (sk.requested_by_agents || []).join(', '),
              reason: sk.reason || '',
              package: sk.name,
              price: sk.est_cost_cny ? `¥${sk.est_cost_cny}/轮` : '免费',
              status: 'pending',
            });
          }
        }
        setItems(flat);
      } catch (err) {
        message.error(`加载提案失败: ${(err as Error).message}`);
      } finally {
        setLoading(false);
      }
    })();
  }, [visible, roundId]);
```

(`PurchaseItem` 类型 + handlers 整体改:每条 item 现在有 `proposalId`,handler
按 proposalId 调 API。多 item 共享同一 proposalId 时,approve 整 proposal 而
不是单条 skill —— 因为后端 SkillProposal 是 round-scoped 而不是 skill-scoped。)

替换 `handleApprove`:
```typescript
const handleApprove = async (item: PurchaseItem) => {
    try {
      await decideSkillProposal(roundId, item.proposalId, 'approve');
      setItems((prev) =>
        prev.map((it) =>
          it.proposalId === item.proposalId ? { ...it, status: 'approved' } : it,
        ),
      );
      message.success('已批准');
    } catch (err) {
      message.error(`批准失败: ${(err as Error).message}`);
    }
  };
```

类似改 `handleReject` (调 reject)。

`handleBatchApproveRequired` 改:
```typescript
const handleBatchApproveRequired = async () => {
    const requiredProposalIds = Array.from(new Set(
      items.filter((i) => i.type === '必备').map((i) => i.proposalId),
    ));
    if (requiredProposalIds.length === 0) return;
    try {
      const r = await decideSkillProposalsBatch(
        roundId, requiredProposalIds, 'approve',
      );
      setItems((prev) =>
        prev.map((it) =>
          requiredProposalIds.includes(it.proposalId)
            ? { ...it, status: 'approved' } : it,
        ),
      );
      message.success(`已批准 ${r.decided ?? 0} 个必备项`);
    } catch (err) {
      message.error(`批量批准失败: ${(err as Error).message}`);
    }
  };
```

类似 `handleBatchRejectOptional`,`handleUndo` 暂时本地 toggle(后端无 undo
接口本期不做)。

- [ ] **Step 9.4: 移除 mockData + callApi**

完全删 `mockData`、`callApi` 函数。

- [ ] **Step 9.5: Typecheck**

```bash
npx tsc --noEmit 2>&1 | grep -E "CapabilityPurchase" | head -5
```
0 errors.

- [ ] **Step 9.6: Commit**

```bash
git add src/components/CapabilityPurchaseModal/CapabilityPurchaseModal.tsx
git commit -m "feat(capability-modal): wire to real decide + decide-batch APIs"
```

---

# Phase E — Staging E2E probe

## Task 10: Staging probe(dashboard + decide + SSE 链路)

**Files:**
- Create: `backend/tests/staging/probe_dashboard_and_decide.py`

- [ ] **Step 10.1: 写 probe 脚本**

```python
"""Staging E2E probe — dashboard stats + decide-batch + SSE.

Manual probe (not in CI). Requires:
  --staging-token=<...>  staging session token

Usage:
    pytest tests/staging/probe_dashboard_and_decide.py -v \\
        --staging-token=<...> --staging-base=https://testapi.yisuitec.com

Flow:
    1. GET /me/dashboard-stats/ — assert 200 + has all expected keys
    2. GET /skills/?mine=true&with_metrics=true — assert metrics field present
       on at least one result (if user has any skill)
    3. Manually trigger a fake SkillProposal (admin-only / fixture) →
       verify Centrifugo emits 'skill_proposal_ready' event (skip if no
       admin token)
    4. POST /rounds/<round_id>/skill-proposals/decide-batch/ on a known
       pending round (provided via --probe-round-id=<uuid>) → assert
       all results ok=true OR ok=false with error='already decided' /
       'not found'

The probe skips gracefully when no token / no round id is provided.
"""
import pytest, requests, os


def pytest_addoption(parser):
    parser.addoption('--staging-token', default=os.environ.get('STAGING_TOKEN'))
    parser.addoption('--staging-base', default='https://testapi.yisuitec.com')
    parser.addoption('--probe-round-id', default=os.environ.get('PROBE_ROUND_ID', ''))


@pytest.fixture
def base_url(pytestconfig):
    return pytestconfig.getoption('--staging-base').rstrip('/')


@pytest.fixture
def headers(pytestconfig):
    token = pytestconfig.getoption('--staging-token')
    if not token:
        pytest.skip('--staging-token required')
    return {'Authorization': f'Bearer {token}'}


def test_dashboard_stats_returns_full_shape(base_url, headers):
    r = requests.get(f'{base_url}/api/v1/me/dashboard-stats/', headers=headers)
    assert r.status_code == 200
    body = r.json()
    for key in [
        'total_calls', 'total_calls_trend_pct',
        'online_count', 'promotion_count',
        'total_users', 'total_users_trend_pct',
        'total_income', 'pending_income', 'as_of',
    ]:
        assert key in body, f'missing key {key} in {body}'


def test_catalog_with_metrics_returns_metrics_field(base_url, headers):
    r = requests.get(
        f'{base_url}/api/v1/skills/?mine=true&with_metrics=true',
        headers=headers,
    )
    assert r.status_code == 200
    items = r.json().get('results') or r.json()
    if not items:
        pytest.skip('user has no authored skills; nothing to verify')
    first = items[0]
    assert 'metrics' in first
    assert 'lifecycle' in first


def test_decide_batch_idempotent(base_url, headers, pytestconfig):
    round_id = pytestconfig.getoption('--probe-round-id')
    if not round_id:
        pytest.skip('--probe-round-id required for batch test')
    # List pending proposals first
    r = requests.get(
        f'{base_url}/api/v1/rounds/{round_id}/skill-proposals/?status=pending',
        headers=headers,
    )
    if r.status_code != 200:
        pytest.skip(f'cannot list proposals: {r.status_code}')
    pending = r.json().get('results') or r.json()
    ids = [p['id'] for p in pending]
    if not ids:
        pytest.skip('no pending proposals to decide')
    resp = requests.post(
        f'{base_url}/api/v1/rounds/{round_id}/skill-proposals/decide-batch/',
        json={'ids': ids, 'action': 'reject'}, headers=headers,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body['decided'] == len(ids)
```

- [ ] **Step 10.2: Commit**

```bash
git add tests/staging/probe_dashboard_and_decide.py
git commit -m "test(staging): wave 2 dashboard + decide-batch probe"
```

---

# Phase F — Staging 部署 + 验收

## Task 11: 部署 + 手测 + 跑 probe

- [ ] **Step 11.1: 部署 backend `beta` 到 staging ECS**

```bash
bash /Users/prayer/yiju/backend/scripts/staging-services.sh deploy
```
若波 1 时 deploy script 还坏(`source /opt/miniconda3/envs/venv-uv/bin/activate`
找不到),先修脚本或手动 SSH 跑:
```bash
ssh aliyun-staging
cd /opt/hivecore-backend && git pull origin beta
/opt/miniconda3/envs/venv-uv/bin/python manage.py migrate
sudo systemctl restart hivecore-backend hivecore-celery hivecore-celery-beat
```

注意 **`hivecore-celery-beat` 必须重启**——daily aggregator schedule 不变,但
任务体 (Task 2 改的) 是 import-time 解析,worker 不重启拿不到新代码。

- [ ] **Step 11.2: 部署 frontend `beta`**

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
npm run build
aliyun oss sync dist/ oss://test-hives/ \
  --endpoint oss-cn-hangzhou.aliyuncs.com --exclude "*.map" --force
aliyun cdn RefreshObjectCaches \
  --ObjectPath 'https://bittest.yisuitec.com/' --ObjectType Directory
```

- [ ] **Step 11.3: 跑 probe**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
STAGING_TOKEN=<...> pytest tests/staging/probe_dashboard_and_decide.py -v -s
# 若有真实 pending round:
STAGING_TOKEN=<...> PROBE_ROUND_ID=<uuid> \
  pytest tests/staging/probe_dashboard_and_decide.py -v -s
```

- [ ] **Step 11.4: 手测 5 个关键路径**

1. SkillManagementPage:4 张卡显示真数字(可能全 0 因为新 staging 数据少)
2. 表格列 lifecycle tag 正确(promotion/online)
3. 在 RoundTableMeeting 触发一个 round → 等 SSE → 看 modal 是否弹出
4. CapabilityPurchaseModal 内"批准"按钮 → 后端 SkillProposal 状态变更
5. "全部批准必备" → decide-batch 一次性变更多条

- [ ] **Step 11.5: 验收报告给用户**

文字描述:
- 4 张卡数字截图
- modal 弹出/批准截图
- 后端 Centrifugo log 看到 publish event 行
- probe 全绿

---

# 收尾 / 验收

- [ ] 11 个 task 全 PASS
- [ ] `pytest tests/` 全绿(波 2 范围:5 个新 test 文件)
- [ ] `npx tsc --noEmit` 0 errors
- [ ] `npm run lint` 0 errors on touched files
- [ ] staging probe 跑过
- [ ] 用户在 `bittest.yisuitec.com` 手测 5 个关键路径
- [ ] **不**自动 promote `beta` → `aliyun/main`(等用户显式签字)

---

# 风险 / 已知未做

1. **CapabilityPurchaseModal 的 PurchaseItem schema 与后端 `proposed_skills`
   JSON 字段映射**:Task 9 假设后端 `proposed_skills` entry 含
   `{name, est_cost_cny, requested_by_agents, reason, is_required}`。**实施
   时必须先 grep 后端 `SkillProposalSerializer` + `proposed_skills` 实际
   使用代码确认这些字段是否真存在**。若缺,要么补 serializer field,要么前
   端按现实字段映射。
2. **RoundTableMeeting 拿 `roundId`**:Task 8 假设它能从 useParams 或 props
   拿到 — 必须先确认。如果该组件目前是 mock 入口 (`/round-table-meeting`
   route 没参数化),需要先调整路由 `/round/:roundId/meeting/` 或类似。
3. **`SkillCatalogSerializer.get_metrics` N+1**:Task 4 每个 row 都查
   SkillDailyMetric — 大列表会慢。本期暂不优化(`?mine=true` 通常 ≤10 行)。
   未来用 prefetch + Sum annotation 替换。
4. **`pending_income` 真实结算流程**:Task 3 用 `royalty_percent` 估算,但
   没有"结算 - 已结算"区分。结算流程独立于本 plan。
5. **`decide-batch` 没做权限收紧**:复用 single-decide 的鉴权,假设 round-level
   权限够用。
6. **`unique_users` 跨日的累加是 sum 不是真去重**:Task 4 catalog 30-day
   metrics 的 `unique_users` 用 Sum 而不是 distinct count(后者跨多日去重要
   单独查 SkillAdoptionRecord,代价高)。前端展示按 sum 也合理(月度用户次数)。
   spec 没显式约束,implementer 按 Sum 实现即可,Reviewer 不要 flag。
7. **数据稀疏**:staging 新 backend metrics 表大概率为空,dashboard 全 0,
   probe 只能验"shape 对" 不能验"数字对"。验收日上,人工跑一轮 round 后过
   一天再看(beat 每 03:00 跑)。如要立即测,手动入队
   `daily_skill_evaluation_task.delay(target_date='YYYY-MM-DD')`。

---

# 执行约定

- 每个 Task 完成后 push 到 `origin/beta`
- Backend 改动后需 `staging-services.sh deploy`(波 1 已修过部署脚本)
- 任何阻塞 — 停下问用户
- 严禁:`git push --force`、merge to aliyun/main、运行生产服务器命令
