# Supporter 解耦 + 双时长袋订阅模型 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把 supporter 从 tier 解耦为正交的"永久身份 flag",引入 `pro_expires_at` / `max_expires_at` 双时长袋(max 优先消费,max 延长时 pro 同步顺延),前后端定价对齐 ¥50/¥168/¥200,积分一次性发放永不过期。

**Architecture:** Tenant 模型删除 `tier` / `subscription_expires_at` / `last_monthly_grant_at` 三个字段,新增 `pro_expires_at` / `max_expires_at` 两个时间戳。`@property effective_tier` 派生当前权益档位。`tier_config` 把 supporter 的 4 个 flag 抽出为 `SUPPORTER_OVERLAY` overlay,通过 `get_effective_limits(tenant)` 在 base tier 之上叠加。支付回调按商品类型派发到不同时长袋,买 max 时 pro 同步顺延 N×30d。

**Tech Stack:** Django 5、PostgreSQL(RDS)、DRF、Celery(已有 task)、`dateutil.relativedelta`、`pytest-django`。

**Spec:** `docs/superpowers/specs/2026-04-26-supporter-tier-decoupling-design.md`

**部署策略**:所有 task 完成后**一次性发布**,不分阶段(spec Q10 决策)。Task 1 加字段 + 数据迁移,Task 10 删旧字段,中间 task 在新旧字段同时存在的阶段开发。开发过程在功能 branch 上完成,合并 + 部署一次到位。

---

## File Structure

**新建文件**:
- `tenants/migrations/0008_subscription_buckets.py` — 加 `pro_expires_at` / `max_expires_at` + 数据迁移 + 作废 pending 订单
- `tenants/migrations/0009_drop_legacy_tier_fields.py` — 删 `tier` / `subscription_expires_at` / `last_monthly_grant_at`
- `tenants/tests/test_effective_tier.py` — `Tenant` 派生属性单元测试
- `tenants/tests/test_tier_config.py` — `get_effective_limits` 单元测试
- `tenants/tests/test_wallet_grants.py` — 新发放函数单元测试
- `payments/tests/test_handle_subscription.py` — 支付回调集成测试
- `payments/tests/test_serializer_validation.py` — Serializer 校验测试
- `tests/test_migration_subscription_buckets.py` — Migration 数据正确性测试

**修改文件**:
- `tenants/models.py` — 删 Tier enum,加新字段,加 `@property`(分散在 Task 1/2/10)
- `tenants/tier_config.py` — 删 supporter,加 SUPPORTER_OVERLAY + `get_effective_limits`(Task 3)
- `tenants/wallet.py` — 替换 `grant_monthly_credits` → `grant_subscription_credits` + `grant_supporter_credits`(Task 4)
- `payments/views.py` — 重写 `_handle_subscription`(Task 5)
- `payments/serializers.py` — 改 `SUBSCRIPTION_PRICES` + supporter 校验(Task 6)
- `tenants/tasks.py` — 改写两个定时任务(Task 7)
- `tenants/guards.py` / `tenants/views.py` / `tenants/wallet.py` / `tenants/management/commands/init_wallets.py` / `execution/views.py` / `execution/mcp_server.py` / `api/views.py` / `api/services/s3_upload.py` / `admin_api/views.py` / `authentication/backends.py` — `.tier` 机械替换为 `.effective_tier`(Task 8)
- `tenants/views.py` 的 quota endpoint — 加新字段返回(Task 9)

---

## Task 1: 加双时长袋字段 + 数据迁移

**Files:**
- Modify: `tenants/models.py` (在已有 Tenant 模型上加字段)
- Create: `tenants/migrations/0008_subscription_buckets.py`
- Create: `tests/test_migration_subscription_buckets.py`

### Step 1: 写 migration 数据正确性的失败测试

Create `tests/test_migration_subscription_buckets.py`:

```python
"""Test data migration for subscription buckets refactor."""
from datetime import datetime, timezone
import pytest
from django.utils.timezone import make_aware

from django_test_migrations.contrib.unittest_case import MigratorTestCase

INTERNAL_TEST_PHONES = {
    '18721750957', '18893215779', '15312909181',
    '13966037203', '15715791177', '13390592386',
}


class TestSubscriptionBucketsMigration(MigratorTestCase):
    migrate_from = ('tenants', '0007_tenant_supporter_number')
    migrate_to = ('tenants', '0008_subscription_buckets')

    def prepare(self):
        User = self.old_state.apps.get_model('auth', 'User')
        Tenant = self.old_state.apps.get_model('tenants', 'Tenant')
        TenantMember = self.old_state.apps.get_model('tenants', 'TenantMember')
        PaymentOrder = self.old_state.apps.get_model('payments', 'PaymentOrder')

        # Internal test account (must remain max permanently)
        u_internal = User.objects.create(username='phone_13390592386')
        t_internal = Tenant.objects.create(
            name='internal', slug='internal', tier='pro',
            subscription_expires_at=None, api_key='k1',
        )
        TenantMember.objects.create(tenant=t_internal, user=u_internal, role='owner')

        # Normal pro tenant with expires_at set
        u_pro = User.objects.create(username='phone_18800001111')
        t_pro = Tenant.objects.create(
            name='pro_user', slug='pro-user', tier='pro',
            subscription_expires_at=make_aware(datetime(2026, 6, 1, 0, 0, 0)),
            api_key='k2',
        )
        TenantMember.objects.create(tenant=t_pro, user=u_pro, role='owner')

        # Free tenant
        u_free = User.objects.create(username='phone_18800002222')
        t_free = Tenant.objects.create(
            name='free_user', slug='free-user', tier='free',
            subscription_expires_at=None, api_key='k3',
        )
        TenantMember.objects.create(tenant=t_free, user=u_free, role='owner')

        # Pending payment order
        PaymentOrder.objects.create(
            tenant=t_pro, user=u_pro, order_no='HC_TEST_PENDING',
            amount_cny=29, amount_usd=4, exchange_rate='0.14',
            payment_method='alipay', order_type='subscription',
            status='pending', subscription_tier='pro', subscription_months=1,
            qr_code_url='https://example.com', expired_at=make_aware(datetime(2099, 1, 1)),
        )

    def test_internal_tenant_gets_far_future_max(self):
        Tenant = self.new_state.apps.get_model('tenants', 'Tenant')
        t = Tenant.objects.get(slug='internal')
        assert t.max_expires_at == make_aware(datetime(9999, 12, 31, 23, 59, 59))
        assert t.pro_expires_at is None

    def test_pro_tenant_migrates_to_pro_expires_at(self):
        Tenant = self.new_state.apps.get_model('tenants', 'Tenant')
        t = Tenant.objects.get(slug='pro-user')
        assert t.pro_expires_at == make_aware(datetime(2026, 6, 1, 0, 0, 0))
        assert t.max_expires_at is None

    def test_free_tenant_remains_null(self):
        Tenant = self.new_state.apps.get_model('tenants', 'Tenant')
        t = Tenant.objects.get(slug='free-user')
        assert t.pro_expires_at is None
        assert t.max_expires_at is None

    def test_pending_orders_cancelled(self):
        PaymentOrder = self.new_state.apps.get_model('payments', 'PaymentOrder')
        o = PaymentOrder.objects.get(order_no='HC_TEST_PENDING')
        assert o.status == 'cancelled'
```

- [ ] **Step 2: 跑测试确认失败(migration 不存在)**

Run: `cd /Users/prayer/yiju/backend && PYTHONPATH=src pytest tests/test_migration_subscription_buckets.py -v`
Expected: FAIL with "Cannot find migration 0008_subscription_buckets"

(如果项目中尚未安装 `django-test-migrations`,先 `pip install django-test-migrations` 并加到 `pyproject.toml` / `requirements-dev.txt`)

- [ ] **Step 3: 在 Tenant 模型加字段**

Modify `tenants/models.py`,在 `subscription_expires_at` 字段定义之后加(大约 L100-110 附近):

```python
    # Subscription duration buckets (replaces single subscription_expires_at)
    pro_expires_at = models.DateTimeField(
        null=True, blank=True,
        verbose_name='Pro 时长到期',
        help_text='Pro tier benefit expires at this timestamp. Includes Max-shift extension.',
    )
    max_expires_at = models.DateTimeField(
        null=True, blank=True,
        verbose_name='Max 时长到期',
        help_text='Max tier benefit expires at this timestamp. Consumed before Pro.',
    )
```

不删除任何旧字段。

- [ ] **Step 4: 创建 migration**

Create `tenants/migrations/0008_subscription_buckets.py`:

