"""
Payment serializers for HiveCore.
"""

from decimal import Decimal

from django.conf import settings
from rest_framework import serializers

from .models import PaymentOrder


class CreateOrderSerializer(serializers.Serializer):
    """Serializer for creating a payment order.

    Attributes:
        amount_cny (`Decimal`):
            Payment amount in CNY.
        payment_method (`str`):
            Payment method: alipay or wechat.
    """

    amount_cny = serializers.DecimalField(max_digits=10, decimal_places=2)
    payment_method = serializers.ChoiceField(
        choices=PaymentOrder.PaymentMethod.choices,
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
            'paid_at',
            'amount_cny',
            'amount_usd',
        ]
        read_only_fields = fields
