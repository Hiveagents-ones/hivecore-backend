# OSS CORS 修复 + 余额守卫真值化 + Overdraft 回填 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 修复用户 17882212132 反馈的工单上传失败 + 项目无法启动；同时治理 113 个老 tenant 的 overdraft 漂移、错误码 params 真值化。

**Architecture:** 后端守卫层与模型层 `Tenant.has_balance` 对齐；新增 `reconcile_overdraft` 工具函数 + 一次性 management command 回填；OSS CORS 用 `oss2` 写幂等脚本（pro-hive 加 ones、test-hives 加 onestest）。

**Tech Stack:** Django 5 / DRF, oss2 SDK, pytest, Decimal arithmetic.

**Spec:** `docs/superpowers/specs/2026-05-12-cors-and-balance-guard-design.md`

---

## File Structure

| Path | 责任 |
|---|---|
| `tenants/wallet.py` | 新增 `reconcile_overdraft(tenant)`；在 `add_balance` / `grant_subscription_credits` / `grant_supporter_credits` 末尾调用 |
| `tenants/guards.py` | `check_credits_balance` 改用 `tenant.has_balance` |
| `execution/views.py` | 4050003 / 4050002 BusinessError.params 真值化 |
| `tenants/management/commands/reconcile_overdraft.py` | 新增一次性 dry-run / apply 回填命令 |
| `scripts/oss_cors_reconcile.py` | 新增 oss2-based CORS 幂等脚本 |
| `tests/wallet_reconcile_overdraft_test.py` | reconcile_overdraft 单测 + invariant 接入测 |
| `tests/guards_overdraft_test.py` | check_credits_balance 边界 |
| `tests/business_error_balance_test.py` | ExecutionStartView 4050003 params 真值 |
| `tests/business_error_concurrent_test.py` | ExecutionStartView 4050002 params 真值 |
| `tests/reconcile_overdraft_command_test.py` | management command 行为 |
| `tests/oss_cors_reconcile_test.py` | oss2 mock 验证 rule 与 TARGET 一致 |

---

### Task 1: 新增 `reconcile_overdraft` 工具函数

**Files:**
- Modify: `tenants/wallet.py`（在文件末尾追加）
- Create: `tests/wallet_reconcile_overdraft_test.py`

- [ ] **Step 1: 写失败测试**

```python
# tests/wallet_reconcile_overdraft_test.py
"""Tests for reconcile_overdraft idempotent invariant."""
from decimal import Decimal
from django.test import TestCase, override_settings
from tenants.models import Tenant


@override_settings(WALLET_TIER_CONFIG={
    "free":      {"initial_balance": Decimal("0"), "overdraft_limit": Decimal("0")},
    "pro":       {"initial_balance": Decimal("0"), "overdraft_limit": Decimal("5.00")},
    "supporter": {"initial_balance": Decimal("0"), "overdraft_limit": Decimal("10.00")},
    "max":       {"initial_balance": Decimal("0"), "overdraft_limit": Decimal("20.00")},
})
class ReconcileOverdraftTest(TestCase):
    def _make(self, tier_field="effective_tier_value", overdraft="0"):
        # Use raw create to bypass initialize_wallet_for_tenant
        t = Tenant.objects.create(
            name=f"test-{tier_field}-{overdraft}",
            slug=f"test-{tier_field}-{overdraft}",
            overdraft_limit=Decimal(overdraft),
        )
        return t

    def test_pulls_up_from_zero_for_pro(self):
        from tenants.wallet import reconcile_overdraft
        t = self._make(overdraft="0")
        # Force effective_tier to 'pro' via a writable field if possible;
        # otherwise patch the property
        from unittest.mock import patch
        with patch.object(Tenant, "effective_tier", "pro"):
            changed = reconcile_overdraft(t)
        t.refresh_from_db()
        assert changed is True
        assert t.overdraft_limit == Decimal("5.00")

    def test_does_not_lower_above_target(self):
        from tenants.wallet import reconcile_overdraft
        from unittest.mock import patch
        t = self._make(overdraft="99999")
        with patch.object(Tenant, "effective_tier", "pro"):
            changed = reconcile_overdraft(t)
        t.refresh_from_db()
        assert changed is False
        assert t.overdraft_limit == Decimal("99999")

    def test_idempotent_at_target(self):
        from tenants.wallet import reconcile_overdraft
        from unittest.mock import patch
        t = self._make(overdraft="5.00")
        with patch.object(Tenant, "effective_tier", "pro"):
            changed = reconcile_overdraft(t)
        assert changed is False

    def test_free_tier_zero_target_no_change(self):
        from tenants.wallet import reconcile_overdraft
        from unittest.mock import patch
        t = self._make(overdraft="0")
        with patch.object(Tenant, "effective_tier", "free"):
            changed = reconcile_overdraft(t)
        assert changed is False
        t.refresh_from_db()
        assert t.overdraft_limit == Decimal("0")
```