```python
"""Subscription buckets migration: add pro_expires_at / max_expires_at,
migrate existing tier+subscription_expires_at data into new fields,
preserve 6 internal test accounts as permanent max,
cancel all pending payment orders.
"""
from datetime import datetime
from django.db import migrations, models
from django.utils.timezone import make_aware

INTERNAL_TEST_PHONES = {
    '18721750957', '18893215779', '15312909181',
    '13966037203', '15715791177', '13390592386',
}


def migrate_data(apps, schema_editor):
    Tenant = apps.get_model('tenants', 'Tenant')
    TenantMember = apps.get_model('tenants', 'TenantMember')
    PaymentOrder = apps.get_model('payments', 'PaymentOrder')

    far_future = make_aware(datetime(9999, 12, 31, 23, 59, 59))

    for t in Tenant.objects.all():
        owner = (TenantMember.objects
                 .filter(tenant=t, role='owner')
                 .select_related('user')
                 .first())
        phone = (owner.user.username.removeprefix('phone_')
                 if owner and owner.user.username.startswith('phone_')
                 else None)

        if phone in INTERNAL_TEST_PHONES:
            t.max_expires_at = far_future
        elif t.tier == 'pro' and t.subscription_expires_at:
            t.pro_expires_at = t.subscription_expires_at
        elif t.tier == 'max' and t.subscription_expires_at:
            t.max_expires_at = t.subscription_expires_at
        # tier='free' / 'supporter' / no expires_at: both fields stay null

        t.save(update_fields=['pro_expires_at', 'max_expires_at'])

    # Cancel all pending orders. Already paid / expired / cancelled untouched.
    PaymentOrder.objects.filter(status='pending').update(status='cancelled')


class Migration(migrations.Migration):
    dependencies = [
        ('tenants', '0007_tenant_supporter_number'),
        ('payments', '0003_subscription_fields'),
    ]
    operations = [
        migrations.AddField(
            model_name='tenant',
            name='pro_expires_at',
            field=models.DateTimeField(null=True, blank=True,
                verbose_name='Pro 时长到期'),
        ),
        migrations.AddField(
            model_name='tenant',
            name='max_expires_at',
            field=models.DateTimeField(null=True, blank=True,
                verbose_name='Max 时长到期'),
        ),
        migrations.RunPython(migrate_data, reverse_code=migrations.RunPython.noop),
    ]
```

- [ ] **Step 5: 跑 migration 测试,确认全部通过**

Run: `cd /Users/prayer/yiju/backend && PYTHONPATH=src pytest tests/test_migration_subscription_buckets.py -v`
Expected: 4 passed

- [ ] **Step 6: 在本地 dev DB 跑 migration 验证**

Run: `cd /Users/prayer/yiju/backend && PYTHONPATH=src python manage.py migrate tenants 0008`
Expected: `Operations to perform: ... 0008_subscription_buckets... OK`

- [ ] **Step 7: Commit**

```bash
git add tenants/models.py tenants/migrations/0008_subscription_buckets.py tests/test_migration_subscription_buckets.py
git commit -m "feat(tenants): add pro_expires_at/max_expires_at fields with data migration"
```

---

## Task 2: Tenant 派生属性

**Files:**
- Modify: `tenants/models.py`
- Create: `tenants/tests/test_effective_tier.py`

### Step 1: 写派生属性的失败测试

Create `tenants/tests/test_effective_tier.py`:

```python
"""Tests for Tenant @property effective_tier / is_supporter / subscription_expires_at."""
from datetime import datetime, timedelta
from decimal import Decimal
import pytest
from django.utils import timezone

from tenants.models import Tenant


@pytest.mark.django_db
class TestEffectiveTier:
    def _make(self, **kwargs):
        return Tenant.objects.create(
            name='t', slug=f't-{kwargs.get("slug_suffix", "x")}',
            api_key=f'k-{kwargs.get("slug_suffix", "x")}',
            **{k: v for k, v in kwargs.items() if k != 'slug_suffix'},
        )

    def test_both_null_returns_free(self):
        t = self._make(slug_suffix='1')
        assert t.effective_tier == 'free'

    def test_pro_active_returns_pro(self):
        future = timezone.now() + timedelta(days=10)
        t = self._make(slug_suffix='2', pro_expires_at=future)
        assert t.effective_tier == 'pro'

    def test_max_active_returns_max(self):
        future = timezone.now() + timedelta(days=10)
        t = self._make(slug_suffix='3', max_expires_at=future)
        assert t.effective_tier == 'max'

    def test_both_active_max_wins(self):
        future = timezone.now() + timedelta(days=10)
        t = self._make(slug_suffix='4', pro_expires_at=future, max_expires_at=future)
        assert t.effective_tier == 'max'

    def test_pro_expired_max_active_returns_max(self):
        past = timezone.now() - timedelta(days=1)
        future = timezone.now() + timedelta(days=10)
        t = self._make(slug_suffix='5', pro_expires_at=past, max_expires_at=future)
        assert t.effective_tier == 'max'

    def test_max_expired_pro_active_returns_pro(self):
        past = timezone.now() - timedelta(days=1)
        future = timezone.now() + timedelta(days=10)
        t = self._make(slug_suffix='6', pro_expires_at=future, max_expires_at=past)
        assert t.effective_tier == 'pro'

    def test_both_expired_returns_free(self):
        past = timezone.now() - timedelta(days=1)
        t = self._make(slug_suffix='7', pro_expires_at=past, max_expires_at=past)
        assert t.effective_tier == 'free'


@pytest.mark.django_db
class TestIsSupporter:
    def test_no_number_not_supporter(self):
        t = Tenant.objects.create(name='ns', slug='ns', api_key='kn',
                                  supporter_number=None)
        assert t.is_supporter is False

    def test_with_number_is_supporter(self):
        t = Tenant.objects.create(name='ws', slug='ws', api_key='kw',
                                  supporter_number='042')
        assert t.is_supporter is True


@pytest.mark.django_db
class TestSubscriptionExpiresAt:
    def test_both_null_returns_none(self):
        t = Tenant.objects.create(name='se1', slug='se1', api_key='ks1')
        assert t.subscription_expires_at is None

    def test_returns_max_of_two(self):
        earlier = timezone.now() + timedelta(days=5)
        later = timezone.now() + timedelta(days=10)
        t = Tenant.objects.create(name='se2', slug='se2', api_key='ks2',
                                  pro_expires_at=earlier, max_expires_at=later)
        assert t.subscription_expires_at == later

    def test_one_null_returns_other(self):
        future = timezone.now() + timedelta(days=10)
        t = Tenant.objects.create(name='se3', slug='se3', api_key='ks3',
                                  pro_expires_at=future, max_expires_at=None)
        assert t.subscription_expires_at == future
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd /Users/prayer/yiju/backend && PYTHONPATH=src pytest tenants/tests/test_effective_tier.py -v`
Expected: FAIL — `effective_tier` property 还不存在,或 `subscription_expires_at` 仍是字段(返回 None 但不是 property)

注意:`subscription_expires_at` 当前是字段,Task 10 才删。这里 `@property` 会和字段冲突 —— 暂时让 property 命名为 `effective_subscription_expires_at`,或在 Task 2 阶段就**rename 字段**为 `_legacy_subscription_expires_at`(不行,migration 已 freeze)。

**简化策略**:Task 2 阶段先**只加 `effective_tier` 和 `is_supporter` 两个 property**,`subscription_expires_at` 派生 property 推迟到 Task 10 删除字段后再加。改测试文件:把 `TestSubscriptionExpiresAt` 整个类标记 `@pytest.mark.skip(reason="property 在字段删除后才加,见 Task 10")`。

- [ ] **Step 3: 加 effective_tier / is_supporter property**

Modify `tenants/models.py`,在 Tenant 类的方法区(`def __str__` 之前或之后)加:

```python
    @property
    def effective_tier(self) -> str:
        """Derived current tier based on duration buckets.

        Returns:
            `str`:
                'max' if max_expires_at is in the future,
                'pro' if pro_expires_at is in the future,
                'free' otherwise.
        """
        from django.utils import timezone
        now = timezone.now()
        if self.max_expires_at and self.max_expires_at > now:
            return 'max'
        if self.pro_expires_at and self.pro_expires_at > now:
            return 'pro'
        return 'free'

    @property
    def is_supporter(self) -> bool:
        """Whether this tenant has acquired permanent supporter status.

        Returns:
            `bool`:
                True if supporter_number has been assigned, False otherwise.
        """
        return self.supporter_number is not None
```

- [ ] **Step 4: 把 TestSubscriptionExpiresAt 加 skip mark**

In `tenants/tests/test_effective_tier.py`, add at top of `TestSubscriptionExpiresAt`:

```python
@pytest.mark.skip(reason="property added in Task 10 after field is dropped")
@pytest.mark.django_db
class TestSubscriptionExpiresAt:
    ...
```

- [ ] **Step 5: 跑测试通过**

Run: `cd /Users/prayer/yiju/backend && PYTHONPATH=src pytest tenants/tests/test_effective_tier.py -v`
Expected: TestEffectiveTier (7) + TestIsSupporter (2) = 9 passed, 3 skipped

- [ ] **Step 6: Commit**

```bash
git add tenants/models.py tenants/tests/test_effective_tier.py
git commit -m "feat(tenants): add effective_tier/is_supporter @property on Tenant"
```

---

## Task 3: tier_config 改造(SUPPORTER_OVERLAY + get_effective_limits)

**Files:**
- Modify: `tenants/tier_config.py`
- Create: `tenants/tests/test_tier_config.py`

