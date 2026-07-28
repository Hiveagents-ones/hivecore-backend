"""Regression tests for exact-once execution-round refunds."""

from decimal import Decimal

import pytest
from django.test import override_settings

from api.models import Project
from execution.models import ExecutionRound
from tenants.models import Tenant, WalletTransaction
from tenants.wallet import add_balance


@pytest.mark.django_db(transaction=True)
@override_settings(
    WALLET_TIER_CONFIG={
        "free": {
            "initial_balance": Decimal("0"),
            "overdraft_limit": Decimal("0"),
        },
    },
)
def test_round_refund_is_credited_exactly_once_for_source_and_type():
    """Retrying the same round refund must return the original transaction."""
    tenant = Tenant.objects.create(
        name="Refund Tenant",
        slug="refund-idempotency",
        wallet_balance=Decimal("100.0000000000"),
        credits_balance=1000,
    )
    project = Project.objects.create(name="Refund Project", tenant=tenant)
    execution_round = ExecutionRound.objects.create(
        tenant=tenant,
        project=project,
        status="cancelled",
    )
    kwargs = {
        "tenant": tenant,
        "amount": Decimal("10.7847357000"),
        "credits_amount": 117,
        "source": "incident_reversal",
        "transaction_type": WalletTransaction.TransactionType.REFUND,
        "execution_round": execution_round,
        "description": "Round 17 duplicate usage reversal",
    }

    first = add_balance(**kwargs)
    second = add_balance(**kwargs)

    tenant.refresh_from_db()
    assert second.pk == first.pk
    assert tenant.wallet_balance == Decimal("110.7847357000")
    assert tenant.credits_balance == 1117
    assert WalletTransaction.objects.filter(
        execution_round=execution_round,
        source="incident_reversal",
        transaction_type=WalletTransaction.TransactionType.REFUND,
    ).count() == 1
    assert first.idempotency_key == (
        f"execution-round:{execution_round.pk}:refund:incident_reversal"
    )