- [ ] **Step 2: 跑测试看失败**

Run: `cd /opt/hivecore-backend && pytest tests/wallet_reconcile_overdraft_test.py -v`
Expected: 4 个 test 全部 FAIL with `ImportError: cannot import name 'reconcile_overdraft' from 'tenants.wallet'`

- [ ] **Step 3: 写实现**

在 `tenants/wallet.py` 末尾追加：

```python
def reconcile_overdraft(tenant: "Tenant") -> bool:
    """Pull overdraft_limit up to tier default if it is currently lower.

    Idempotent: only raises, never lowers. Preserves manually-set high values
    such as the 99999 admin override.

    Args:
        tenant (`Tenant`):
            Tenant instance.

    Returns:
        `bool`:
            True if overdraft_limit was changed, False otherwise.
    """
    from django.conf import settings
    from .models import Tenant

    target = settings.WALLET_TIER_CONFIG.get(
        tenant.effective_tier, {}
    ).get("overdraft_limit", Decimal("0"))

    if tenant.overdraft_limit >= target:
        return False

    with transaction.atomic():
        locked = Tenant.objects.select_for_update().get(pk=tenant.pk)
        if locked.overdraft_limit >= target:
            return False
        locked.overdraft_limit = target
        locked.save(update_fields=["overdraft_limit", "updated_at"])
        tenant.overdraft_limit = locked.overdraft_limit
        logger.info(
            f"[Wallet] reconcile_overdraft tenant {tenant.id} "
            f"({tenant.effective_tier}): -> ¥{target}"
        )
        return True
```

- [ ] **Step 4: 跑测试看通过**

Run: `cd /opt/hivecore-backend && pytest tests/wallet_reconcile_overdraft_test.py -v`
Expected: 4 PASS

- [ ] **Step 5: Commit**

```bash
git add tenants/wallet.py tests/wallet_reconcile_overdraft_test.py
git commit -m "feat(tenants): add reconcile_overdraft idempotent invariant"
```

---

### Task 2: 在 wallet 收入路径接入 `reconcile_overdraft`

**Files:**
- Modify: `tenants/wallet.py`（add_balance / grant_subscription_credits / grant_supporter_credits 末尾各调一次）
- Modify: `tests/wallet_reconcile_overdraft_test.py`（追加 invariant 接入测）

- [ ] **Step 1: 写失败测试**

在 `tests/wallet_reconcile_overdraft_test.py` 追加：

```python
class WalletReconcileInvariantTest(TestCase):
    def setUp(self):
        from tenants.models import Tenant
        from unittest.mock import patch
        self.t = Tenant.objects.create(
            name="invariant-test",
            slug="invariant-test",
            overdraft_limit=Decimal("0"),
            wallet_balance=Decimal("0"),
            credits_balance=0,
        )
        self._patch = patch.object(Tenant, "effective_tier", "supporter")
        self._patch.start()

    def tearDown(self):
        self._patch.stop()

    @override_settings(WALLET_TIER_CONFIG={
        "supporter": {"initial_balance": Decimal("0"), "overdraft_limit": Decimal("10.00")},
    })
    def test_add_balance_reconciles_overdraft(self):
        from tenants.wallet import add_balance
        add_balance(self.t, Decimal("5.00"), credits_amount=50, source="manual")
        self.t.refresh_from_db()
        assert self.t.overdraft_limit == Decimal("10.00")

    @override_settings(WALLET_TIER_CONFIG={
        "supporter": {"initial_balance": Decimal("0"), "overdraft_limit": Decimal("10.00")},
    })
    def test_grant_supporter_credits_reconciles_overdraft(self):
        from tenants.wallet import grant_supporter_credits
        grant_supporter_credits(self.t)
        self.t.refresh_from_db()
        assert self.t.overdraft_limit == Decimal("10.00")
```

- [ ] **Step 2: 跑测试看失败**

Run: `cd /opt/hivecore-backend && pytest tests/wallet_reconcile_overdraft_test.py::WalletReconcileInvariantTest -v`
Expected: 2 FAIL — `assert Decimal('0') == Decimal('10.00')`

- [ ] **Step 3: 在 wallet 函数末尾接入**

在 `tenants/wallet.py:add_balance` 函数 `with transaction.atomic():` 块结束后、`return txn` 之前，追加一行：