### Step 1: 写 get_effective_limits 测试

Create `tenants/tests/test_tier_config.py`:

```python
"""Tests for SUPPORTER_OVERLAY + get_effective_limits."""
from datetime import timedelta
import pytest
from django.utils import timezone

from tenants.models import Tenant
from tenants.tier_config import (
    get_effective_limits, get_tier_limits, SUPPORTER_OVERLAY,
)


@pytest.mark.django_db
class TestGetEffectiveLimits:
    def test_free_tenant_returns_free_limits(self):
        t = Tenant.objects.create(name='f', slug='f', api_key='kf')
        limits = get_effective_limits(t)
        assert limits.max_projects == 3
        assert limits.has_supporter_badge is False

    def test_pro_tenant_returns_pro_limits(self):
        future = timezone.now() + timedelta(days=10)
        t = Tenant.objects.create(name='p', slug='p', api_key='kp',
                                  pro_expires_at=future)
        limits = get_effective_limits(t)
        assert limits.max_projects == 20
        assert limits.has_supporter_badge is False

    def test_max_tenant_returns_max_limits(self):
        future = timezone.now() + timedelta(days=10)
        t = Tenant.objects.create(name='m', slug='m', api_key='km',
                                  max_expires_at=future)
        limits = get_effective_limits(t)
        assert limits.max_projects == 0  # unlimited
        assert limits.has_priority_queue is True

    def test_free_supporter_overlay_applied(self):
        t = Tenant.objects.create(name='fs', slug='fs', api_key='kfs',
                                  supporter_number='042')
        limits = get_effective_limits(t)
        assert limits.has_supporter_badge is True
        assert limits.has_early_access is True
        assert limits.has_direct_feedback is True
        assert limits.has_supporter_wall is True
        # base free limits preserved
        assert limits.max_projects == 3

    def test_max_supporter_overlay_applied(self):
        future = timezone.now() + timedelta(days=10)
        t = Tenant.objects.create(name='ms', slug='ms', api_key='kms',
                                  max_expires_at=future, supporter_number='001')
        limits = get_effective_limits(t)
        assert limits.has_supporter_badge is True
        assert limits.has_priority_queue is True  # from max base
        assert limits.max_projects == 0

    def test_supporter_tier_no_longer_in_map(self):
        with pytest.raises(ValueError):
            get_tier_limits('supporter')


def test_supporter_overlay_keys():
    """SUPPORTER_OVERLAY only sets the 4 supporter-specific flags, no others."""
    assert set(SUPPORTER_OVERLAY.keys()) == {
        'has_supporter_badge', 'has_early_access',
        'has_direct_feedback', 'has_supporter_wall',
    }
    assert all(v is True for v in SUPPORTER_OVERLAY.values())
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd /Users/prayer/yiju/backend && PYTHONPATH=src pytest tenants/tests/test_tier_config.py -v`
Expected: FAIL — `SUPPORTER_OVERLAY` 和 `get_effective_limits` 不存在

- [ ] **Step 3: 实现 SUPPORTER_OVERLAY + get_effective_limits**

Modify `tenants/tier_config.py`:

```python
# === Add at top of file (after existing imports) ===
from dataclasses import replace

# === Replace the existing _TIER_MAP definition: REMOVE the "supporter" entry ===
# (keep "free", "pro", "max")

# === After _TIER_MAP definition, add: ===

# Supporter status is orthogonal to tier. These flags are merged on top of
# the base TierLimits whenever tenant.is_supporter is True.
SUPPORTER_OVERLAY = {
    'has_supporter_badge': True,
    'has_early_access': True,
    'has_direct_feedback': True,
    'has_supporter_wall': True,
}


def get_effective_limits(tenant) -> TierLimits:
    """Return effective limits for a tenant: base tier + supporter overlay.

    Args:
        tenant: Tenant instance.

    Returns:
        `TierLimits`:
            Base limits derived from tenant.effective_tier, with
            SUPPORTER_OVERLAY merged when tenant.is_supporter is True.
    """
    base = get_tier_limits(tenant.effective_tier)
    if tenant.is_supporter:
        return replace(base, **SUPPORTER_OVERLAY)
    return base
```

Also modify the existing `get_tier_limits` to raise on unknown tier:

```python
def get_tier_limits(tier: str) -> TierLimits:
    """..."""
    if tier not in _TIER_MAP:
        raise ValueError(f"Unknown tier: {tier!r}. Valid: {list(_TIER_MAP)}")
    return _TIER_MAP[tier]
```

(原始 implementation 可能用的是 `_TIER_MAP.get(tier, _TIER_MAP['free'])` 之类,需读源后改。如果原已经 raise,就保持。)

- [ ] **Step 4: 跑测试确认通过**

Run: `cd /Users/prayer/yiju/backend && PYTHONPATH=src pytest tenants/tests/test_tier_config.py -v`
Expected: 7 passed

- [ ] **Step 5: Commit**

```bash
git add tenants/tier_config.py tenants/tests/test_tier_config.py
git commit -m "feat(tenants): add SUPPORTER_OVERLAY + get_effective_limits"
```

---

## Task 4: Wallet 发放函数

**Files:**
- Modify: `tenants/wallet.py`
- Create: `tenants/tests/test_wallet_grants.py`

### Step 1: 写发放函数测试

Create `tenants/tests/test_wallet_grants.py`:

```python
"""Tests for grant_subscription_credits + grant_supporter_credits."""
from decimal import Decimal
import pytest

from tenants.models import Tenant, WalletTransaction
from tenants.wallet import grant_subscription_credits, grant_supporter_credits


@pytest.mark.django_db
class TestGrantSubscriptionCredits:
    def _tenant(self, slug='gs'):
        return Tenant.objects.create(
            name=slug, slug=slug, api_key=f'k-{slug}',
            credits_balance=0, wallet_balance=Decimal('0'),
        )

    def test_pro_one_month_grants_500_credits(self):
        t = self._tenant('p1')
        txn = grant_subscription_credits(t, 'pro', 1)
        t.refresh_from_db()
        assert t.credits_balance == 500
        assert t.wallet_balance == Decimal('50.0')
        assert txn.transaction_type == WalletTransaction.TransactionType.DEPOSIT
        assert txn.credits_amount == 500
        assert txn.source == 'subscription'
        assert 'pro' in txn.description.lower()

    def test_pro_three_months_grants_1500_credits(self):
        t = self._tenant('p3')
        grant_subscription_credits(t, 'pro', 3)
        t.refresh_from_db()
        assert t.credits_balance == 1500

    def test_max_one_month_grants_2000_credits(self):
        t = self._tenant('m1')
        grant_subscription_credits(t, 'max', 1)
        t.refresh_from_db()
        assert t.credits_balance == 2000

    def test_max_twelve_months_grants_24000_credits(self):
        t = self._tenant('m12')
        grant_subscription_credits(t, 'max', 12)
        t.refresh_from_db()
        assert t.credits_balance == 24000

    def test_unknown_tier_raises(self):
        t = self._tenant('u')
        with pytest.raises(ValueError):
            grant_subscription_credits(t, 'foo', 1)


@pytest.mark.django_db
class TestGrantSupporterCredits:
    def test_grants_1680_credits(self):
        t = Tenant.objects.create(name='sp', slug='sp', api_key='ksp',
                                  credits_balance=100, wallet_balance=Decimal('10'))
        txn = grant_supporter_credits(t)
        t.refresh_from_db()
        assert t.credits_balance == 1780  # 100 + 1680
        assert t.wallet_balance == Decimal('178.0')  # 10 + 168
        assert txn.credits_amount == 1680
        assert txn.source == 'supporter'
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd /Users/prayer/yiju/backend && PYTHONPATH=src pytest tenants/tests/test_wallet_grants.py -v`
Expected: FAIL — 函数不存在

- [ ] **Step 3: 在 tenants/wallet.py 实现两个函数**

In `tenants/wallet.py`,**delete** `grant_monthly_credits` (around L229-292) and add:

```python
def grant_subscription_credits(
    tenant: "Tenant", tier: str, months: int,
) -> "WalletTransaction | None":
    """One-time grant on subscription purchase.

    Issues N × tier.monthly_credits credits at once. Credits never expire.

    Args:
        tenant (`Tenant`):
            Tenant instance.
        tier (`str`):
            Subscription tier ('pro' or 'max').
        months (`int`):
            Number of months purchased.

    Returns:
        `WalletTransaction | None`:
            The deposit transaction, or None if the tier grants 0 credits.

    Raises:
        ValueError: If tier is unknown.
    """
    from .models import Tenant, WalletTransaction
    from .tier_config import get_tier_limits

    limits = get_tier_limits(tier)  # NOTE: monthly_credits is per-month rate
    credits = limits.monthly_credits * months
    if credits <= 0:
        return None
    cny_equivalent = Decimal(str(credits)) / 10

    with transaction.atomic():
        tenant = Tenant.objects.select_for_update().get(pk=tenant.pk)
        tenant.credits_balance += credits
        tenant.wallet_balance += cny_equivalent
        tenant.save(update_fields=["credits_balance", "wallet_balance", "updated_at"])

        txn = WalletTransaction.objects.create(
            tenant=tenant,
            transaction_type=WalletTransaction.TransactionType.DEPOSIT,
            amount=cny_equivalent,
            balance_after=tenant.wallet_balance,
            credits_amount=credits,
            credits_balance_after=tenant.credits_balance,
            description=f"Subscription credits ({tier} × {months}mo): +{credits}",
            source="subscription",
        )
        logger.info(
            f"[Wallet] Subscription grant: +{credits} credits to "
            f"tenant {tenant.id} (tier={tier}, months={months})"
        )
        return txn


def grant_supporter_credits(tenant: "Tenant") -> "WalletTransaction":
    """One-time supporter purchase grant: +1680 credits.

    Args:
        tenant (`Tenant`):
            Tenant instance.

    Returns:
        `WalletTransaction`:
            The deposit transaction.
    """
    from .models import Tenant, WalletTransaction

    credits = 1680
    cny_equivalent = Decimal('168')

    with transaction.atomic():
        tenant = Tenant.objects.select_for_update().get(pk=tenant.pk)
        tenant.credits_balance += credits
        tenant.wallet_balance += cny_equivalent
        tenant.save(update_fields=["credits_balance", "wallet_balance", "updated_at"])

        txn = WalletTransaction.objects.create(
            tenant=tenant,
            transaction_type=WalletTransaction.TransactionType.DEPOSIT,
            amount=cny_equivalent,
            balance_after=tenant.wallet_balance,
            credits_amount=credits,
            credits_balance_after=tenant.credits_balance,
            description=f"Supporter one-time credits: +{credits}",
            source="supporter",
        )
        logger.info(
            f"[Wallet] Supporter grant: +{credits} credits to tenant {tenant.id}"
        )
        return txn
```

- [ ] **Step 4: 跑测试确认通过**

Run: `cd /Users/prayer/yiju/backend && PYTHONPATH=src pytest tenants/tests/test_wallet_grants.py -v`
Expected: 7 passed

- [ ] **Step 5: Commit**

```bash
git add tenants/wallet.py tenants/tests/test_wallet_grants.py
git commit -m "feat(tenants): replace grant_monthly_credits with grant_subscription_credits + grant_supporter_credits"
```

---

## Task 5: 支付回调重写(_handle_subscription)

**Files:**
- Modify: `payments/views.py`
- Create: `payments/tests/test_handle_subscription.py`

### Step 1: 写支付回调测试

Create `payments/tests/test_handle_subscription.py`:

```python
"""Tests for AlipayNotifyView._handle_subscription (rewritten for buckets)."""
from datetime import timedelta
from decimal import Decimal
import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from tenants.models import Tenant
from payments.models import PaymentOrder
from payments.views import AlipayNotifyView


def _make_order(tenant, user, tier, months=1, status='paid'):
    return PaymentOrder.objects.create(
        tenant=tenant, user=user,
        order_no=f'O_{tier}_{months}_{tenant.id}',
        amount_cny=Decimal('50') * months if tier == 'pro'
                   else Decimal('168') if tier == 'supporter'
                   else Decimal('200') * months,
        amount_usd=Decimal('14'), exchange_rate=Decimal('0.14'),
        payment_method='alipay', order_type='subscription',
        status=status, subscription_tier=tier, subscription_months=months,
        qr_code_url='x', expired_at=timezone.now() + timedelta(days=1),
        paid_at=timezone.now() if status == 'paid' else None,
    )


@pytest.fixture
def user_tenant(db):
    u = User.objects.create(username='phone_test')
    t = Tenant.objects.create(name='t', slug='t', api_key='k')
    return u, t


@pytest.mark.django_db
class TestPro:
    def test_buy_pro_1mo_no_existing(self, user_tenant):
        u, t = user_tenant
        order = _make_order(t, u, 'pro', months=1)
        before = timezone.now()
        AlipayNotifyView._handle_subscription(order)
        t.refresh_from_db()
        delta = t.pro_expires_at - before
        # 30 days ± a few seconds tolerance
        assert timedelta(days=29, hours=23) < delta < timedelta(days=30, hours=1)
        assert t.max_expires_at is None
        assert t.credits_balance == 500

    def test_buy_pro_extends_existing(self, user_tenant):
        u, t = user_tenant
        existing = timezone.now() + timedelta(days=15)
        t.pro_expires_at = existing
        t.save()
        order = _make_order(t, u, 'pro', months=1)
        AlipayNotifyView._handle_subscription(order)
        t.refresh_from_db()
        # 15 + 30 = 45 days from now, ± tolerance
        delta = t.pro_expires_at - timezone.now()
        assert timedelta(days=44, hours=23) < delta < timedelta(days=45, hours=1)
        assert t.credits_balance == 500


@pytest.mark.django_db
class TestMax:
    def test_buy_max_1mo_no_existing(self, user_tenant):
        u, t = user_tenant
        order = _make_order(t, u, 'max', months=1)
        AlipayNotifyView._handle_subscription(order)
        t.refresh_from_db()
        delta = t.max_expires_at - timezone.now()
        assert timedelta(days=29, hours=23) < delta < timedelta(days=30, hours=1)
        assert t.pro_expires_at is None
        assert t.credits_balance == 2000

    def test_buy_max_extends_pro_when_active(self, user_tenant):
        """Buy max 1mo while pro active 15d → max=30d, pro=15+30=45d."""
        u, t = user_tenant
        t.pro_expires_at = timezone.now() + timedelta(days=15)
        t.save()
        order = _make_order(t, u, 'max', months=1)
        AlipayNotifyView._handle_subscription(order)
        t.refresh_from_db()
        # Pro shifted from +15d to +45d
        pro_delta = t.pro_expires_at - timezone.now()
        assert timedelta(days=44, hours=23) < pro_delta < timedelta(days=45, hours=1)
        # Max set to +30d
        max_delta = t.max_expires_at - timezone.now()
        assert timedelta(days=29, hours=23) < max_delta < timedelta(days=30, hours=1)

    def test_buy_max_does_not_revive_expired_pro(self, user_tenant):
        """Pro already expired 5d ago → buying max does NOT revive it."""
        u, t = user_tenant
        expired = timezone.now() - timedelta(days=5)
        t.pro_expires_at = expired
        t.save()
        order = _make_order(t, u, 'max', months=1)
        AlipayNotifyView._handle_subscription(order)
        t.refresh_from_db()
        # Pro stays at the past timestamp (not extended)
        assert t.pro_expires_at == expired
        # Max +30d
        assert t.max_expires_at > timezone.now()


@pytest.mark.django_db
class TestSupporter:
    def test_buy_supporter_no_existing(self, user_tenant):
        u, t = user_tenant
        order = _make_order(t, u, 'supporter', months=1)
        AlipayNotifyView._handle_subscription(order)
        t.refresh_from_db()
        # Max +30d
        delta = t.max_expires_at - timezone.now()
        assert timedelta(days=29, hours=23) < delta < timedelta(days=30, hours=1)
        # Supporter number assigned (#001 first)
        assert t.supporter_number is not None
        assert int(t.supporter_number) == 1
        # 1680 credits
        assert t.credits_balance == 1680

    def test_buy_supporter_shifts_active_pro(self, user_tenant):
        """Pro 20d active + buy supporter → max=30d, pro shifted to 50d."""
        u, t = user_tenant
        t.pro_expires_at = timezone.now() + timedelta(days=20)
        t.save()
        order = _make_order(t, u, 'supporter')
        AlipayNotifyView._handle_subscription(order)
        t.refresh_from_db()
        pro_delta = t.pro_expires_at - timezone.now()
        assert timedelta(days=49, hours=23) < pro_delta < timedelta(days=50, hours=1)

    def test_buy_supporter_with_existing_max(self, user_tenant):
        """Existing max 15d + buy supporter → max=15+30=45d."""
        u, t = user_tenant
        t.max_expires_at = timezone.now() + timedelta(days=15)
        t.save()
        order = _make_order(t, u, 'supporter')
        AlipayNotifyView._handle_subscription(order)
        t.refresh_from_db()
        delta = t.max_expires_at - timezone.now()
        assert timedelta(days=44, hours=23) < delta < timedelta(days=45, hours=1)

    def test_buy_supporter_already_supporter_raises(self, user_tenant):
        u, t = user_tenant
        t.supporter_number = '042'
        t.save()
        order = _make_order(t, u, 'supporter')
        with pytest.raises(ValueError, match='already supporter'):
            AlipayNotifyView._handle_subscription(order)

    def test_buy_supporter_assigns_next_number(self, user_tenant):
        """New supporter gets max_existing+1."""
        u, t = user_tenant
        # Pre-existing supporter #5
        Tenant.objects.create(name='other', slug='other', api_key='ko',
                              supporter_number='005')
        order = _make_order(t, u, 'supporter')
        AlipayNotifyView._handle_subscription(order)
        t.refresh_from_db()
        assert t.supporter_number == '006'

    def test_buy_supporter_ignores_subscription_months(self, user_tenant):
        """If order.subscription_months=12 (defensive), still 1mo max."""
        u, t = user_tenant
        order = _make_order(t, u, 'supporter', months=12)
        AlipayNotifyView._handle_subscription(order)
        t.refresh_from_db()
        delta = t.max_expires_at - timezone.now()
        # Still 30 days
        assert timedelta(days=29, hours=23) < delta < timedelta(days=30, hours=1)
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd /Users/prayer/yiju/backend && PYTHONPATH=src pytest payments/tests/test_handle_subscription.py -v`
Expected: 大部分 FAIL — 旧逻辑与新预期不符

