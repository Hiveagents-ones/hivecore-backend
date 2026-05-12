"""ProjectExecuteView 4050002 params should carry real tier/current/max.

Validates that when a tenant fails the concurrent-task gate inside
``ProjectExecuteView.post``, the raised ``BusinessError`` exposes
``tier`` (resolved from ``tenant.effective_tier``), ``current``
(real count of in-flight rounds), and ``max`` (from the effective
``TierLimits.max_concurrent_tasks``) instead of the legacy hard-coded
``"N/A"`` placeholders.
"""
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIRequestFactory

from api.models import Project
from core._exceptions import BusinessError
from execution.models import ExecutionRound
from execution.views import ProjectExecuteView
from tenants.models import Tenant


@pytest.fixture
def maxed_concurrent_user(db):
    User = get_user_model()
    u = User.objects.create(username="u-conc", password="x")
    t = Tenant.objects.create(
        name="t-conc",
        slug="t-conc",
        credits_balance=100,
        wallet_balance=Decimal("10"),
        overdraft_limit=Decimal("0"),
    )
    p = Project.objects.create(tenant=t, name="p-saturate", status="draft")
    ExecutionRound.objects.create(
        tenant=t,
        project=p,
        round_number=1,
        requirement_text="x",
        status="running",
    )
    return u, t, p


def test_4050002_params_carry_real_tier_and_counts(maxed_concurrent_user):
    u, t, _p_existing = maxed_concurrent_user
    p2 = Project.objects.create(tenant=t, name="p-new", status="draft")

    factory = APIRequestFactory()
    request = factory.post(
        f"/api/v1/projects/{p2.id}/execute/",
        {"requirement": "test", "max_rounds": 1},
        format="json",
    )
    request.user = u
    request.tenant = t

    view = ProjectExecuteView()
    with pytest.raises(BusinessError) as exc_info:
        view.post(request, project_id=p2.id)

    err = exc_info.value
    assert err.code == 4050002
    # Real tenant tier (defaults to 'free' when no pro/max expires set)
    assert err.params.get("tier") == "free"
    # Real running-round count (1 from fixture; the new round hasn't been created)
    assert err.params.get("current") == "1"
    # Real free-tier cap from TierLimits.max_concurrent_tasks
    assert err.params.get("max") == "1"
