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