- [ ] **Step 3: 重写 _handle_subscription + helper**

Modify `payments/views.py`,**整段替换** `_handle_subscription` (around L265-330):

```python
class SupporterSoldOutError(Exception):
    """Raised when 100 supporter slots have been allocated."""


def _allocate_supporter_number() -> int:
    """Return next supporter number (1-100). Caller handles IntegrityError on save."""
    from django.db.models import Max
    from tenants.models import Tenant

    SUPPORTER_LIMIT = 100
    last = (Tenant.objects
            .exclude(supporter_number__isnull=True)
            .exclude(supporter_number='')
            .aggregate(max_no=Max('supporter_number')))
    next_no = int(last['max_no'] or '0') + 1
    if next_no > SUPPORTER_LIMIT:
        raise SupporterSoldOutError("Supporter is sold out (100/100)")
    return next_no


# === Inside AlipayNotifyView class, replace existing _handle_subscription: ===

    @staticmethod
    def _handle_subscription(order):
        """Process a paid subscription order under the dual-bucket model.

        Args:
            order (`PaymentOrder`):
                The paid subscription order to process.

        Raises:
            ValueError:
                If supporter is purchased by an already-supporter tenant.
            SupporterSoldOutError:
                If 100 supporter slots are exhausted.
            IntegrityError:
                Re-raised after exhausting retries on supporter_number conflict.
        """
        from dateutil.relativedelta import relativedelta
        from django.db import IntegrityError, transaction
        from django.utils import timezone
        from tenants.models import Tenant
        from tenants.wallet import grant_subscription_credits, grant_supporter_credits

        with transaction.atomic():
            tenant = Tenant.objects.select_for_update().get(pk=order.tenant_id)
            now = timezone.now()
            tier = order.subscription_tier
            save_fields = ['updated_at']

            if tier == 'pro':
                months = order.subscription_months
                delta = relativedelta(months=months)
                base = max(now, tenant.pro_expires_at or now)
                tenant.pro_expires_at = base + delta
                save_fields.append('pro_expires_at')
                tenant.save(update_fields=save_fields)
                grant_subscription_credits(tenant, 'pro', months)

            elif tier == 'max':
                months = order.subscription_months
                delta = relativedelta(months=months)
                base = max(now, tenant.max_expires_at or now)
                tenant.max_expires_at = base + delta
                save_fields.append('max_expires_at')
                if tenant.pro_expires_at and tenant.pro_expires_at > now:
                    tenant.pro_expires_at = tenant.pro_expires_at + delta
                    save_fields.append('pro_expires_at')
                tenant.save(update_fields=save_fields)
                grant_subscription_credits(tenant, 'max', months)

            elif tier == 'supporter':
                if tenant.supporter_number:
                    raise ValueError(
                        f"Tenant {tenant.id} already supporter "
                        f"(#{tenant.supporter_number})"
                    )
                # Force 1 month, ignore order.subscription_months
                delta = relativedelta(months=1)
                base = max(now, tenant.max_expires_at or now)
                tenant.max_expires_at = base + delta
                save_fields.append('max_expires_at')
                if tenant.pro_expires_at and tenant.pro_expires_at > now:
                    tenant.pro_expires_at = tenant.pro_expires_at + delta
                    save_fields.append('pro_expires_at')

                # Retry on unique-conflict (parallel supporter sales)
                last_err = None
                for attempt in range(3):
                    try:
                        next_no = _allocate_supporter_number()
                        tenant.supporter_number = f"{next_no:03d}"
                        save_fields_with_no = save_fields + ['supporter_number']
                        tenant.save(update_fields=save_fields_with_no)
                        break
                    except IntegrityError as e:
                        last_err = e
                        if 'supporter_number' in str(e).lower() and attempt < 2:
                            tenant.refresh_from_db()
                            continue
                        raise
                grant_supporter_credits(tenant)

            else:
                logger.error(f"[Subscription] Unknown tier {tier!r} for order {order.order_no}")
                return

        logger.info(
            f"[Subscription] Activated {tier} for tenant {tenant.id}, "
            f"pro_until={tenant.pro_expires_at}, max_until={tenant.max_expires_at}"
        )
```

**Note**: Move `SupporterSoldOutError` and `_allocate_supporter_number` to module level (top of `payments/views.py` after imports), not inside the class.

- [ ] **Step 4: 跑测试确认通过**

Run: `cd /Users/prayer/yiju/backend && PYTHONPATH=src pytest payments/tests/test_handle_subscription.py -v`
Expected: 11 passed

- [ ] **Step 5: Commit**

```bash
git add payments/views.py payments/tests/test_handle_subscription.py
git commit -m "feat(payments): rewrite _handle_subscription for dual-bucket model"
```

---

## Task 6: Serializer 校验更新

**Files:**
- Modify: `payments/serializers.py`
- Create: `payments/tests/test_serializer_validation.py`

### Step 1: 写 serializer 测试

Create `payments/tests/test_serializer_validation.py`:

```python
"""Tests for CreateOrderSerializer subscription validation."""
from decimal import Decimal
import pytest
from django.contrib.auth.models import User
from rest_framework.test import APIRequestFactory
from rest_framework.serializers import ValidationError

from tenants.models import Tenant, TenantMember
from payments.serializers import CreateOrderSerializer, SUBSCRIPTION_PRICES


@pytest.fixture
def user_tenant(db):
    u = User.objects.create(username='phone_test')
    t = Tenant.objects.create(name='t', slug='t', api_key='k')
    TenantMember.objects.create(tenant=t, user=u, role='owner')
    return u, t


def _ctx(user):
    rf = APIRequestFactory()
    req = rf.post('/x')
    req.user = user
    return {'request': req}


def test_pricing_table_aligned_with_frontend():
    assert SUBSCRIPTION_PRICES['pro'] == Decimal('50.00')
    assert SUBSCRIPTION_PRICES['supporter'] == Decimal('168.00')
    assert SUBSCRIPTION_PRICES['max'] == Decimal('200.00')


@pytest.mark.django_db
class TestSupporterValidation:
    def test_already_supporter_rejected(self, user_tenant):
        u, t = user_tenant
        t.supporter_number = '042'
        t.save()
        s = CreateOrderSerializer(
            data={
                'order_type': 'subscription',
                'subscription_tier': 'supporter',
                'payment_method': 'alipay',
            },
            context=_ctx(u),
        )
        assert not s.is_valid()
        assert 'subscription_tier' in s.errors
        assert 'already a supporter' in str(s.errors).lower()

    def test_sold_out_rejected(self, user_tenant):
        u, t = user_tenant
        # Create 100 other supporters
        for i in range(1, 101):
            Tenant.objects.create(
                name=f'sp{i}', slug=f'sp{i}', api_key=f'k{i}',
                supporter_number=f'{i:03d}',
            )
        s = CreateOrderSerializer(
            data={
                'order_type': 'subscription',
                'subscription_tier': 'supporter',
                'payment_method': 'alipay',
            },
            context=_ctx(u),
        )
        assert not s.is_valid()
        assert 'sold out' in str(s.errors).lower()

    def test_supporter_months_forced_to_1(self, user_tenant):
        u, t = user_tenant
        s = CreateOrderSerializer(
            data={
                'order_type': 'subscription',
                'subscription_tier': 'supporter',
                'subscription_months': 12,
                'payment_method': 'alipay',
            },
            context=_ctx(u),
        )
        assert s.is_valid(), s.errors
        assert s.validated_data['subscription_months'] == 1
        assert s.validated_data['amount_cny'] == Decimal('168.00')


@pytest.mark.django_db
class TestProMaxPricing:
    def test_pro_1mo_priced_50(self, user_tenant):
        u, _ = user_tenant
        s = CreateOrderSerializer(
            data={
                'order_type': 'subscription',
                'subscription_tier': 'pro',
                'subscription_months': 1,
                'payment_method': 'alipay',
            },
            context=_ctx(u),
        )
        assert s.is_valid(), s.errors
        assert s.validated_data['amount_cny'] == Decimal('50.00')

    def test_max_3mo_priced_600(self, user_tenant):
        u, _ = user_tenant
        s = CreateOrderSerializer(
            data={
                'order_type': 'subscription',
                'subscription_tier': 'max',
                'subscription_months': 3,
                'payment_method': 'alipay',
            },
            context=_ctx(u),
        )
        assert s.is_valid(), s.errors
        assert s.validated_data['amount_cny'] == Decimal('600.00')
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd /Users/prayer/yiju/backend && PYTHONPATH=src pytest payments/tests/test_serializer_validation.py -v`
Expected: 一些 FAIL(尤其 `test_pricing_table_aligned_with_frontend` 当前价格还是 29 等)

