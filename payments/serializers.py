"""
Payment serializers for HiveCore.
"""

from decimal import Decimal

from django.conf import settings
from rest_framework import serializers

from .models import PaymentOrder

# Subscription tier pricing (CNY per month, except supporter = one-time)
SUBSCRIPTION_PRICES = {
    'pro':       Decimal('50.00'),    # ¥/month
    'supporter': Decimal('168.00'),   # ¥ one-time
    'max':       Decimal('200.00'),   # ¥/month
}


class CreateOrderSerializer(serializers.Serializer):
    """Serializer for creating a payment order.

    Attributes:
        amount_cny (`Decimal`):
            Payment amount in CNY (required for recharge, ignored for subscription).
        payment_method (`str`):
            Payment method: alipay or wechat.
        order_type (`str`):
            Order type: recharge or subscription.
        subscription_tier (`str`):
            Target tier for subscription orders.
        subscription_months (`int`):
            Duration in months for subscription orders.
    """

    amount_cny = serializers.DecimalField(
        max_digits=10, decimal_places=2, required=False,
    )
    payment_method = serializers.ChoiceField(
        choices=PaymentOrder.PaymentMethod.choices,
    )
    order_type = serializers.ChoiceField(
        choices=PaymentOrder.OrderType.choices,
        default=PaymentOrder.OrderType.RECHARGE,
    )
    subscription_tier = serializers.ChoiceField(
        choices=[('pro', 'Pro'), ('supporter', 'Supporter'), ('max', 'Max')],
        required=False,
    )
    subscription_months = serializers.IntegerField(
        default=1, min_value=1, max_value=12,
    )

    def validate_amount_cny(self, value):
        """Validate amount is within allowed range.

        Args:
            value (`Decimal`):
                The CNY amount to validate.

        Returns:
            `Decimal`:
                The validated amount.

        Raises:
            serializers.ValidationError: If amount is out of range.
        """
        if value is None:
            return value
        min_amount = getattr(settings, 'PAYMENT_MIN_AMOUNT_CNY', Decimal('1.00'))
        max_amount = getattr(settings, 'PAYMENT_MAX_AMOUNT_CNY', Decimal('10000.00'))

        if value < min_amount:
            raise serializers.ValidationError(
                f"Minimum amount is {min_amount} CNY."
            )
        if value > max_amount:
            raise serializers.ValidationError(
                f"Maximum amount is {max_amount} CNY."
            )
        return value

    def validate_payment_method(self, value):
        """Validate payment method availability.

        Args:
            value (`str`):
                The payment method.

        Returns:
            `str`:
                The validated payment method.

        Raises:
            serializers.ValidationError: If wechat is not enabled.
        """
        if value == 'wechat' and not getattr(settings, 'WECHAT_PAY_ENABLED', False):
            raise serializers.ValidationError(
                "WeChat Pay is not yet available."
            )
        return value

    def validate(self, attrs):
        """Cross-field validation.

        Args:
            attrs (`dict`):
                Validated data.

        Returns:
            `dict`:
                Validated data with computed amount for subscriptions.

        Raises:
            serializers.ValidationError: If required fields are missing.
        """
        order_type = attrs.get('order_type', 'recharge')

        if order_type == 'subscription':
            tier = attrs.get('subscription_tier')
            if not tier:
                raise serializers.ValidationError(
                    {'subscription_tier': 'Required for subscription orders.'}
                )

            if tier == 'supporter':
                # Force one-time semantics: supporter is a lifetime purchase
                attrs['subscription_months'] = 1
                # Repurchase + sold-out checks (only if authenticated request user attached)
                request = self.context.get('request')
                if request and getattr(request, 'user', None) and request.user.is_authenticated:
                    from tenants.models import Tenant
                    profile = getattr(request.user, 'tenant_profile', None)
                    if profile:
                        tenant = profile.tenant
                        if tenant.supporter_number is not None:
                            raise serializers.ValidationError({
                                'subscription_tier': (
                                    f"You're already a supporter "
                                    f"(#{tenant.supporter_number}). "
                                    f"This tier cannot be repurchased."
                                ),
                            })
                    current_supporters = (Tenant.objects
                                          .exclude(supporter_number__isnull=True)
                                          .exclude(supporter_number='')
                                          .count())
                    if current_supporters >= 100:
                        raise serializers.ValidationError({
                            'subscription_tier': "Supporter is sold out (100/100).",
                        })

            months = attrs.get('subscription_months', 1)
            price = SUBSCRIPTION_PRICES.get(tier)
            if not price:
                raise serializers.ValidationError(
                    {'subscription_tier': f'Invalid tier: {tier}'}
                )
            attrs['amount_cny'] = price * months
        else:
            if not attrs.get('amount_cny'):
                raise serializers.ValidationError(
                    {'amount_cny': 'Required for recharge orders.'}
                )

        return attrs


class PaymentOrderSerializer(serializers.ModelSerializer):
    """Serializer for returning payment order data.

    Returns order details including QR code URL for frontend rendering.
    """

    class Meta:
        model = PaymentOrder
        fields = [
            'id',
            'order_no',
            'amount_cny',
            'amount_usd',
            'exchange_rate',
            'payment_method',
            'order_type',
            'subscription_tier',
            'subscription_months',
            'status',
            'qr_code_url',
            'created_at',
            'expired_at',
            'paid_at',
        ]
        read_only_fields = fields


class OrderStatusSerializer(serializers.ModelSerializer):
    """Lightweight serializer for polling order status.

    Returns only the fields needed for status checking.
    """

    class Meta:
        model = PaymentOrder
        fields = [
            'order_no',
            'status',
            'order_type',
            'paid_at',
            'amount_cny',
            'amount_usd',
        ]
        read_only_fields = fields