```python
        # Pull overdraft up to tier default if it has drifted (idempotent)
        reconcile_overdraft(tenant)

        return txn
```

同样在 `grant_subscription_credits` 和 `grant_supporter_credits` 函数 `with transaction.atomic():` 块结束后、`return txn` 之前各追加一行 `reconcile_overdraft(tenant)`。

- [ ] **Step 4: 跑测试看通过**

Run: `cd /opt/hivecore-backend && pytest tests/wallet_reconcile_overdraft_test.py -v`
Expected: 6 PASS

- [ ] **Step 5: Commit**

```bash
git add tenants/wallet.py tests/wallet_reconcile_overdraft_test.py
git commit -m "feat(tenants): wire reconcile_overdraft into add_balance and grant paths"
```

---

### Task 3: 守卫真值化 — `check_credits_balance` 改用 `has_balance`

**Files:**
- Modify: `tenants/guards.py:166-181`
- Create: `tests/guards_overdraft_test.py`

- [ ] **Step 1: 写失败测试**

```python
# tests/guards_overdraft_test.py
"""Boundary tests for check_credits_balance with overdraft semantics."""
from decimal import Decimal
from django.test import TestCase
from tenants.models import Tenant


class CheckCreditsBalanceOverdraftTest(TestCase):
    def _make(self, credits, wallet, overdraft):
        return Tenant.objects.create(
            name=f"t-{credits}-{wallet}-{overdraft}",
            slug=f"t-{credits}-{wallet}-{overdraft}",
            credits_balance=credits,
            wallet_balance=Decimal(wallet),
            overdraft_limit=Decimal(overdraft),
        )

    def test_negative_credits_but_overdraft_covers(self):
        from tenants.guards import check_credits_balance
        t = self._make(credits=-50, wallet="-5", overdraft="10")
        ok, _ = check_credits_balance(t)
        assert ok is True

    def test_overdraft_exactly_consumed(self):
        from tenants.guards import check_credits_balance
        t = self._make(credits=0, wallet="-3.5", overdraft="3.5")
        ok, _ = check_credits_balance(t)
        # available = -3.5 + 3.5 = 0; require > 0
        assert ok is False

    def test_positive_credits_zero_overdraft(self):
        from tenants.guards import check_credits_balance
        t = self._make(credits=10, wallet="1", overdraft="0")
        ok, _ = check_credits_balance(t)
        assert ok is True

    def test_zero_overdraft_negative_wallet(self):
        from tenants.guards import check_credits_balance
        t = self._make(credits=-21, wallet="-0.38", overdraft="0")
        ok, _ = check_credits_balance(t)
        assert ok is False
```

- [ ] **Step 2: 跑测试看失败**

Run: `cd /opt/hivecore-backend && pytest tests/guards_overdraft_test.py -v`
Expected: `test_negative_credits_but_overdraft_covers` 和 `test_zero_overdraft_negative_wallet` 中至少一个 FAIL（当前实现只看 credits_balance > 0，会错判）

- [ ] **Step 3: 修守卫**

替换 `tenants/guards.py:166-181`：

```python
def check_credits_balance(tenant) -> tuple[bool, str]:
    """Check if tenant has positive available balance.

    Available balance = wallet_balance + overdraft_limit. Aligns with
    `Tenant.has_balance` so guards and model truth match.

    Args:
        tenant: Tenant instance.

    Returns:
        (allowed, message) tuple.
    """
    if tenant.has_balance:
        return True, (
            f"Credits: {tenant.credits_balance}, "
            f"available: ¥{tenant.get_available_balance():.2f}"
        )
    return False, (
        "Insufficient balance to start a new task. "
        "Please recharge your account."
    )
```

- [ ] **Step 4: 跑测试看通过**

Run: `cd /opt/hivecore-backend && pytest tests/guards_overdraft_test.py -v`
Expected: 4 PASS

- [ ] **Step 5: Commit**

```bash
git add tenants/guards.py tests/guards_overdraft_test.py
git commit -m "fix(tenants): align check_credits_balance with has_balance (overdraft-aware)"
```

---

### Task 4: `execution/views.py` 错误码 params 真值化

**Files:**
- Modify: `execution/views.py:507-516`
- Create: `tests/business_error_balance_test.py`
- Create: `tests/business_error_concurrent_test.py`

- [ ] **Step 1: 写失败测试**