- [ ] **Step 3: 改 SUBSCRIPTION_PRICES 和 validate**

Modify `payments/serializers.py`:

```python
# === Replace SUBSCRIPTION_PRICES (around line 13): ===
SUBSCRIPTION_PRICES = {
    'pro':       Decimal('50.00'),    # ¥/month
    'supporter': Decimal('168.00'),   # ¥ one-time
    'max':       Decimal('200.00'),   # ¥/month
}


# === Replace the validate() method on CreateOrderSerializer: ===
    def validate(self, attrs):
        order_type = attrs.get('order_type', 'recharge')

        if order_type == 'subscription':
            tier = attrs.get('subscription_tier')
            if not tier:
                raise serializers.ValidationError(
                    {'subscription_tier': 'Required for subscription orders.'}
                )

            if tier == 'supporter':
                # Force one-time semantics
                attrs['subscription_months'] = 1
                # Repurchase + sold-out checks (only if request user attached)
                request = self.context.get('request')
                if request and getattr(request, 'user', None) and request.user.is_authenticated:
                    from tenants.models import Tenant
                    profile = getattr(request.user, 'tenant_profile', None)
                    if profile:
                        tenant = profile.tenant
                        if tenant.supporter_number is not None:
                            raise serializers.ValidationError({
                                'subscription_tier': (
                                    f"You're already a supporter "
                                    f"(#{tenant.supporter_number}). "
                                    f"This tier cannot be repurchased."
                                ),
                            })
                    current_supporters = (Tenant.objects
                                          .exclude(supporter_number__isnull=True)
                                          .exclude(supporter_number='')
                                          .count())
                    if current_supporters >= 100:
                        raise serializers.ValidationError({
                            'subscription_tier': "Supporter is sold out (100/100).",
                        })

            months = attrs.get('subscription_months', 1)
            price = SUBSCRIPTION_PRICES.get(tier)
            if not price:
                raise serializers.ValidationError(
                    {'subscription_tier': f'Invalid tier: {tier}'}
                )
            attrs['amount_cny'] = price * months
        else:
            if not attrs.get('amount_cny'):
                raise serializers.ValidationError(
                    {'amount_cny': 'Required for recharge orders.'}
                )

        return attrs
```

- [ ] **Step 4: 跑测试确认通过**

Run: `cd /Users/prayer/yiju/backend && PYTHONPATH=src pytest payments/tests/test_serializer_validation.py -v`
Expected: 7 passed

- [ ] **Step 5: Commit**

```bash
git add payments/serializers.py payments/tests/test_serializer_validation.py
git commit -m "feat(payments): align subscription pricing with frontend, add supporter guards"
```

---

## Task 7: 定时任务改写

**Files:**
- Modify: `tenants/tasks.py`

### Step 1: 写定时任务测试

Append to `tenants/tests/test_tier_config.py`(或新建 `tenants/tests/test_tasks.py`):

```python
# tenants/tests/test_tasks.py
"""Tests for subscription expiry related tasks."""
from datetime import timedelta
import pytest
from django.utils import timezone

from tenants.models import Tenant
from tenants.tasks import check_subscription_expiry, send_expiry_reminders


@pytest.mark.django_db
class TestCheckSubscriptionExpiry:
    def test_returns_count_of_expired_buckets(self):
        # 1 expired pro, 1 expired max, 1 active, 1 free
        past = timezone.now() - timedelta(days=1)
        future = timezone.now() + timedelta(days=10)
        Tenant.objects.create(name='ep', slug='ep', api_key='ke',
                              pro_expires_at=past)
        Tenant.objects.create(name='em', slug='em', api_key='ke2',
                              max_expires_at=past)
        Tenant.objects.create(name='ac', slug='ac', api_key='ka',
                              pro_expires_at=future)
        Tenant.objects.create(name='fr', slug='fr', api_key='kf')
        # Task no longer mutates state, only logs/counts
        count = check_subscription_expiry()
        assert count == 2

    def test_no_state_mutation(self):
        past = timezone.now() - timedelta(days=1)
        t = Tenant.objects.create(name='nm', slug='nm', api_key='knm',
                                  pro_expires_at=past)
        check_subscription_expiry()
        t.refresh_from_db()
        assert t.pro_expires_at == past  # unchanged


@pytest.mark.django_db
class TestSendExpiryReminders:
    def test_finds_buckets_expiring_within_3_days(self):
        soon = timezone.now() + timedelta(days=2)
        far = timezone.now() + timedelta(days=10)
        Tenant.objects.create(name='ex', slug='ex', api_key='ke',
                              pro_expires_at=soon)
        Tenant.objects.create(name='nx', slug='nx', api_key='kn',
                              max_expires_at=far)
        count = send_expiry_reminders()
        assert count == 1
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd /Users/prayer/yiju/backend && PYTHONPATH=src pytest tenants/tests/test_tasks.py -v`
Expected: FAIL — 旧实现仍在写 `tier='free'` 字段

- [ ] **Step 3: 重写 tasks**

Modify `tenants/tasks.py`,完整替换两个函数:

```python
"""Periodic tasks for tenant subscription management."""
import logging
from celery import shared_task

logger = logging.getLogger(__name__)


@shared_task(name='tenants.tasks.check_subscription_expiry')
def check_subscription_expiry():
    """Audit task: log subscription buckets that have just expired.

    Effective tier is derived from timestamps, so no state mutation needed.
    This task exists for visibility/notification (followup: actual user notice).

    Runs hourly via Celery Beat.

    Returns:
        `int`:
            Number of expired buckets observed.
    """
    from django.db.models import Q
    from django.utils import timezone

    from .models import Tenant

    now = timezone.now()
    expired_qs = Tenant.objects.filter(
        Q(pro_expires_at__lte=now) | Q(max_expires_at__lte=now),
        is_active=True,
    )

    count = 0
    for tenant in expired_qs:
        logger.info(
            f"[Subscription] Tenant {tenant.id} bucket expired "
            f"(pro={tenant.pro_expires_at}, max={tenant.max_expires_at})"
        )
        count += 1

    if count:
        logger.info(f"[Subscription] {count} expired buckets observed")
    return count


@shared_task(name='tenants.tasks.send_expiry_reminders')
def send_expiry_reminders():
    """Find tenants whose pro_expires_at or max_expires_at is within 3 days.

    Logs only (followup: real notification channel — email/SMS/in-app).

    Runs daily via Celery Beat.

    Returns:
        `int`:
            Number of buckets approaching expiry.
    """
    from datetime import timedelta
    from django.db.models import Q
    from django.utils import timezone

    from .models import Tenant

    now = timezone.now()
    cutoff = now + timedelta(days=3)

    qs = Tenant.objects.filter(
        Q(pro_expires_at__gt=now, pro_expires_at__lte=cutoff) |
        Q(max_expires_at__gt=now, max_expires_at__lte=cutoff),
        is_active=True,
    )

    count = 0
    for tenant in qs:
        logger.info(
            f"[Subscription] Reminder: tenant {tenant.id} "
            f"(pro={tenant.pro_expires_at}, max={tenant.max_expires_at})"
        )
        count += 1

    return count
```

- [ ] **Step 4: 跑测试确认通过**

Run: `cd /Users/prayer/yiju/backend && PYTHONPATH=src pytest tenants/tests/test_tasks.py -v`
Expected: 3 passed

- [ ] **Step 5: Commit**

```bash
git add tenants/tasks.py tenants/tests/test_tasks.py
git commit -m "refactor(tenants): rewrite expiry tasks for dual-bucket model (no mutation)"
```

---

## Task 8: 替换 .tier 调用点(机械替换)

**Files:**
- Modify (12 files):
  - `tenants/guards.py` (4 处)
  - `tenants/views.py` (3 处)
  - `tenants/wallet.py` (2 处:`deduct_for_usage` 调用 + 文档)
  - `tenants/management/commands/init_wallets.py` (1 处)
  - `payments/views.py` (1 处:L288 在 `_handle_subscription` 重写中已消失,sanity check)
  - `execution/views.py` (1 处)
  - `execution/mcp_server.py` (3 处)
  - `api/views.py` (1 处)
  - `api/services/s3_upload.py` (1 处)
  - `admin_api/views.py` (1 处)
  - `authentication/backends.py` (2 处)

### Step 1: 列出所有需要改的位置作为 single-shot reference

Run: `cd /Users/prayer/yiju/backend && grep -rn "tenant\.tier\|\.tenant\.tier\|self\.tier\b" --include="*.py" | grep -v migrations | grep -v test_ | grep -v ".tier_" | grep -v "BundleRelease" | grep -v "ExecutionRound\|self.tier" > /tmp/tier_refs.txt && cat /tmp/tier_refs.txt`

Expected output: a list of ~22 lines.

- [ ] **Step 2: 在每个文件做替换**

