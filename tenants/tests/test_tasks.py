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
