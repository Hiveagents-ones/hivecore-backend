"""Wallet service module for HiveCore.

Provides wallet operations: deduction, deposit, balance check, initialization.
All functions dual-write both credits_balance (primary) and wallet_balance (CNY audit).
"""

import logging
from decimal import Decimal
from typing import TYPE_CHECKING

from django.conf import settings
from django.db import IntegrityError, transaction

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

    Dual-writes credits_balance and wallet_balance atomically.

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
    from .credits import cny_to_credits
    from .models import Tenant, WalletTransaction

    if amount <= 0:
        return None

    credits = cny_to_credits(amount)

    with transaction.atomic():
        # Lock tenant row to prevent concurrent deductions
        tenant = Tenant.objects.select_for_update().get(pk=tenant.pk)

        tenant.credits_balance -= credits
        tenant.wallet_balance -= amount
        tenant.save(update_fields=["credits_balance", "wallet_balance", "updated_at"])

        txn = WalletTransaction.objects.create(
            tenant=tenant,
            transaction_type=WalletTransaction.TransactionType.DEDUCTION,
            amount=-amount,
            balance_after=tenant.wallet_balance,
            credits_amount=-credits,
            credits_balance_after=tenant.credits_balance,
            usage_record=usage_record,
            execution_round=execution_round,
            description=description or f"Toolkit usage: ¥{amount:.6f}",
            source="toolkit",
        )

        logger.info(
            f"[Wallet] Deducted {credits} credits (¥{amount:.6f}) from tenant {tenant.id}, "
            f"credits: {tenant.credits_balance}, balance: ¥{tenant.wallet_balance:.6f}"
        )

        return txn


def add_balance(
    tenant: "Tenant",
    amount: Decimal,
    credits_amount: int = 0,
    description: str = "",
    source: str = "manual",
    transaction_type: str = "deposit",
    usage_record=None,
    execution_round=None,
) -> "WalletTransaction":
    """Add balance to tenant wallet.

    Dual-writes credits_balance and wallet_balance atomically.

    Args:
        tenant: Tenant instance.
        amount: Amount to add in CNY (must be positive).
        credits_amount: Credits to add. If 0, calculated as int(amount * 10).
        description: Transaction description.
        source: Transaction source (manual, payment, refund, etc.).
        transaction_type: Type of transaction (deposit, refund, adjustment).
        usage_record: Related UsageRecord for an audited reversal (optional).
        execution_round: Related ExecutionRound for audit linkage (optional).

    Returns:
        WalletTransaction record.

    Raises:
        ValueError: If amount <= 0.
    """
    from .models import Tenant, WalletTransaction

    if amount <= 0:
        raise ValueError("Amount must be positive")

    if credits_amount <= 0:
        credits_amount = int(amount * 10)

    idempotency_key = None
    if (
        execution_round is not None
        and transaction_type == WalletTransaction.TransactionType.REFUND
    ):
        idempotency_key = (
            f"execution-round:{execution_round.pk}:"
            f"{transaction_type}:{source}"
        )

    try:
        with transaction.atomic():
            tenant = Tenant.objects.select_for_update().get(pk=tenant.pk)

            if idempotency_key:
                existing = WalletTransaction.objects.filter(
                    idempotency_key=idempotency_key,
                ).first()
                if existing is not None:
                    return existing

            tenant.credits_balance += credits_amount
            tenant.wallet_balance += amount
            tenant.save(update_fields=[
                "credits_balance",
                "wallet_balance",
                "updated_at",
            ])

            txn = WalletTransaction.objects.create(
                tenant=tenant,
                transaction_type=transaction_type,
                amount=amount,
                balance_after=tenant.wallet_balance,
                credits_amount=credits_amount,
                credits_balance_after=tenant.credits_balance,
                usage_record=usage_record,
                execution_round=execution_round,
                description=(
                    description
                    or f"Deposit: +{credits_amount} credits (¥{amount:.2f})"
                ),
                source=source,
                idempotency_key=idempotency_key,
            )

            logger.info(
                f"[Wallet] Added {credits_amount} credits "
                f"(¥{amount:.2f}) to tenant {tenant.id}, "
                f"credits: {tenant.credits_balance}"
            )

            # Pull overdraft up to tier default if it has drifted (idempotent)
            reconcile_overdraft(tenant)

            return txn
    except IntegrityError:
        if not idempotency_key:
            raise
        return WalletTransaction.objects.get(
            idempotency_key=idempotency_key,
        )


def check_balance_for_new_task(tenant: "Tenant") -> tuple[bool, str]:
    """Check if tenant can start a new task based on credits balance.

    Args:
        tenant: Tenant instance.

    Returns:
        (can_start, message): Whether can start and reason message.
    """
    if tenant.credits_balance > 0:
        return True, f"Credits: {tenant.credits_balance}"
    return False, (
        "Insufficient credits to start a new task. "
        "Please recharge your account."
    )