对每个文件,做以下替换:

**Pattern 1**: `get_tier_limits(tenant.tier)` → `get_effective_limits(tenant)` (须 import `get_effective_limits`)
**Pattern 2**: `tenant.tier`(纯读取作字符串)→ `tenant.effective_tier`
**Pattern 3**: `f"... {tenant.tier} ..."` (日志 / 错误信息)→ `f"... {tenant.effective_tier} ..."`

文件清单:

#### `tenants/guards.py`

L36, L66, L92, L122, L155(都是 `get_tier_limits(tenant.tier)`)→ 改为 `get_effective_limits(tenant)`(import: `from .tier_config import get_effective_limits`)。L44 `tenant.tier` → `tenant.effective_tier`。

#### `tenants/views.py`

L100, L546(`get_tier_limits(tenant.tier)` → `get_effective_limits(tenant)`),L129(`'tier': tenant.tier` → `'tier': tenant.effective_tier`)。

#### `tenants/wallet.py`

L175 文档字符串 mention,L183(`tier = tier or tenant.tier` → `tier = tier or tenant.effective_tier`),L246(`get_tier_limits(tenant.tier)` → `get_effective_limits(tenant)`),L284(`description=f"... ({tenant.tier}): ..."` → `f"... ({tenant.effective_tier}): ..."`)。

注意:`grant_monthly_credits` 已删,这里指替换的是其他保留函数中的引用。

#### `tenants/management/commands/init_wallets.py`

L54 字符串格式化 `tenant.tier` → `tenant.effective_tier`。

#### `payments/views.py`

L288(`tenant.tier == order.subscription_tier`)— 此处在 Task 5 重写后**应该不存在**;sanity-check `grep "tenant\.tier" payments/views.py` 应返回空。

#### `execution/views.py`

L586 `get_tier_limits(tenant.tier).has_priority_queue` → `get_effective_limits(tenant).has_priority_queue`。

#### `execution/mcp_server.py`

L118 `get_tier_limits(tenant.tier)` → `get_effective_limits(tenant)`,L122/L126 `tenant.tier`(在错误消息中)→ `tenant.effective_tier`。

#### `api/views.py`

L173 `get_tier_limits(tenant.tier)` → `get_effective_limits(tenant)`。

#### `api/services/s3_upload.py`

L53 `get_tier_limits(tenant.tier).max_file_size_bytes` → `get_effective_limits(tenant).max_file_size_bytes`。

#### `admin_api/views.py`

L382 `'tier': tenant.tier` → `'tier': tenant.effective_tier`。

#### `authentication/backends.py`

L50 `get_tier_limits(tenant.tier)` → `get_effective_limits(tenant)`,L54 `tenant.tier`(错误消息)→ `tenant.effective_tier`。

每改一个文件,加 import:

```python
from tenants.tier_config import get_effective_limits
```

(或修改既有 import 行,例如 `from tenants.tier_config import get_tier_limits, get_effective_limits` —— 保留 `get_tier_limits` 因为还有按字符串的调用比如 `grant_subscription_credits` 内部用)

- [ ] **Step 3: 跑全套既有测试确认无回归**

Run: `cd /Users/prayer/yiju/backend && PYTHONPATH=src pytest tenants/ payments/ execution/ api/ admin_api/ authentication/ -x --ignore=tests/test_e2e_acceptance.py`
Expected: 全部通过(包括 Task 1-7 新加的)。`-x` fail-fast,出问题立即看到。

- [ ] **Step 4: 重新 grep 验证替换彻底**

Run: `cd /Users/prayer/yiju/backend && grep -rn "tenant\.tier\b\|\.tenant\.tier\b" --include="*.py" | grep -v migrations | grep -v test_ | grep -v "tier_config\|BundleRelease\|ExecutionRound"`
Expected: 输出为空(所有 `.tier` 都已变为 `.effective_tier`)。

- [ ] **Step 5: Commit**

```bash
git add tenants/guards.py tenants/views.py tenants/wallet.py \
  tenants/management/commands/init_wallets.py \
  execution/views.py execution/mcp_server.py \
  api/views.py api/services/s3_upload.py \
  admin_api/views.py authentication/backends.py
git commit -m "refactor: replace tenant.tier with tenant.effective_tier across consumers"
```

---

## Task 9: Quota API 字段扩展

**Files:**
- Modify: `tenants/views.py` (quota endpoint)
- Possibly: `tenants/serializers.py` (if used)

### Step 1: 写 API 字段测试

Create `tenants/tests/test_quota_endpoint.py`:

```python
"""Tests for the quota API endpoint exposing dual-bucket fields."""
from datetime import timedelta
import pytest
from django.contrib.auth.models import User
from django.utils import timezone
from rest_framework.test import APIClient

from tenants.models import Tenant, TenantMember


@pytest.fixture
def authed(db):
    u = User.objects.create_user(username='phone_q', password='x')
    t = Tenant.objects.create(name='q', slug='q', api_key='kq')
    TenantMember.objects.create(tenant=t, user=u, role='owner')
    c = APIClient()
    c.force_authenticate(user=u)
    return c, u, t


@pytest.mark.django_db
def test_quota_returns_new_fields_for_max_supporter(authed):
    c, u, t = authed
    future = timezone.now() + timedelta(days=10)
    t.max_expires_at = future
    t.supporter_number = '042'
    t.save()
    resp = c.get('/api/v1/tenants/quota/')  # actual URL: confirm in urls.py
    assert resp.status_code == 200
    data = resp.json()
    assert data['tier'] == 'max'
    assert data['supporter_number'] == '042'
    assert data['is_supporter'] is True
    assert data['max_expires_at'] is not None
    assert data['pro_expires_at'] is None
    # subscription_expires_at = max(pro, max) = max only
    assert data['subscription_expires_at'] == data['max_expires_at']


@pytest.mark.django_db
def test_quota_returns_free_for_no_buckets(authed):
    c, u, t = authed
    resp = c.get('/api/v1/tenants/quota/')
    assert resp.status_code == 200
    data = resp.json()
    assert data['tier'] == 'free'
    assert data['supporter_number'] is None
    assert data['is_supporter'] is False
    assert data['pro_expires_at'] is None
    assert data['max_expires_at'] is None
```

注:`/api/v1/tenants/quota/` 是占位 URL,实施前请用 `grep -rn "quota" tenants/urls.py` 找到正确路径。

- [ ] **Step 2: 跑测试确认失败**

Run: `cd /Users/prayer/yiju/backend && PYTHONPATH=src pytest tenants/tests/test_quota_endpoint.py -v`
Expected: FAIL — 字段缺失或 URL 错误

- [ ] **Step 3: 修改 quota endpoint**

Modify `tenants/views.py` 的 quota endpoint(`get_quota` 或 ViewSet `quota` action 处,L100-150 附近):

```python
# In the response dict, add/update the following fields:
{
    'tier': tenant.effective_tier,                          # was: tenant.tier
    'supporter_number': tenant.supporter_number,
    'is_supporter': tenant.is_supporter,                    # NEW
    'pro_expires_at': tenant.pro_expires_at,                # NEW
    'max_expires_at': tenant.max_expires_at,                # NEW
    'subscription_expires_at': (
        max([d for d in (tenant.pro_expires_at, tenant.max_expires_at) if d])
        if (tenant.pro_expires_at or tenant.max_expires_at) else None
    ),  # derived; will use @property after Task 10
    # ... existing fields like 'limits', 'credits_balance' etc. unchanged
}
```

(如果 quota response 通过 serializer 构造,改 serializer fields。)

- [ ] **Step 4: 跑测试确认通过**

Run: `cd /Users/prayer/yiju/backend && PYTHONPATH=src pytest tenants/tests/test_quota_endpoint.py -v`
Expected: 2 passed

- [ ] **Step 5: 手动测试前端兼容(可选,在本地跑前端)**

启动后端 + 前端,登录测试账号查 OverviewHistory 页徽章是否正确(max → ТИТАН/Max 徽章)。如果有问题,原因可能是字段名 case 转换(后端 snake → 前端 camel)。

- [ ] **Step 6: Commit**

```bash
git add tenants/views.py tenants/tests/test_quota_endpoint.py
git commit -m "feat(tenants): expose pro_expires_at/max_expires_at/is_supporter in quota API"
```

---

## Task 10: 删旧字段 + 加 subscription_expires_at property + 清理 Tier enum

**Files:**
- Modify: `tenants/models.py` (删字段 + 删 Tier enum + 加 subscription_expires_at @property)
- Create: `tenants/migrations/0009_drop_legacy_tier_fields.py`

### Step 1: 启用 TestSubscriptionExpiresAt(从 Task 2 跳过)

Modify `tenants/tests/test_effective_tier.py`,**移除** Task 2 加的 `@pytest.mark.skip(reason="property added in Task 10 after field is dropped")` 装饰器(让 3 个 skip 测试上线)。

- [ ] **Step 2: 跑测试确认失败**