```python
# tests/business_error_balance_test.py
"""ExecutionStartView 4050003 params should carry real credits_balance."""
from decimal import Decimal
import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient
from tenants.models import Tenant, TenantUser
from api.models import Project


@pytest.fixture
def insufficient_user(db):
    User = get_user_model()
    u = User.objects.create(username="u-insuf", password="x")
    t = Tenant.objects.create(
        name="t-insuf", slug="t-insuf",
        credits_balance=-21,
        wallet_balance=Decimal("-0.38"),
        overdraft_limit=Decimal("0"),
    )
    TenantUser.objects.create(tenant=t, user=u, role="owner")
    return u, t


def test_4050003_params_balance_is_real(insufficient_user, client):
    u, t = insufficient_user
    client = APIClient()
    client.force_authenticate(user=u)
    # Force tenant on request via header or middleware
    p = Project.objects.create(tenant=t, name="proj-test", status="draft")
    resp = client.post(
        f"/api/v1/execution/projects/{p.id}/start/",
        {"requirement": "test", "max_rounds": 1},
        format="json",
    )
    assert resp.status_code == 422
    body = resp.json()
    assert body.get("code") == 4050003
    # params.balance should be real credits_balance, not literal "0"
    assert body.get("params", {}).get("balance") == "-21"
```

```python
# tests/business_error_concurrent_test.py
"""ExecutionStartView 4050002 params should carry real tier/current/max."""
from decimal import Decimal
import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient
from tenants.models import Tenant, TenantUser
from api.models import Project
from execution.models import ExecutionRound


@pytest.fixture
def maxed_concurrent_user(db, settings):
    User = get_user_model()
    u = User.objects.create(username="u-conc", password="x")
    t = Tenant.objects.create(
        name="t-conc", slug="t-conc",
        credits_balance=100,
        wallet_balance=Decimal("10"),
        overdraft_limit=Decimal("0"),
    )
    TenantUser.objects.create(tenant=t, user=u, role="owner")
    # Saturate concurrent limit (free tier = 1)
    p = Project.objects.create(tenant=t, name="p-saturate", status="draft")
    ExecutionRound.objects.create(
        tenant=t, project=p, round_number=1,
        requirement_text="x", status="running",
    )
    return u, t, p


def test_4050002_params_carry_real_tier_and_counts(maxed_concurrent_user):
    u, t, p_existing = maxed_concurrent_user
    client = APIClient()
    client.force_authenticate(user=u)
    p2 = Project.objects.create(tenant=t, name="p-new", status="draft")
    resp = client.post(
        f"/api/v1/execution/projects/{p2.id}/start/",
        {"requirement": "test", "max_rounds": 1},
        format="json",
    )
    assert resp.status_code == 422
    body = resp.json()
    assert body.get("code") == 4050002
    params = body.get("params", {})
    assert params.get("tier") == "free"  # default tier
    assert params.get("current") == "1"
    assert params.get("max") == "1"  # free tier max_concurrent_tasks=1
```

- [ ] **Step 2: 跑测试看失败**

Run: `cd /opt/hivecore-backend && pytest tests/business_error_balance_test.py tests/business_error_concurrent_test.py -v`
Expected: 2 FAIL — params 是 `"0"` / `"N/A"` 不是真实值

- [ ] **Step 3: 改 view**

替换 `execution/views.py:507-516`：

```python
            from tenants.guards import check_credits_balance, check_concurrent_tasks

            can, msg = check_credits_balance(tenant)
            if not can:
                raise BusinessError(
                    4050003,
                    params={"balance": str(tenant.credits_balance)},
                )

            can, msg = check_concurrent_tasks(tenant)
            if not can:
                from execution.models import ExecutionRound
                from tenants.tier_config import get_effective_limits
                running = ExecutionRound.objects.filter(
                    tenant=tenant, status__in=("pending", "running"),
                ).count()
                limits = get_effective_limits(tenant)
                raise BusinessError(
                    4050002,
                    params={
                        "tier": tenant.effective_tier,
                        "current": str(running),
                        "max": str(limits.max_concurrent_tasks),
                    },
                )
```

- [ ] **Step 4: 跑测试看通过**

Run: `cd /opt/hivecore-backend && pytest tests/business_error_balance_test.py tests/business_error_concurrent_test.py -v`
Expected: 2 PASS

- [ ] **Step 5: Commit**

```bash
git add execution/views.py tests/business_error_balance_test.py tests/business_error_concurrent_test.py
git commit -m "fix(execution): 4050002/4050003 BusinessError.params carry real values"
```

---

### Task 5: `reconcile_overdraft` 一次性回填 management command

**Files:**
- Create: `tenants/management/commands/reconcile_overdraft.py`
- Create: `tests/reconcile_overdraft_command_test.py`

- [ ] **Step 1: 写失败测试**

