"""ProjectExecuteView 4050003 params should carry the real credits_balance.

Validates that when a tenant fails the credit-balance gate inside
``ProjectExecuteView.post``, the raised ``BusinessError`` exposes the
tenant's real ``credits_balance`` in ``params['balance']`` rather than
the legacy hard-coded ``"0"`` placeholder.
"""
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIRequestFactory

from api.models import Project
from core._exceptions import BusinessError
from execution.views import ProjectExecuteView
from tenants.models import Tenant


@pytest.fixture
def insufficient_user(db):
    User = get_user_model()
    u = User.objects.create(username="u-insuf", password="x")
    t = Tenant.objects.create(
        name="t-insuf",
        slug="t-insuf",
        credits_balance=-21,
        wallet_balance=Decimal("-0.38"),
        overdraft_limit=Decimal("0"),
    )
    return u, t


def test_4050003_params_balance_is_real(insufficient_user):
    u, t = insufficient_user
    p = Project.objects.create(tenant=t, name="proj-test", status="draft")

    factory = APIRequestFactory()
    request = factory.post(
        f"/api/v1/projects/{p.id}/execute/",
        {"requirement": "test", "max_rounds": 1},
        format="json",
    )
    request.user = u
    request.tenant = t

    view = ProjectExecuteView()
    with pytest.raises(BusinessError) as exc_info:
        view.post(request, project_id=p.id)

    err = exc_info.value
    assert err.code == 4050003
    assert err.params == {"balance": "-21"}
    # Sanity-check it's truly the tenant's real balance and not a static value.
    assert err.params["balance"] == str(t.credits_balance)
