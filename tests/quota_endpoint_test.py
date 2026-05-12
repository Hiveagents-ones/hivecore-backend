"""Tests for /api/v1/tenant/quota/ extended balance fields.

Validates that ``QuotaView`` exposes the new overdraft-aware fields:
- ``has_balance``: canonical balance gate (wallet + overdraft > 0)
- ``overdraft_limit``: tenant's overdraft allowance as decimal string
- ``available_balance_cny``: ``wallet_balance + overdraft_limit`` as 2dp string

These fields let the frontend show a unified "can start task?" signal
that matches the backend's :pyattr:`Tenant.has_balance` source of truth.

Uses ``APIRequestFactory`` (not ``APIClient``) because the QuotaView
relies on ``request.tenant`` being injected by ``TenantMiddleware`` in
the real HTTP flow; in tests we set it manually, mirroring the
P1-T4 ``business_error_balance_test`` pattern.
"""
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIRequestFactory

from tenants.models import Tenant, TenantUser
from tenants.views import QuotaView


@pytest.fixture
def user_with_overdraft(db):
    User = get_user_model()
    u = User.objects.create(username="qu", password="x")
    t = Tenant.objects.create(
        name="qt",
        slug="qt",
        credits_balance=-21,
        wallet_balance=Decimal("-0.38"),
        overdraft_limit=Decimal("5.00"),
    )
    TenantUser.objects.create(tenant=t, user=u, role="owner")
    return u, t


def _quota_response(user, tenant):
    """Helper: invoke QuotaView with tenant injected, like middleware would."""
    rf = APIRequestFactory()
    request = rf.get("/api/v1/tenant/quota/")
    request.user = user
    request.tenant = tenant
    return QuotaView.as_view()(request)


def test_quota_returns_has_balance_field(user_with_overdraft):
    u, t = user_with_overdraft
    resp = _quota_response(u, t)
    assert resp.status_code == 200
    body = resp.data
    assert "has_balance" in body
    # available = -0.38 + 5.00 = 4.62 > 0 → can start task
    assert body["has_balance"] is True


def test_quota_returns_overdraft_and_available(user_with_overdraft):
    u, t = user_with_overdraft
    resp = _quota_response(u, t)
    body = resp.data
    assert body["overdraft_limit"] == "5.00"
    assert body["available_balance_cny"] == "4.62"


def test_quota_has_balance_false_when_exhausted(db):
    User = get_user_model()
    u = User.objects.create(username="qe", password="x")
    t = Tenant.objects.create(
        name="qet",
        slug="qet",
        credits_balance=-21,
        wallet_balance=Decimal("-0.38"),
        overdraft_limit=Decimal("0"),
    )
    TenantUser.objects.create(tenant=t, user=u, role="owner")

    resp = _quota_response(u, t)
    body = resp.data
    # available = -0.38 + 0 = -0.38 ≤ 0 → blocked
    assert body["has_balance"] is False
    assert body["overdraft_limit"] == "0.00"
    assert body["available_balance_cny"] == "-0.38"