```python
# tests/reconcile_overdraft_command_test.py
"""Tests for reconcile_overdraft management command."""
from decimal import Decimal
from io import StringIO
from django.core.management import call_command
from django.test import TestCase, override_settings
from tenants.models import Tenant
from unittest.mock import patch


@override_settings(WALLET_TIER_CONFIG={
    "free":      {"initial_balance": Decimal("0"), "overdraft_limit": Decimal("0")},
    "pro":       {"initial_balance": Decimal("0"), "overdraft_limit": Decimal("5.00")},
    "supporter": {"initial_balance": Decimal("0"), "overdraft_limit": Decimal("10.00")},
    "max":       {"initial_balance": Decimal("0"), "overdraft_limit": Decimal("20.00")},
})
class ReconcileOverdraftCommandTest(TestCase):
    def setUp(self):
        # one tenant per tier with overdraft=0; one with overdraft=99999
        self.t_pro = Tenant.objects.create(
            name="pro-old", slug="pro-old", overdraft_limit=Decimal("0"),
        )
        self.t_supporter = Tenant.objects.create(
            name="supp-old", slug="supp-old", overdraft_limit=Decimal("0"),
        )
        self.t_max = Tenant.objects.create(
            name="max-old", slug="max-old", overdraft_limit=Decimal("0"),
        )
        self.t_admin = Tenant.objects.create(
            name="admin", slug="admin", overdraft_limit=Decimal("99999"),
        )
        self.t_free = Tenant.objects.create(
            name="free-old", slug="free-old", overdraft_limit=Decimal("0"),
        )
        # Map effective_tier per tenant via patch in each test
        self._tier_map = {
            self.t_pro.id: "pro",
            self.t_supporter.id: "supporter",
            self.t_max.id: "max",
            self.t_admin.id: "pro",
            self.t_free.id: "free",
        }

    def _patched_property(self):
        tier_map = self._tier_map
        def fake_property(self_):
            return tier_map.get(self_.id, "free")
        return patch.object(Tenant, "effective_tier", property(fake_property))

    def test_dry_run_does_not_write(self):
        with self._patched_property():
            out = StringIO()
            call_command("reconcile_overdraft", "--dry-run", stdout=out)
        self.t_pro.refresh_from_db()
        assert self.t_pro.overdraft_limit == Decimal("0")  # not written
        assert "would update" in out.getvalue().lower() or "dry-run" in out.getvalue().lower()

    def test_apply_writes_per_tier(self):
        with self._patched_property():
            call_command("reconcile_overdraft", "--apply")
        self.t_pro.refresh_from_db()
        self.t_supporter.refresh_from_db()
        self.t_max.refresh_from_db()
        self.t_admin.refresh_from_db()
        self.t_free.refresh_from_db()
        assert self.t_pro.overdraft_limit == Decimal("5.00")
        assert self.t_supporter.overdraft_limit == Decimal("10.00")
        assert self.t_max.overdraft_limit == Decimal("20.00")
        assert self.t_admin.overdraft_limit == Decimal("99999")  # preserved
        assert self.t_free.overdraft_limit == Decimal("0")  # already at target
```

- [ ] **Step 2: 跑测试看失败**

Run: `cd /opt/hivecore-backend && pytest tests/reconcile_overdraft_command_test.py -v`
Expected: FAIL — `Unknown command 'reconcile_overdraft'`

- [ ] **Step 3: 写命令**

```python
# tenants/management/commands/reconcile_overdraft.py
"""One-shot management command to backfill overdraft_limit per tier.

Usage:
    python manage.py reconcile_overdraft --dry-run
    python manage.py reconcile_overdraft --apply
"""
import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from django.core.management.base import BaseCommand
from django.db import transaction


class Command(BaseCommand):
    help = "Backfill tenant.overdraft_limit to tier default (idempotent)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply", action="store_true",
            help="Write changes to DB. Without this flag, runs in dry-run mode.",
        )
        parser.add_argument(
            "--backup-path", default=None,
            help="Path to dump pre-change snapshot JSON (defaults to "
                 "overdraft_backup_<ts>.json in CWD).",
        )

    def handle(self, *args, **opts):
        from django.conf import settings
        from tenants.models import Tenant

        tier_config = settings.WALLET_TIER_CONFIG
        apply_changes = opts["apply"]

        backup_path = Path(
            opts.get("backup_path")
            or f"overdraft_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        )

        rows = []
        diffs = []
        for t in Tenant.objects.all():
            target = tier_config.get(t.effective_tier, {}).get(
                "overdraft_limit", Decimal("0")
            )
            rows.append({
                "id": str(t.id), "name": t.name,
                "tier": t.effective_tier,
                "overdraft_limit_before": str(t.overdraft_limit),
                "overdraft_limit_target": str(target),
            })
            if t.overdraft_limit < target:
                diffs.append((t, target))

        self.stdout.write(
            f"Total tenants: {len(rows)}, would update: {len(diffs)}"
        )
        for t, target in diffs[:10]:
            self.stdout.write(
                f"  - {t.name} ({t.effective_tier}): "
                f"¥{t.overdraft_limit} -> ¥{target}"
            )
        if len(diffs) > 10:
            self.stdout.write(f"  ... and {len(diffs) - 10} more")

        if not apply_changes:
            self.stdout.write(self.style.WARNING("dry-run: no DB writes"))
            return

        # Dump backup before writing
        backup_path.write_text(json.dumps(rows, indent=2, ensure_ascii=False))
        self.stdout.write(f"Backup written to {backup_path}")

        updated = 0
        with transaction.atomic():
            for t, target in diffs:
                locked = Tenant.objects.select_for_update().get(pk=t.pk)
                if locked.overdraft_limit < target:
                    locked.overdraft_limit = target
                    locked.save(update_fields=["overdraft_limit", "updated_at"])
                    updated += 1
        self.stdout.write(self.style.SUCCESS(f"Updated {updated} tenants"))
```

