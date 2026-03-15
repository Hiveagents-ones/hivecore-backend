"""
Wallet service module for HiveCore.

Provides wallet operations: deduction, deposit, balance check, initialization.
All amounts are in CNY.
"""

import logging
from decimal import Decimal
from typing import TYPE_CHECKING

from django.conf import settings
from django.db import transaction

if TYPE_CHECKING:
    from .models import Tenant, WalletTransaction

logger = logging.getLogger(__name__)


class InsufficientBalanceError(Exception):
    """Raised when wallet balance is insufficient for a new task."""

    pass


def deduct_for_usage(
    tenant: "Tenant",
    amount: Decimal,
    usage_record=None,
    execution_round=None,
    description: str = "",
) -> "WalletTransaction | None":
    """Deduct balance for toolkit usage.

    Uses select_for_update to prevent concurrent deduction issues.

    Args:
        tenant: Tenant instance.
        amount: Amount to deduct (CNY).
        usage_record: Related UsageRecord (optional).
        execution_round: Related ExecutionRound (optional).
        description: Transaction description.

    Returns:
        WalletTransaction record, or None if amount <= 0.

    Note:
        This function does NOT reject deduction due to insufficient balance.
        Balance check should be done before starting a new task.
    """
    from .models import Tenant, WalletTransaction

    if amount <= 0:
        return None

    with transaction.atomic():
        # Lock tenant row to prevent concurrent deductions
        tenant = Tenant.objects.select_for_update().get(pk=tenant.pk)

        tenant.wallet_balance -= amount
        tenant.save(update_fields=["wallet_balance", "updated_at"])

        txn = WalletTransaction.objects.create(
            tenant=tenant,
            transaction_type=WalletTransaction.TransactionType.DEDUCTION,
            amount=-amount,
            balance_after=tenant.wallet_balance,
            usage_record=usage_record,
            execution_round=execution_round,
            description=description or f"Toolkit usage: ¥{amount:.6f}",
            source="toolkit",
        )

        logger.info(
            f"[Wallet] Deducted ¥{amount:.6f} from tenant {tenant.id}, "
            f"balance: ¥{tenant.wallet_balance:.6f}"
        )

        return txn


def add_balance(
    tenant: "Tenant",
    amount: Decimal,
    description: str = "",
    source: str = "manual",
    transaction_type: str = "deposit",
) -> "WalletTransaction":
    """Add balance to tenant wallet.

    Args:
        tenant: Tenant instance.
        amount: Amount to add in CNY (must be positive).
        description: Transaction description.
        source: Transaction source (manual, payment, refund, etc.).
        transaction_type: Type of transaction (deposit, refund, adjustment).

    Returns:
        WalletTransaction record.

    Raises:
        ValueError: If amount <= 0.
    """
    from .models import Tenant, WalletTransaction

    if amount <= 0:
        raise ValueError("Amount must be positive")

    with transaction.atomic():
        tenant = Tenant.objects.select_for_update().get(pk=tenant.pk)

        tenant.wallet_balance += amount
        tenant.save(update_fields=["wallet_balance", "updated_at"])

        txn = WalletTransaction.objects.create(
            tenant=tenant,
            transaction_type=transaction_type,
            amount=amount,
            balance_after=tenant.wallet_balance,
            description=description or f"Deposit: ¥{amount:.2f}",
            source=source,
        )

        logger.info(
            f"[Wallet] Added ¥{amount:.2f} to tenant {tenant.id}, "
            f"balance: ¥{tenant.wallet_balance:.2f}"
        )

        return txn


def check_balance_for_new_task(tenant: "Tenant") -> tuple[bool, str]:
    """Check if tenant can start a new task based on available balance.

    Args:
        tenant: Tenant instance.

    Returns:
        (can_start, message): Whether can start and reason message.
    """
    available = tenant.get_available_balance()

    if available > 0:
        return True, f"Available balance: ¥{available:.2f}"
    else:
        return False, (
            f"Insufficient balance to start new task. "
            f"Current balance: ¥{tenant.wallet_balance:.2f}, "
            f"Overdraft limit: ¥{tenant.overdraft_limit:.2f}"
        )


def initialize_wallet_for_tenant(
    tenant: "Tenant",
    tier: str | None = None,
) -> "WalletTransaction":
    """Initialize wallet for a new tenant.

    Sets initial balance and overdraft limit based on tier configuration.
    All amounts are in CNY.

    Args:
        tenant: Tenant instance.
        tier: Subscription tier (if None, uses tenant.tier).

    Returns:
        WalletTransaction record for initial grant.
    """
    from .models import Tenant, WalletTransaction

    tier = tier or tenant.tier

    # Get tier configuration
    tier_config = getattr(settings, "WALLET_TIER_CONFIG", {}).get(tier, {})

    initial_balance = tier_config.get(
        "initial_balance",
        getattr(settings, "WALLET_INITIAL_BALANCE", Decimal("7.00")),
    )
    overdraft_limit = tier_config.get(
        "overdraft_limit",
        getattr(settings, "WALLET_DEFAULT_OVERDRAFT", Decimal("3.50")),
    )

    with transaction.atomic():
        tenant = Tenant.objects.select_for_update().get(pk=tenant.pk)

        tenant.wallet_balance = initial_balance
        tenant.overdraft_limit = overdraft_limit
        tenant.save(update_fields=["wallet_balance", "overdraft_limit", "updated_at"])

        txn = WalletTransaction.objects.create(
            tenant=tenant,
            transaction_type=WalletTransaction.TransactionType.INITIAL,
            amount=initial_balance,
            balance_after=initial_balance,
            description=f"Initial grant (Tier: {tier})",
            source="system",
        )

        logger.info(
            f"[Wallet] Initialized wallet for tenant {tenant.id}: "
            f"balance=¥{initial_balance}, overdraft=¥{overdraft_limit}"
        )

        return txn
