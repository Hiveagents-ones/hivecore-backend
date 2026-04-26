"""Tests for CreateOrderSerializer subscription validation."""
from decimal import Decimal
import pytest
from django.contrib.auth.models import User
from rest_framework.test import APIRequestFactory

from tenants.models import Tenant, TenantUser  # 注意:实际是 TenantUser 不是 TenantMember
from payments.serializers import CreateOrderSerializer, SUBSCRIPTION_PRICES


@pytest.fixture
def user_tenant(db):
    u = User.objects.create(username='phone_test')
    t = Tenant.objects.create(name='t', slug='t', api_key='k')
    TenantUser.objects.create(tenant=t, user=u, role='owner')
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