def initialize_wallet_for_tenant(
    tenant: "Tenant",
    tier: str | None = None,
) -> "WalletTransaction":
    """Initialize wallet for a new tenant.

    Grants registration credits and sets initial CNY balance based on tier.

    Args:
        tenant: Tenant instance.
        tier: Subscription tier (if None, uses tenant.effective_tier).

    Returns:
        WalletTransaction record for initial grant.
    """
    from .models import Tenant, WalletTransaction
    from .tier_config import get_tier_limits

    tier = tier or tenant.effective_tier

    # Get tier configuration
    tier_config = getattr(settings, "WALLET_TIER_CONFIG", {}).get(tier, {})
    limits = get_tier_limits(tier)

    initial_balance = tier_config.get(
        "initial_balance",
        getattr(settings, "WALLET_INITIAL_BALANCE", Decimal("10.00")),
    )
    overdraft_limit = tier_config.get(
        "overdraft_limit",
        getattr(settings, "WALLET_DEFAULT_OVERDRAFT", Decimal("0")),
    )
    registration_credits = limits.registration_credits

    with transaction.atomic():
        tenant = Tenant.objects.select_for_update().get(pk=tenant.pk)

        tenant.wallet_balance = initial_balance
        tenant.overdraft_limit = overdraft_limit
        tenant.credits_balance = registration_credits
        tenant.save(update_fields=[
            "wallet_balance", "overdraft_limit", "credits_balance", "updated_at",
        ])

        txn = WalletTransaction.objects.create(
            tenant=tenant,
            transaction_type=WalletTransaction.TransactionType.INITIAL,
            amount=initial_balance,
            balance_after=initial_balance,
            credits_amount=registration_credits,
            credits_balance_after=registration_credits,
            description=f"Initial grant (Tier: {tier}): {registration_credits} credits",
            source="system",
        )

        logger.info(
            f"[Wallet] Initialized wallet for tenant {tenant.id}: "
            f"credits={registration_credits}, balance=¥{initial_balance}, "
            f"overdraft=¥{overdraft_limit}"
        )

        return txn


def grant_subscription_credits(
    tenant: "Tenant", tier: str, months: int,
) -> "WalletTransaction | None":
    """One-time grant on subscription purchase.

    Issues N × tier.credits_per_month credits at once. Credits never expire.

    Args:
        tenant (`Tenant`):
            Tenant instance.
        tier (`str`):
            Subscription tier ('pro' or 'max').
        months (`int`):
            Number of months purchased.

    Returns:
        `WalletTransaction | None`:
            The deposit transaction, or None if the tier grants 0 credits.

    Raises:
        ValueError: If tier is unknown.
    """
    from .models import Tenant, WalletTransaction
    from .tier_config import get_tier_limits

    limits = get_tier_limits(tier)  # raises ValueError for unknown tier
    credits = limits.credits_per_month * months
    if credits <= 0:
        return None
    cny_equivalent = Decimal(str(credits)) / 10

    with transaction.atomic():
        tenant = Tenant.objects.select_for_update().get(pk=tenant.pk)
        tenant.credits_balance += credits
        tenant.wallet_balance += cny_equivalent
        tenant.save(update_fields=["credits_balance", "wallet_balance", "updated_at"])

        txn = WalletTransaction.objects.create(
            tenant=tenant,
            transaction_type=WalletTransaction.TransactionType.DEPOSIT,
            amount=cny_equivalent,
            balance_after=tenant.wallet_balance,
            credits_amount=credits,
            credits_balance_after=tenant.credits_balance,
            description=f"Subscription credits ({tier} × {months}mo): +{credits}",
            source="subscription",
        )
        logger.info(
            f"[Wallet] Subscription grant: +{credits} credits to "
            f"tenant {tenant.id} (tier={tier}, months={months})"
        )

        # Pull overdraft up to tier default if it has drifted (idempotent)
        reconcile_overdraft(tenant)

        return txn


def grant_supporter_credits(tenant: "Tenant") -> "WalletTransaction":
    """One-time supporter purchase grant: +1680 credits.

    Args:
        tenant (`Tenant`):
            Tenant instance.

    Returns:
        `WalletTransaction`:
            The deposit transaction.
    """
    from .models import Tenant, WalletTransaction

    credits = 1680
    cny_equivalent = Decimal('168')

    with transaction.atomic():
        tenant = Tenant.objects.select_for_update().get(pk=tenant.pk)
        tenant.credits_balance += credits
        tenant.wallet_balance += cny_equivalent
        tenant.save(update_fields=["credits_balance", "wallet_balance", "updated_at"])

        txn = WalletTransaction.objects.create(
            tenant=tenant,
            transaction_type=WalletTransaction.TransactionType.DEPOSIT,
            amount=cny_equivalent,
            balance_after=tenant.wallet_balance,
            credits_amount=credits,
            credits_balance_after=tenant.credits_balance,
            description=f"Supporter one-time credits: +{credits}",
            source="supporter",
        )
        logger.info(
            f"[Wallet] Supporter grant: +{credits} credits to tenant {tenant.id}"
        )

        # Pull overdraft up to tier default if it has drifted (idempotent)
        reconcile_overdraft(tenant)

        return txn


def reconcile_overdraft(tenant: "Tenant") -> bool:
    """Pull overdraft_limit up to tier default if it is currently lower.

    Idempotent: only raises, never lowers. Preserves manually-set high values
    such as the 99999 admin override.

    Args:
        tenant (`Tenant`):
            Tenant instance.

    Returns:
        `bool`:
            True if overdraft_limit was changed, False otherwise.
    """
    from .models import Tenant

    target = settings.WALLET_TIER_CONFIG.get(
        tenant.effective_tier, {}
    ).get("overdraft_limit", Decimal("0"))

    if tenant.overdraft_limit >= target:
        return False

    with transaction.atomic():
        locked = Tenant.objects.select_for_update().get(pk=tenant.pk)
        if locked.overdraft_limit >= target:
            return False
        locked.overdraft_limit = target
        locked.save(update_fields=["overdraft_limit", "updated_at"])
        tenant.overdraft_limit = locked.overdraft_limit
        logger.info(
            f"[Wallet] reconcile_overdraft tenant {tenant.id} "
            f"({tenant.effective_tier}): -> ¥{target}"
        )
        return True