- [ ] **Step 4: 跑测试看通过**

Run: `cd /opt/hivecore-backend && pytest tests/reconcile_overdraft_command_test.py -v`
Expected: 2 PASS

- [ ] **Step 5: Commit**

```bash
git add tenants/management/commands/reconcile_overdraft.py tests/reconcile_overdraft_command_test.py
git commit -m "feat(tenants): add reconcile_overdraft management command"
```

---

### Task 6: OSS CORS reconcile 脚本

**Files:**
- Create: `scripts/oss_cors_reconcile.py`
- Create: `tests/oss_cors_reconcile_test.py`

- [ ] **Step 1: 写失败测试**

```python
# tests/oss_cors_reconcile_test.py
"""Tests for oss_cors_reconcile script (mock oss2 client)."""
import json
from pathlib import Path
from unittest.mock import MagicMock, patch
import pytest


def test_target_table_includes_required_origins():
    from scripts.oss_cors_reconcile import TARGET
    assert "https://ones.yisuitec.com" in TARGET["pro-hive"]
    assert "https://onestest.yisuitec.com" in TARGET["test-hives"]
    assert "https://bit.yisuitec.com" in TARGET["pro-hive"]


def test_dry_run_does_not_call_put(tmp_path):
    from scripts.oss_cors_reconcile import reconcile

    fake_bucket = MagicMock()
    fake_bucket.get_bucket_cors.return_value = MagicMock(rules=[])
    with patch("scripts.oss_cors_reconcile._get_bucket", return_value=fake_bucket):
        reconcile(apply=False, backup_dir=tmp_path)

    fake_bucket.put_bucket_cors.assert_not_called()


def test_apply_writes_backup_and_puts_cors(tmp_path):
    from scripts.oss_cors_reconcile import reconcile

    fake_bucket = MagicMock()
    # simulate existing rule (only bit allowed)
    existing_rule = MagicMock()
    existing_rule.allowed_origins = ["https://bit.yisuitec.com"]
    existing_rule.allowed_methods = ["GET", "PUT", "POST", "HEAD"]
    existing_rule.allowed_headers = ["content-type"]
    existing_rule.expose_headers = ["ETag", "x-oss-request-id"]
    existing_rule.max_age_seconds = 3600
    fake_bucket.get_bucket_cors.return_value = MagicMock(rules=[existing_rule])

    with patch("scripts.oss_cors_reconcile._get_bucket", return_value=fake_bucket):
        reconcile(apply=True, backup_dir=tmp_path)

    fake_bucket.put_bucket_cors.assert_called()
    backup_files = list(tmp_path.glob("oss-cors-backup-*.json"))
    assert backup_files, "expected backup JSON written"
```

- [ ] **Step 2: 跑测试看失败**

Run: `cd /opt/hivecore-backend && pytest tests/oss_cors_reconcile_test.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'scripts.oss_cors_reconcile'`

- [ ] **Step 3: 写脚本**

