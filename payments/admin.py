"""
Payment admin configuration.
"""

from django.contrib import admin

from .models import PaymentOrder


@admin.register(PaymentOrder)
class PaymentOrderAdmin(admin.ModelAdmin):
    """Admin view for PaymentOrder model."""

    list_display = [
        'order_no',
        'tenant',
        'user',
        'amount_cny',
        'amount_usd',
        'payment_method',
        'status',
        'created_at',
        'paid_at',
    ]
    list_filter = ['status', 'payment_method', 'created_at']
    search_fields = ['order_no', 'trade_no', 'tenant__name', 'user__username']
    readonly_fields = [
        'id',
        'order_no',
        'tenant',
        'user',
        'amount_cny',
        'amount_usd',
        'exchange_rate',
        'payment_method',
        'status',
        'qr_code_url',
        'trade_no',
        'wallet_transaction',
        'callback_raw',
        'created_at',
        'updated_at',
        'paid_at',
        'expired_at',
    ]
    ordering = ['-created_at']

    def has_add_permission(self, request):
        """Disable manual creation."""
        return False

    def has_delete_permission(self, request, obj=None):
        """Disable deletion."""
        return False
