"""ProjectViewSet.confirm_team should reject insufficient-balance tenants.

Mirrors the execute-endpoint behavior in
tests/business_error_balance_test.py: when ``check_credits_balance``
returns False at the confirm-team entry point, the view raises
``BusinessError(4050003)`` with ``params['balance']`` set to the
tenant's real ``credits_balance`` — preventing the team from being
confirmed and the project from advancing to phase=working when the
tenant cannot afford execution.
"""
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIRequestFactory

from api.models import Project
from api.views import ProjectViewSet
from core._exceptions import BusinessError
from tenants.models import Tenant


@pytest.fixture
def insufficient_tenant(db):
    User = get_user_model()
    u = User.objects.create(username="u-confirm-insuf", password="x")
    t = Tenant.objects.create(
        name="t-confirm-insuf",
        slug="t-confirm-insuf",
        credits_balance=-74,
        wallet_balance=Decimal("-2.19"),
        overdraft_limit=Decimal("0"),
    )
    return u, t


@pytest.fixture
def funded_tenant(db):
    User = get_user_model()
    u = User.objects.create(username="u-confirm-ok", password="x")
    t = Tenant.objects.create(
        name="t-confirm-ok",
        slug="t-confirm-ok",
        credits_balance=100,
        wallet_balance=Decimal("10.00"),
        overdraft_limit=Decimal("0"),
    )
    return u, t


def _make_request(user, tenant, project_id, selections):
    from rest_framework.parsers import JSONParser
    from rest_framework.request import Request

    factory = APIRequestFactory()
    raw = factory.post(
        f"/api/v1/projects/{project_id}/confirm-team/",
        {"selections": selections},
        format="json",
    )
    raw.user = user
    raw.tenant = tenant
    # Wrap in DRF Request with JSON parser so request.data works inside the viewset action.
    request = Request(raw, parsers=[JSONParser()])
    request.tenant = tenant
    return request


def test_confirm_team_rejects_insufficient_balance(insufficient_tenant):
    """透支租户调 confirm-team 应抛 4050003,params 含真实 credits_balance."""
    u, t = insufficient_tenant
    p = Project.objects.create(tenant=t, name="proj-test", status="draft")
    request = _make_request(
        u, t, p.id,
        selections=[{"selected_type": "metaso", "metaso_agent": {"name": "x"}}],
    )

    viewset = ProjectViewSet()
    viewset.kwargs = {"pk": p.id}
    viewset.request = request
    viewset.format_kwarg = None

    with patch.object(viewset, "get_object", return_value=p):
        with pytest.raises(BusinessError) as exc_info:
            viewset.confirm_team(request, pk=p.id)

    err = exc_info.value
    assert err.code == 4050003
    assert err.params == {"balance": "-74"}
    assert err.params["balance"] == str(t.credits_balance)


def test_confirm_team_passes_balance_gate_for_funded_tenant(funded_tenant):
    """富余租户调 confirm-team 不应抛 4050003 (可能因其它原因失败但与 balance 无关)."""
    u, t = funded_tenant
    p = Project.objects.create(tenant=t, name="proj-test-ok", status="draft")
    # selections empty → 抛 4990003 (不是 4050003),证明 balance gate 已放行
    request = _make_request(u, t, p.id, selections=[])

    viewset = ProjectViewSet()
    viewset.kwargs = {"pk": p.id}
    viewset.request = request
    viewset.format_kwarg = None

    with patch.object(viewset, "get_object", return_value=p):
        with pytest.raises(BusinessError) as exc_info:
            viewset.confirm_team(request, pk=p.id)

    # selections empty 抛 4990003,证明走过了 balance gate
    # (如果 gate 在 selections check 之前误拦,这里会拿到 4050003)
    assert exc_info.value.code == 4990003
