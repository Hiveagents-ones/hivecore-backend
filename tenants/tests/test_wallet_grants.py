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
