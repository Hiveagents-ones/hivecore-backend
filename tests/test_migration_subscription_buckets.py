"""Test data migration for subscription buckets refactor."""
from datetime import datetime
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
        # 实际模型名是 TenantUser（不是 TenantMember）
        TenantUser = self.old_state.apps.get_model('tenants', 'TenantUser')
        PaymentOrder = self.old_state.apps.get_model('payments', 'PaymentOrder')

        # Internal test account (must remain max permanently)
        u_internal = User.objects.create(username='phone_13390592386')
        t_internal = Tenant.objects.create(
            name='internal', slug='internal', tier='pro',
            subscription_expires_at=None, api_key='k1',
        )
        TenantUser.objects.create(tenant=t_internal, user=u_internal, role='owner')

        # Normal pro tenant with expires_at set
        u_pro = User.objects.create(username='phone_18800001111')
        t_pro = Tenant.objects.create(
            name='pro_user', slug='pro-user', tier='pro',
            subscription_expires_at=make_aware(datetime(2026, 6, 1, 0, 0, 0)),
            api_key='k2',
        )
        TenantUser.objects.create(tenant=t_pro, user=u_pro, role='owner')

        # Free tenant
        u_free = User.objects.create(username='phone_18800002222')
        t_free = Tenant.objects.create(
            name='free_user', slug='free-user', tier='free',
            subscription_expires_at=None, api_key='k3',
        )
        TenantUser.objects.create(tenant=t_free, user=u_free, role='owner')

        # Normal max tenant with expires_at set
        u_max = User.objects.create(username='phone_18800003333')
        t_max = Tenant.objects.create(
            name='max_user', slug='max-user', tier='max',
            subscription_expires_at=make_aware(datetime(2026, 7, 15, 12, 0, 0)),
            api_key='k4',
        )
        TenantUser.objects.create(tenant=t_max, user=u_max, role='owner')

        # Pending payment order
        PaymentOrder.objects.create(
            tenant=t_pro, user=u_pro, order_no='HC_TEST_PENDING',
            amount_cny=29, amount_usd=4, exchange_rate='0.14',
            payment_method='alipay', order_type='subscription',
            status='pending', subscription_tier='pro', subscription_months=1,
            qr_code_url='https://example.com',
            expired_at=make_aware(datetime(2099, 1, 1)),
        )

        # Paid payment order — must NOT be touched by migration
        PaymentOrder.objects.create(
            tenant=t_pro, user=u_pro, order_no='HC_TEST_PAID',
            amount_cny=29, amount_usd=4, exchange_rate='0.14',
            payment_method='alipay', order_type='subscription',
            status='paid', subscription_tier='pro', subscription_months=1,
            qr_code_url='https://example.com',
            expired_at=make_aware(datetime(2099, 1, 1)),
            paid_at=make_aware(datetime(2026, 4, 23, 10, 0, 0)),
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

    def test_max_tenant_migrates_to_max_expires_at(self):
        Tenant = self.new_state.apps.get_model('tenants', 'Tenant')
        t = Tenant.objects.get(slug='max-user')
        assert t.max_expires_at == make_aware(datetime(2026, 7, 15, 12, 0, 0))
        assert t.pro_expires_at is None

    def test_pending_orders_cancelled(self):
        PaymentOrder = self.new_state.apps.get_model('payments', 'PaymentOrder')
        o = PaymentOrder.objects.get(order_no='HC_TEST_PENDING')
        assert o.status == 'cancelled'

        # Negative case: paid orders must not be affected by the migration
        paid = PaymentOrder.objects.get(order_no='HC_TEST_PAID')
        assert paid.status == 'paid'