Run: `cd /Users/prayer/yiju/backend && PYTHONPATH=src pytest tenants/tests/test_effective_tier.py::TestSubscriptionExpiresAt -v`
Expected: FAIL — `subscription_expires_at` 仍是字段,返回 None 不是派生

- [ ] **Step 3: 改模型**

Modify `tenants/models.py`:

```python
# === Delete the entire Tier inner class (lines ~22-25): ===
#     class Tier(models.TextChoices):
#         FREE = 'free', 'Free'
#         ...

# === Delete fields (around L30-35, L98-105): ===
#     tier = models.CharField(...)
#     subscription_expires_at = models.DateTimeField(...)
#     last_monthly_grant_at = models.DateTimeField(...)

# === In the @property region (added in Task 2), add a third property: ===

    @property
    def subscription_expires_at(self) -> "datetime | None":
        """Latest expiry timestamp across both buckets.

        Returns:
            `datetime | None`:
                max(pro_expires_at, max_expires_at), or None if both null.
                Used for backward-compat with frontend "有效时间" display.
        """
        candidates = [t for t in (self.pro_expires_at, self.max_expires_at) if t]
        return max(candidates) if candidates else None
```

- [ ] **Step 4: 创建 migration**

Create `tenants/migrations/0009_drop_legacy_tier_fields.py`:

```python
"""Drop legacy fields after dual-bucket migration is fully consumed."""
from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ('tenants', '0008_subscription_buckets'),
    ]
    operations = [
        migrations.RemoveField(model_name='tenant', name='tier'),
        migrations.RemoveField(model_name='tenant', name='subscription_expires_at'),
        migrations.RemoveField(model_name='tenant', name='last_monthly_grant_at'),
    ]
```

- [ ] **Step 5: 跑全部测试确认通过**

Run: `cd /Users/prayer/yiju/backend && PYTHONPATH=src pytest tenants/ payments/ -v`
Expected: 全部通过,包括 `TestSubscriptionExpiresAt` 的 3 个 case。

- [ ] **Step 6: 在 dev DB 上跑 migration 验证**

Run: `cd /Users/prayer/yiju/backend && PYTHONPATH=src python manage.py migrate tenants 0009`
Expected: `Operations to perform: ... 0009_drop_legacy_tier_fields ... OK`

Run: `cd /Users/prayer/yiju/backend && PYTHONPATH=src python manage.py shell -c "from tenants.models import Tenant; t=Tenant.objects.first(); print(t.effective_tier, t.is_supporter, t.subscription_expires_at)"`
Expected: 不报 AttributeError,正确输出。

- [ ] **Step 7: 回到 grep 校验 Tier enum 引用清理**

Run: `cd /Users/prayer/yiju/backend && grep -rn "Tenant\.Tier\.\|Tier\.\(FREE\|PRO\|MAX\|SUPPORTER\)" --include="*.py" | grep -v BundleRelease | grep -v migrations | grep -v __pycache__`
Expected: 输出为空。如果有遗漏,在 Task 5 重写 _handle_subscription 阶段应该已经处理掉 `payments/views.py:301`。再次 sanity check。

- [ ] **Step 8: Commit**

```bash
git add tenants/models.py tenants/migrations/0009_drop_legacy_tier_fields.py tenants/tests/test_effective_tier.py
git commit -m "refactor(tenants): drop legacy tier/subscription_expires_at/last_monthly_grant_at fields"
```

---

## Final Validation(部署前必跑)

### Step F1: 全套测试

```bash
cd /Users/prayer/yiju/backend && PYTHONPATH=src pytest tenants/ payments/ execution/ api/ admin_api/ authentication/ tests/test_migration_subscription_buckets.py -v
```

Expected: 全部绿。

### Step F2: 完整 migration 在 staging DB 上跑

```bash
ssh aliyun-hivecore "cd /opt/hivecore-backend && \
  PYTHONPATH=/opt/hivecore-backend/src \
  /opt/miniconda3/envs/venv-uv/bin/python manage.py migrate tenants \
  --plan | tail -10"
```

Expected: 计划包含 `0008_subscription_buckets` 和 `0009_drop_legacy_tier_fields`。

### Step F3: Pre-migration verify(staging)

在 staging 跑 migration **之前**:

```bash
ssh aliyun-hivecore-staging "cd /opt/hivecore-backend && \
  PYTHONPATH=/opt/hivecore-backend/src \
  /opt/miniconda3/envs/venv-uv/bin/python manage.py shell -c '
from django.contrib.auth import get_user_model
phones = [\"18721750957\",\"18893215779\",\"15312909181\",\"13966037203\",\"15715791177\",\"13390592386\"]
expected = [f\"phone_{p}\" for p in phones]
matched = get_user_model().objects.filter(username__in=expected).count()
print(f\"matched={matched}, expected=6\")
assert matched == 6, \"INTERNAL_TEST_PHONES mismatch\"
'"
```

### Step F4: Staging 部署 + spot check

```bash
# Deploy to staging
STAGING_IP=<REDACTED_SERVER_IP> bash scripts/staging-services.sh deploy

# Post-deploy spot check
ssh aliyun-hivecore-staging "cd /opt/hivecore-backend && \
  PYTHONPATH=/opt/hivecore-backend/src \
  /opt/miniconda3/envs/venv-uv/bin/python manage.py shell -c '
from tenants.models import Tenant
phones = [\"18721750957\",\"18893215779\",\"15312909181\",\"13966037203\",\"15715791177\",\"13390592386\"]
for p in phones:
    t = Tenant.objects.filter(slug=f\"phone-{p}\").first()
    if t:
        print(f\"{p}: effective_tier={t.effective_tier}, max_until={t.max_expires_at}\")
'"
```

Expected: 6 个测试账号 effective_tier 全部为 `max`,`max_expires_at` 是 `9999-12-31`。

### Step F5: 在 staging 跑 e2e

按 `/Users/prayer/yiju/.claude/skills/test-e2e/SKILL.md` 流程,跑一遍 simple-code 场景。

### Step F6: 生产部署

```bash
ssh aliyun-hivecore "cd /opt/hivecore-backend && git pull origin aliyun && \
  sudo systemctl restart hivecore-backend hivecore-celery hivecore-celery-chat hivecore-celery-exec"
```

### Step F7: 生产 spot check

同 Step F4(在生产)。

---

## Self-Review

### Spec coverage

| Spec section | Implementation Task |
|---|---|
| 1. Tenant 模型变更 | Task 1(加新字段)+ Task 10(删旧字段) |
| 2. PaymentOrder 模型 | 不动(spec 已说明)|
| 3. 定价表 | Task 6 |
| 4. tier_config 改造 | Task 3 |
| 5. Wallet 发放函数 | Task 4 |
| 6. 支付回调重写 | Task 5 |
| 7. Supporter Number 并发安全 | Task 5 内 `_allocate_supporter_number` + retry |
| 8. CreateOrderSerializer 校验 | Task 6 |
| 9. 定时任务 | Task 7 |
| 10. Quota API 字段 | Task 9 |
| 11. 替换清单 | Task 8 |
| 12. Migration | Task 1(数据迁移)+ Task 10(删字段)|

### Placeholder scan

无 TBD/TODO/"implement later"/"add appropriate error handling"。每个 step 都有完整代码或具体命令。

### Type consistency

- `effective_tier`(字符串)/ `is_supporter`(bool)/ `subscription_expires_at`(派生 property)的命名在所有 task 一致
- `pro_expires_at` / `max_expires_at` 字段名在 Task 1 引入,Task 2/5/6/7/8/9/10 全部沿用,无变体
- `grant_subscription_credits(tenant, tier, months)` / `grant_supporter_credits(tenant)` 签名在 Task 4 定义,Task 5 调用一致
- `SupporterSoldOutError` 类在 Task 5 定义并使用,无其他重定义
- `SUPPORTER_OVERLAY` 常量在 Task 3 定义,Task 3 使用,无其他变体名

### 已修订

- Task 2 中,`subscription_expires_at` @property 与既有同名字段冲突的处理:推迟到 Task 10 加;在 Task 2 把对应测试 skip 掉,Task 10 再 unskip。这避免了同一阶段同时存在字段和 property 的冲突。
- Task 8 的 `payments/views.py:288` 不需要单独处理(Task 5 重写已处理),但保留 grep sanity check 在 Step 4。
- Task 9 测试用了占位 URL `/api/v1/tenants/quota/`,在 Step 1 注释里写明"实施前 grep 真实 URL"。

---

## Followups(出 plan 后另开 tracker)

详见 `docs/superpowers/specs/2026-04-26-supporter-tier-decoupling-design.md` 的 Followups 段落:

1. 前端 Pricing 页根据 `is_supporter` 禁用 supporter 卡片
2. 前端 Pricing 页显示 supporter 剩余份数(`100 - count`)
3. 前端 Overview 页双时长展示
4. `monthly_credits` 字段改名为 `credits_per_month`
5. 过期通知机制(`check_subscription_expiry` 当前是 noop)
6. 退款 + 已支付订单撤销逻辑
7. Admin 后台"手动加时长"工具
8. e2e 测试账号在 free 限额下覆盖付费场景