```python
# scripts/oss_cors_reconcile.py
"""Idempotent OSS bucket CORS reconcile.

Declares per-bucket target Origin allowlist; backs up current rules; writes
target rules only when --apply is passed.

Usage:
    python scripts/oss_cors_reconcile.py --dry-run
    python scripts/oss_cors_reconcile.py --apply
    python scripts/oss_cors_reconcile.py --from-backup oss-cors-backup-pro-hive-20260512.json
"""
import argparse
import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

# Source-of-truth Origin allowlist per bucket. Add new sub-sites here.
TARGET = {
    "pro-hive": [
        "https://bit.yisuitec.com",
        "https://ones.yisuitec.com",
        "http://localhost:5173",
    ],
    "test-hives": [
        "https://bittest.yisuitec.com",
        "https://onestest.yisuitec.com",
        "http://localhost:5173",
    ],
}

RULE_TEMPLATE = {
    "allowed_methods": ["GET", "PUT", "POST", "HEAD"],
    "allowed_headers": ["content-type"],
    "expose_headers": ["ETag", "x-oss-request-id"],
    "max_age_seconds": 3600,
}


def _get_bucket(bucket_name: str):
    """Lazy import oss2 to allow unit tests to mock without aliyun SDK."""
    import oss2
    endpoint = os.environ.get("OSS_ENDPOINT", "https://oss-cn-hangzhou.aliyuncs.com")
    access_key = os.environ["OSS_ACCESS_KEY_ID"]
    secret_key = os.environ["OSS_ACCESS_KEY_SECRET"]
    auth = oss2.Auth(access_key, secret_key)
    return oss2.Bucket(auth, endpoint, bucket_name)


def _build_rules(origins):
    import oss2
    return [oss2.models.CorsRule(
        allowed_origins=origins,
        allowed_methods=RULE_TEMPLATE["allowed_methods"],
        allowed_headers=RULE_TEMPLATE["allowed_headers"],
        expose_headers=RULE_TEMPLATE["expose_headers"],
        max_age_seconds=RULE_TEMPLATE["max_age_seconds"],
    )]


def _serialize_rule(rule):
    return {
        "allowed_origins": list(rule.allowed_origins or []),
        "allowed_methods": list(rule.allowed_methods or []),
        "allowed_headers": list(rule.allowed_headers or []),
        "expose_headers": list(rule.expose_headers or []),
        "max_age_seconds": rule.max_age_seconds,
    }


def reconcile(apply: bool, backup_dir: Path = Path(".")):
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    for bucket_name, target_origins in TARGET.items():
        bucket = _get_bucket(bucket_name)

        # Snapshot current rules
        try:
            current = bucket.get_bucket_cors()
            current_rules = [_serialize_rule(r) for r in current.rules]
        except Exception as e:
            logger.warning(f"[{bucket_name}] no CORS or fetch failed: {e}")
            current_rules = []

        diff_msg = (
            f"[{bucket_name}] current_origins="
            f"{[r['allowed_origins'] for r in current_rules]} "
            f"-> target={target_origins}"
        )
        print(diff_msg)

        if not apply:
            continue

        backup_path = backup_dir / f"oss-cors-backup-{bucket_name}-{ts}.json"
        backup_path.write_text(
            json.dumps(current_rules, indent=2, ensure_ascii=False)
        )
        print(f"[{bucket_name}] backup -> {backup_path}")

        new_rules = _build_rules(target_origins)
        import oss2
        bucket.put_bucket_cors(oss2.models.BucketCors(new_rules))
        print(f"[{bucket_name}] applied {len(target_origins)} origin(s)")


def restore_from_backup(backup_path: Path):
    data = json.loads(backup_path.read_text())
    bucket_name = backup_path.stem.split("-")[3]  # oss-cors-backup-<bucket>-<ts>
    bucket = _get_bucket(bucket_name)
    import oss2
    rules = [oss2.models.CorsRule(**rule) for rule in data]
    bucket.put_bucket_cors(oss2.models.BucketCors(rules))
    print(f"[{bucket_name}] restored {len(rules)} rule(s) from {backup_path}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--from-backup", type=Path, default=None)
    parser.add_argument("--backup-dir", type=Path, default=Path("."))
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO)

    if args.from_backup:
        restore_from_backup(args.from_backup)
        return

    reconcile(apply=args.apply, backup_dir=args.backup_dir)


if __name__ == "__main__":
    main()
```

确保 `scripts/__init__.py` 存在（让 pytest 能 import）：

```bash
test -f scripts/__init__.py || touch scripts/__init__.py
```

- [ ] **Step 4: 跑测试看通过**

Run: `cd /opt/hivecore-backend && pytest tests/oss_cors_reconcile_test.py -v`
Expected: 3 PASS

- [ ] **Step 5: Commit**

```bash
git add scripts/oss_cors_reconcile.py scripts/__init__.py tests/oss_cors_reconcile_test.py
git commit -m "feat(scripts): idempotent OSS bucket CORS reconcile"
```

---

### Task 7: Staging 部署 + 验证

