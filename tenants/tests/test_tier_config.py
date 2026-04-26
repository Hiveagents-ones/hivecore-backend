"""Tests for SUPPORTER_OVERLAY + get_effective_limits."""
from datetime import timedelta
import pytest
from django.utils import timezone

from tenants.models import Tenant
from tenants.tier_config import (
    get_effective_limits, get_tier_limits, SUPPORTER_OVERLAY,
)


@pytest.mark.django_db
class TestGetEffectiveLimits:
    def test_free_tenant_returns_free_limits(self):
        t = Tenant.objects.create(name='f', slug='f', api_key='kf')
        limits = get_effective_limits(t)
        assert limits.max_projects == 3
        assert limits.has_supporter_badge is False

    def test_pro_tenant_returns_pro_limits(self):
        future = timezone.now() + timedelta(days=10)
        t = Tenant.objects.create(name='p', slug='p', api_key='kp',
                                  pro_expires_at=future)
        limits = get_effective_limits(t)
        assert limits.max_projects == 20
        assert limits.has_supporter_badge is False

    def test_max_tenant_returns_max_limits(self):
        future = timezone.now() + timedelta(days=10)
        t = Tenant.objects.create(name='m', slug='m', api_key='km',
                                  max_expires_at=future)
        limits = get_effective_limits(t)
        assert limits.max_projects == 0  # unlimited
        assert limits.has_priority_queue is True

    def test_free_supporter_overlay_applied(self):
        t = Tenant.objects.create(name='fs', slug='fs', api_key='kfs',
                                  supporter_number='042')
        limits = get_effective_limits(t)
        assert limits.has_supporter_badge is True
        assert limits.has_early_access is True
        assert limits.has_direct_feedback is True
        assert limits.has_supporter_wall is True
        # base free limits preserved
        assert limits.max_projects == 3

    def test_max_supporter_overlay_applied(self):
        future = timezone.now() + timedelta(days=10)
        t = Tenant.objects.create(name='ms', slug='ms', api_key='kms',
                                  max_expires_at=future, supporter_number='001')
        limits = get_effective_limits(t)
        assert limits.has_supporter_badge is True
        assert limits.has_priority_queue is True  # from max base
        assert limits.max_projects == 0

    def test_supporter_tier_no_longer_in_map(self):
        with pytest.raises(ValueError):
            get_tier_limits('supporter')


def test_supporter_overlay_keys():
    """SUPPORTER_OVERLAY only sets the 4 supporter-specific flags, no others."""
    assert set(SUPPORTER_OVERLAY.keys()) == {
        'has_supporter_badge', 'has_early_access',
        'has_direct_feedback', 'has_supporter_wall',
    }
    assert all(v is True for v in SUPPORTER_OVERLAY.values())
