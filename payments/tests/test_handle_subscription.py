"""Tests for AlipayNotifyView._handle_subscription (rewritten for buckets)."""
from datetime import timedelta
from decimal import Decimal
import pytest
from dateutil.relativedelta import relativedelta
from django.contrib.auth.models import User
from django.utils import timezone

from tenants.models import Tenant
from payments.models import PaymentOrder
from payments.views import AlipayNotifyView


# Tolerance for timestamp assertions: implementation calls timezone.now()
# once inside the transaction; tests sample timezone.now() before/after.
# All wall-clock differences should be < 5 seconds in any reasonable env.
TOLERANCE_SECONDS = 5


def _assert_close(actual, expected, label=''):
    """Assert two datetimes are within TOLERANCE_SECONDS of each other."""
    diff = abs((actual - expected).total_seconds())
    assert diff < TOLERANCE_SECONDS, (
        f"{label} off by {diff}s (actual={actual}, expected={expected})"
    )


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
        # base = now_at_call (>= before, within < 1s); expected ~= before + 1mo
        expected = before + relativedelta(months=1)
        _assert_close(t.pro_expires_at, expected, 'pro_expires_at')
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
        # base = existing (future, > now); expected = existing + 1mo
        expected = existing + relativedelta(months=1)
        _assert_close(t.pro_expires_at, expected, 'pro_expires_at')
        assert t.credits_balance == 500


@pytest.mark.django_db
class TestMax:
    def test_buy_max_1mo_no_existing(self, user_tenant):
        u, t = user_tenant
        order = _make_order(t, u, 'max', months=1)
        before = timezone.now()
        AlipayNotifyView._handle_subscription(order)
        t.refresh_from_db()
        expected = before + relativedelta(months=1)
        _assert_close(t.max_expires_at, expected, 'max_expires_at')
        assert t.pro_expires_at is None
        assert t.credits_balance == 2000

    def test_buy_max_extends_pro_when_active(self, user_tenant):
        """Buy max 1mo while pro active 15d → max=+1mo, pro=existing+1mo."""
        u, t = user_tenant
        pro_existing = timezone.now() + timedelta(days=15)
        t.pro_expires_at = pro_existing
        t.save()
        before = timezone.now()
        order = _make_order(t, u, 'max', months=1)
        AlipayNotifyView._handle_subscription(order)
        t.refresh_from_db()
        # Pro shifted from existing by relativedelta(months=1)
        pro_expected = pro_existing + relativedelta(months=1)
        _assert_close(t.pro_expires_at, pro_expected, 'pro_expires_at')
        # Max set to now + 1mo (no existing max)
        max_expected = before + relativedelta(months=1)
        _assert_close(t.max_expires_at, max_expected, 'max_expires_at')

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
        # Max +1mo
        assert t.max_expires_at > timezone.now()


@pytest.mark.django_db
class TestSupporter:
    def test_buy_supporter_no_existing(self, user_tenant):
        u, t = user_tenant
        before = timezone.now()
        order = _make_order(t, u, 'supporter', months=1)
        AlipayNotifyView._handle_subscription(order)
        t.refresh_from_db()
        # Max = now + 1mo
        expected = before + relativedelta(months=1)
        _assert_close(t.max_expires_at, expected, 'max_expires_at')
        # Supporter number assigned (#001 first)
        assert t.supporter_number is not None
        assert int(t.supporter_number) == 1
        # 1680 credits
        assert t.credits_balance == 1680

    def test_buy_supporter_shifts_active_pro(self, user_tenant):
        """Pro 20d active + buy supporter → pro shifted by relativedelta(1mo)."""
        u, t = user_tenant
        pro_existing = timezone.now() + timedelta(days=20)
        t.pro_expires_at = pro_existing
        t.save()
        order = _make_order(t, u, 'supporter')
        AlipayNotifyView._handle_subscription(order)
        t.refresh_from_db()
        # Pro shifted by relativedelta(months=1)
        pro_expected = pro_existing + relativedelta(months=1)
        _assert_close(t.pro_expires_at, pro_expected, 'pro_expires_at')

    def test_buy_supporter_with_existing_max(self, user_tenant):
        """Existing max 15d + buy supporter → max=existing+1mo."""
        u, t = user_tenant
        max_existing = timezone.now() + timedelta(days=15)
        t.max_expires_at = max_existing
        t.save()
        order = _make_order(t, u, 'supporter')
        AlipayNotifyView._handle_subscription(order)
        t.refresh_from_db()
        expected = max_existing + relativedelta(months=1)
        _assert_close(t.max_expires_at, expected, 'max_expires_at')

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
        before = timezone.now()
        order = _make_order(t, u, 'supporter', months=12)
        AlipayNotifyView._handle_subscription(order)
        t.refresh_from_db()
        # Still exactly 1 calendar month, NOT 12
        expected = before + relativedelta(months=1)
        _assert_close(t.max_expires_at, expected, 'max_expires_at')

    def test_buy_supporter_retries_on_conflict(self, user_tenant, monkeypatch):
        """If first allocation collides, nested savepoint retry should succeed."""
        u, t = user_tenant
        # Pre-existing #005
        Tenant.objects.create(name='other', slug='other', api_key='ko',
                              supporter_number='005')

        # Mock _allocate_supporter_number: 1st call returns 5 (collision), 2nd uses real
        from payments import views as views_module
        real = views_module._allocate_supporter_number
        call_count = {'n': 0}

        def fake_alloc():
            call_count['n'] += 1
            if call_count['n'] == 1:
                return 5  # will collide with existing #005
            return real()

        monkeypatch.setattr(views_module, '_allocate_supporter_number', fake_alloc)

        order = _make_order(t, u, 'supporter')
        AlipayNotifyView._handle_subscription(order)
        t.refresh_from_db()
        assert t.supporter_number == '006'  # retry succeeded with real allocator
        assert call_count['n'] >= 2
