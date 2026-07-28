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

    @override_settings(WALLET_TIER_CONFIG={
        "supporter": {
            "initial_balance": Decimal("0"),
            "overdraft_limit": Decimal("10.00"),
        },
    })
    def test_add_balance_links_refund_to_execution_round(self):
        from types import SimpleNamespace
        from uuid import uuid4
        from tenants.wallet import add_balance
        from tenants.models import WalletTransaction
        from unittest.mock import patch

        execution_round = SimpleNamespace(pk=uuid4())
        with patch.object(
            WalletTransaction.objects,
            "create",
            return_value=object(),
        ) as create:
            add_balance(
                self.t,
                Decimal("10.7847357000"),
                credits_amount=117,
                source="incident_reversal",
                transaction_type=WalletTransaction.TransactionType.REFUND,
                execution_round=execution_round,
            )

        assert create.call_args.kwargs["execution_round"] is execution_round
