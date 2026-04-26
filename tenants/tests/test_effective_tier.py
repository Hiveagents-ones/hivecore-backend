"""Tests for Tenant @property effective_tier / is_supporter / subscription_expires_at."""
from datetime import timedelta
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


@pytest.mark.skip(reason="property added in Task 10 after field is dropped")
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
