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
        t = Tenant.objects.create(
            name=f"test-{tier_field}-{overdraft}",
            slug=f"test-{tier_field}-{overdraft}",
            overdraft_limit=Decimal(overdraft),
        )
        return t

    def test_pulls_up_from_zero_for_pro(self):
        from tenants.wallet import reconcile_overdraft
        from unittest.mock import patch
        t = self._make(overdraft="0")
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
