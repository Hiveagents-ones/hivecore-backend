"""Tests for the quota API endpoint exposing dual-bucket fields."""
from datetime import timedelta
import pytest
from django.contrib.auth.models import User
from django.utils import timezone
from rest_framework.test import APIRequestFactory

from tenants.models import Tenant, TenantUser
from tenants.views import QuotaView


@pytest.mark.django_db
def test_quota_returns_new_fields_for_max_supporter(db):
    u = User.objects.create_user(username='phone_q', password='x')
    t = Tenant.objects.create(name='q', slug='q', api_key='kq')
    TenantUser.objects.create(tenant=t, user=u, role='owner')
    future = timezone.now() + timedelta(days=10)
    t.max_expires_at = future
    t.supporter_number = '042'
    t.save()

    rf = APIRequestFactory()
    request = rf.get('/x')
    request.user = u
    request.tenant = t
    resp = QuotaView.as_view()(request)
    assert resp.status_code == 200
    data = resp.data
    assert data['tier'] == 'max'
    assert data['supporter_number'] == '042'
    assert data['is_supporter'] is True
    assert data['max_expires_at'] is not None
    assert data['pro_expires_at'] is None
    # subscription_expires_at = max(pro, max) = max_expires_at only
    assert data['subscription_expires_at'] == data['max_expires_at']


@pytest.mark.django_db
def test_quota_returns_free_for_no_buckets(db):
    u = User.objects.create_user(username='phone_q2', password='x')
    t = Tenant.objects.create(name='q2', slug='q2', api_key='kq2')
    TenantUser.objects.create(tenant=t, user=u, role='owner')

    rf = APIRequestFactory()
    request = rf.get('/x')
    request.user = u
    request.tenant = t
    resp = QuotaView.as_view()(request)
    assert resp.status_code == 200
    data = resp.data
    assert data['tier'] == 'free'
    assert data['supporter_number'] is None
    assert data['is_supporter'] is False
    assert data['pro_expires_at'] is None
    assert data['max_expires_at'] is None