> 按 staging-only 原则，prod 由用户手动触发；不要在本任务里 merge 到 prod 或重启 prod 服务。

- [ ] **Step 1: 推到 staging 并部署 backend**

```bash
git push origin aliyun  # staging branch
bash scripts/staging-services.sh deploy
bash scripts/staging-services.sh status
```

Expected: hivecore-backend / celery / celery-chat 全部 active。

- [ ] **Step 2: 跑 reconcile_overdraft dry-run**

```bash
ssh aliyun-staging "cd /opt/hivecore-backend && source activate_env.sh && /opt/miniconda3/envs/venv-uv/bin/python manage.py reconcile_overdraft --dry-run"
```

Expected stdout 显示 `would update: <N>`，列出 ≥1 个 tenant 的 before / after 对比。

- [ ] **Step 3: 跑 reconcile_overdraft --apply**

```bash
ssh aliyun-staging "cd /opt/hivecore-backend && source activate_env.sh && /opt/miniconda3/envs/venv-uv/bin/python manage.py reconcile_overdraft --apply"
```

Expected: `Updated <N> tenants` + `Backup written to overdraft_backup_<ts>.json`。

- [ ] **Step 4: 验证 staging 数据库**

```bash
ssh aliyun-staging "cd /opt/hivecore-backend && source activate_env.sh && /opt/miniconda3/envs/venv-uv/bin/python manage.py shell -c \"
from tenants.models import Tenant
zero_non_free = sum(
    1 for t in Tenant.objects.filter(overdraft_limit=0)
    if t.effective_tier != 'free'
)
print(f'overdraft=0 non-free: {zero_non_free}')
\""
```

Expected: `overdraft=0 non-free: 0`。

- [ ] **Step 5: 跑 OSS CORS reconcile dry-run**

```bash
ssh aliyun-staging "cd /opt/hivecore-backend && source activate_env.sh && /opt/miniconda3/envs/venv-uv/bin/python scripts/oss_cors_reconcile.py --dry-run"
```

Expected stdout 显示 `[pro-hive] current_origins=...` + `[test-hives] current_origins=...` diff 摘要。

- [ ] **Step 6: 跑 OSS CORS reconcile --apply**

```bash
ssh aliyun-staging "cd /opt/hivecore-backend && source activate_env.sh && /opt/miniconda3/envs/venv-uv/bin/python scripts/oss_cors_reconcile.py --apply --backup-dir /tmp/oss-cors-backup"
```

Expected: 每个 bucket 输出 `backup -> ...` + `applied N origin(s)`。

- [ ] **Step 7: preflight 验证**

```bash
ssh aliyun-staging "for ORIGIN in https://ones.yisuitec.com https://bit.yisuitec.com http://localhost:5173; do echo -n \"pro-hive <- \$ORIGIN: \"; curl -sS -o /dev/null -w '%{http_code}' -X OPTIONS 'https://pro-hive.oss-cn-hangzhou.aliyuncs.com/diag.txt' -H \"Origin: \$ORIGIN\" -H 'Access-Control-Request-Method: PUT' -H 'Access-Control-Request-Headers: content-type'; echo; done; for ORIGIN in https://onestest.yisuitec.com https://bittest.yisuitec.com; do echo -n \"test-hives <- \$ORIGIN: \"; curl -sS -o /dev/null -w '%{http_code}' -X OPTIONS 'https://test-hives.oss-cn-hangzhou.aliyuncs.com/diag.txt' -H \"Origin: \$ORIGIN\" -H 'Access-Control-Request-Method: PUT' -H 'Access-Control-Request-Headers: content-type'; echo; done"
```

Expected: 5 行全 `200`。

- [ ] **Step 8: 等用户确认后 promote 到 prod**

向用户报告 staging 验证通过，等用户确认"可以合 prod"后才 cherry-pick / merge / 重启 prod。

---

## Self-Review

**Spec coverage：**
- 改动一 OSS CORS → Task 6 + 7
- 改动二 守卫真值化 → Task 3 + 4
- 改动三 overdraft 回填 + 不变式 → Task 1 + 2 + 5
- 测试矩阵 6 项 → 6 个 test 文件全部对应
- 验收标准 7 项 → Task 7 step 4/7 + 单测覆盖

**Type / 命名一致性：**
- `reconcile_overdraft(tenant) -> bool` 在 Task 1 定义，Task 2 / 5 调用一致
- `TARGET` / `RULE_TEMPLATE` 在 Task 6 定义，Task 6 测试中引用一致
- 错误码 `4050002` / `4050003` 全文一致

**Placeholder 扫描：** 无 TODO / TBD / "implement later"。

