"""
Multi-tenancy models for HiveCore.

Provides tenant isolation at the row level using tenant_id field.
"""

import uuid
import secrets
from decimal import Decimal
from django.db import models
from django.contrib.auth.models import User


class Tenant(models.Model):
    """Tenant model for multi-tenancy support.

    Each tenant represents an organization or user group with isolated data.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=200, verbose_name='Tenant name')
    slug = models.SlugField(unique=True, verbose_name='Unique slug')

    # API Key for agentscope integration
    api_key = models.CharField(
        max_length=64,
        unique=True,
        db_index=True,
        verbose_name='API Key'
    )

    # Quotas
    max_tokens_per_month = models.BigIntegerField(
        default=500000,
        verbose_name='Max tokens per month'
    )
    max_projects = models.IntegerField(
        default=10,
        verbose_name='Max projects'
    )
    max_agents_per_project = models.IntegerField(
        default=10,
        verbose_name='Max agents per project'
    )

    # Credits (primary consumption unit, integer)
    credits_balance = models.BigIntegerField(
        default=0,
        verbose_name='Credits balance',
        help_text='Primary consumption unit. 1 credit = 0.10 CNY.',
    )

    # Wallet (CNY) — retained for financial audit, updated in sync
    wallet_balance = models.DecimalField(
        max_digits=20,
        decimal_places=10,
        default=Decimal('0'),
        verbose_name='Wallet balance (CNY)'
    )
    overdraft_limit = models.DecimalField(
        max_digits=20,
        decimal_places=10,
        default=Decimal('0'),
        verbose_name='Overdraft limit (CNY)'
    )

    # Supporter member number (3-digit, e.g. "001")
    supporter_number = models.CharField(
        max_length=3,
        unique=True,
        null=True,
        blank=True,
        verbose_name='Supporter number',
        help_text='Auto-assigned 3-digit number when supporter tier is activated.',
    )

    # Subscription duration buckets (replaces single subscription_expires_at)
    pro_expires_at = models.DateTimeField(
        null=True, blank=True,
        verbose_name='Pro 时长到期',
        help_text='Pro tier benefit expires at this timestamp. Includes Max-shift extension.',
    )
    max_expires_at = models.DateTimeField(
        null=True, blank=True,
        verbose_name='Max 时长到期',
        help_text='Max tier benefit expires at this timestamp. Consumed before Pro.',
    )

    # Status
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Tenant'
        verbose_name_plural = 'Tenants'
        ordering = ['-created_at']

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.api_key:
            self.api_key = self._generate_api_key()
        super().save(*args, **kwargs)

    @staticmethod
    def _generate_api_key():
        """Generate a secure API key."""
        return f"hc_{secrets.token_urlsafe(32)}"

    def regenerate_api_key(self):
        """Regenerate the API key."""
        self.api_key = self._generate_api_key()
        self.save(update_fields=['api_key', 'updated_at'])
        return self.api_key

    def get_available_balance(self) -> Decimal:
        """Get available balance (balance + overdraft limit)."""
        return self.wallet_balance + self.overdraft_limit

    @property
    def has_balance(self) -> bool:
        """Whether tenant has positive available balance (wallet + overdraft).

        Returns:
            `bool`:
                True if `wallet_balance + overdraft_limit > 0`, else False.
                This is the canonical balance gate used by guards and
                quota APIs so they share one source of truth.
        """
        return self.get_available_balance() > Decimal('0')

    def can_start_new_task(self) -> bool:
        """Check if tenant can start a new task based on available balance.

        Backward-compatible alias for :pyattr:`has_balance`.
        """
        return self.has_balance

    @property
    def effective_tier(self) -> str:
        """Derived current tier based on duration buckets.

        Returns:
            `str`:
                'max' if max_expires_at is in the future,
                'pro' if pro_expires_at is in the future,
                'free' otherwise.
        """
        from django.utils import timezone
        now = timezone.now()
        if self.max_expires_at and self.max_expires_at > now:
            return 'max'
        if self.pro_expires_at and self.pro_expires_at > now:
            return 'pro'
        return 'free'

    @property
    def is_supporter(self) -> bool:
        """Whether this tenant has acquired permanent supporter status.

        Returns:
            `bool`:
                True if supporter_number has been assigned, False otherwise.
        """
        return self.supporter_number is not None

    @property
    def subscription_expires_at(self) -> "datetime | None":
        """Latest expiry timestamp across both buckets.

        Returns:
            `datetime | None`:
                max(pro_expires_at, max_expires_at), or None if both null.
                Used for backward-compat with frontend "有效时间" display.
        """
        candidates = [t for t in (self.pro_expires_at, self.max_expires_at) if t]
        return max(candidates) if candidates else None


class TenantUser(models.Model):
    """Association between User and Tenant.

    A user belongs to one tenant (for MVP simplicity).
    """

    class Role(models.TextChoices):
        OWNER = 'owner', 'Owner'
        ADMIN = 'admin', 'Admin'
        MEMBER = 'member', 'Member'

    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name='members'
    )
    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name='tenant_profile'
    )
    role = models.CharField(
        max_length=20,
        choices=Role.choices,
        default=Role.MEMBER
    )
    joined_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Tenant User'
        verbose_name_plural = 'Tenant Users'

    def __str__(self):
        return f"{self.user.username} @ {self.tenant.name}"

    @property
    def is_admin(self):
        return self.role in (self.Role.OWNER, self.Role.ADMIN)


class WalletTransaction(models.Model):
    """Wallet transaction record for audit and tracking.

    Records all deposits, deductions, refunds, and adjustments.
    """

    class TransactionType(models.TextChoices):
        DEPOSIT = 'deposit', 'Deposit'
        DEDUCTION = 'deduction', 'Deduction'
        REFUND = 'refund', 'Refund'
        ADJUSTMENT = 'adjustment', 'Adjustment'
        INITIAL = 'initial', 'Initial Grant'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name='wallet_transactions'
    )

    # Transaction details
    transaction_type = models.CharField(
        max_length=20,
        choices=TransactionType.choices,
        verbose_name='Transaction type'
    )
    amount = models.DecimalField(
        max_digits=20,
        decimal_places=10,
        verbose_name='Amount CNY (positive=credit, negative=debit)'
    )
    balance_after = models.DecimalField(
        max_digits=20,
        decimal_places=10,
        verbose_name='CNY balance after transaction'
    )

    # Credits tracking (mirrors CNY fields for the credits unit)
    credits_amount = models.BigIntegerField(
        default=0,
        verbose_name='Credits change',
        help_text='Positive for deposits, negative for deductions.',
    )
    credits_balance_after = models.BigIntegerField(
        default=0,
        verbose_name='Credits balance after transaction',
    )

    # Related records
    usage_record = models.ForeignKey(
        'observability.UsageRecord',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='wallet_transactions',
        help_text='Related UsageRecord for toolkit deductions'
    )
    execution_round = models.ForeignKey(
        'execution.ExecutionRound',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='wallet_transactions',
        help_text='Related ExecutionRound'
    )

    # Metadata
    description = models.TextField(blank=True, verbose_name='Description')
    source = models.CharField(
        max_length=50,
        blank=True,
        verbose_name='Transaction source'
    )
    idempotency_key = models.CharField(
        max_length=160,
        unique=True,
        null=True,
        blank=True,
        verbose_name='Idempotency key',
        help_text=(
            'Unique key for exactly-once financial operations. '
            'Null for legacy and repeatable transactions.'
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Wallet Transaction'
        verbose_name_plural = 'Wallet Transactions'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['tenant', 'created_at']),
            models.Index(fields=['tenant', 'transaction_type']),
        ]

    def __str__(self):
        return f"{self.tenant.name}: {self.get_transaction_type_display()} {self.amount}"
