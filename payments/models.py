"""
Payment order models for HiveCore.

Tracks payment orders for Alipay and WeChat Pay integrations.
"""

import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


class PaymentOrder(models.Model):
    """Payment order record for tracking payment lifecycle.

    Each order maps to one external payment transaction (Alipay/WeChat).
    """

    class PaymentMethod(models.TextChoices):
        ALIPAY = 'alipay', 'Alipay'
        WECHAT = 'wechat', 'WeChat Pay'

    class Status(models.TextChoices):
        PENDING = 'pending', 'Pending'
        PAID = 'paid', 'Paid'
        EXPIRED = 'expired', 'Expired'
        FAILED = 'failed', 'Failed'
        REFUNDED = 'refunded', 'Refunded'

    class OrderType(models.TextChoices):
        RECHARGE = 'recharge', 'Credit Recharge'
        SUBSCRIPTION = 'subscription', 'Subscription Purchase'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    order_no = models.CharField(
        max_length=64,
        unique=True,
        db_index=True,
        verbose_name='Business order number',
    )

    # Ownership
    tenant = models.ForeignKey(
        'tenants.Tenant',
        on_delete=models.CASCADE,
        related_name='payment_orders',
    )
    user = models.ForeignKey(
        'auth.User',
        on_delete=models.CASCADE,
        related_name='payment_orders',
    )

    # Amounts
    amount_cny = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        verbose_name='Amount (CNY)',
    )
    amount_usd = models.DecimalField(
        max_digits=20,
        decimal_places=10,
        verbose_name='Amount (USD)',
    )
    exchange_rate = models.DecimalField(
        max_digits=10,
        decimal_places=6,
        verbose_name='CNY to USD exchange rate',
    )

    # Payment details
    payment_method = models.CharField(
        max_length=20,
        choices=PaymentMethod.choices,
        verbose_name='Payment method',
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        verbose_name='Order status',
    )
    qr_code_url = models.URLField(
        max_length=2048,
        blank=True,
        verbose_name='Payment URL (rendered as QR code)',
    )
    trade_no = models.CharField(
        max_length=128,
        blank=True,
        verbose_name='Payment platform trade number',
    )

    # Order type: credit recharge or subscription purchase
    order_type = models.CharField(
        max_length=20,
        choices=OrderType.choices,
        default=OrderType.RECHARGE,
        verbose_name='Order type',
    )

    # Subscription fields (only populated for subscription orders)
    subscription_tier = models.CharField(
        max_length=20,
        blank=True,
        verbose_name='Target subscription tier',
    )
    subscription_months = models.IntegerField(
        default=1,
        verbose_name='Subscription duration in months',
    )

    # Related wallet transaction
    wallet_transaction = models.OneToOneField(
        'tenants.WalletTransaction',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='payment_order',
    )

    # Audit
    callback_raw = models.JSONField(
        null=True,
        blank=True,
        verbose_name='Raw callback data for audit',
    )

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    expired_at = models.DateTimeField(
        verbose_name='Expiration time',
    )

    class Meta:
        verbose_name = 'Payment Order'
        verbose_name_plural = 'Payment Orders'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['tenant', 'created_at']),
            models.Index(fields=['status', 'expired_at']),
            models.Index(fields=['order_no']),
        ]

    def __str__(self):
        return f"{self.order_no} ({self.get_status_display()})"

    @property
    def is_expired(self) -> bool:
        """Check if this order has expired."""
        if self.status != self.Status.PENDING:
            return False
        return timezone.now() >= self.expired_at

    def save(self, *args, **kwargs):
        """Auto-set expired_at if not provided."""
        if not self.expired_at:
            expire_seconds = getattr(
                settings, 'PAYMENT_ORDER_EXPIRE_SECONDS', 7200,
            )
            self.expired_at = timezone.now() + timezone.timedelta(
                seconds=expire_seconds,
            )
        super().save(*args, **kwargs)
