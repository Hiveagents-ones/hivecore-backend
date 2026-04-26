from django.contrib import admin
from django.utils import timezone
from .models import Tenant, TenantUser, WalletTransaction


@admin.register(Tenant)
class TenantAdmin(admin.ModelAdmin):
    list_display = [
        'name', 'slug', 'credits_balance',
        'wallet_balance', 'overdraft_limit', 'is_active',
        'effective_tier', 'supporter_number', 'max_expires_at',
        'created_at',
    ]
    list_filter = ['is_active']
    search_fields = ['name', 'slug']
    readonly_fields = ['id', 'api_key', 'created_at', 'updated_at', 'effective_tier']

    fieldsets = (
        (None, {
            'fields': ('id', 'name', 'slug')
        }),
        ('API Access', {
            'fields': ('api_key',),
            'classes': ('collapse',)
        }),
        ('Credits', {
            'fields': ('credits_balance',),
            'description': 'Primary consumption unit. 1 credit = 0.10 CNY.',
        }),
        ('Wallet (CNY Audit)', {
            'fields': ('wallet_balance', 'overdraft_limit'),
            'description': 'CNY balance retained for financial audit.',
        }),
        ('Subscription Buckets', {
            'fields': ('pro_expires_at', 'max_expires_at', 'supporter_number', 'effective_tier'),
            'description': (
                'Subscription expiry dates and supporter slot. '
                'effective_tier is read-only (computed from current expiry).'
            ),
        }),
        ('Quotas', {
            'fields': ('max_tokens_per_month', 'max_projects', 'max_agents_per_project')
        }),
        ('Status', {
            'fields': ('is_active', 'created_at', 'updated_at')
        }),
    )

    @admin.display(description='Effective Tier')
    def effective_tier(self, obj):
        """Return the current active subscription tier for display."""
        now = timezone.now()
        if obj.supporter_number:
            return f'Supporter #{obj.supporter_number}'
        if obj.max_expires_at and obj.max_expires_at > now:
            return 'Max'
        if obj.pro_expires_at and obj.pro_expires_at > now:
            return 'Pro'
        return 'Free'


@admin.register(TenantUser)
class TenantUserAdmin(admin.ModelAdmin):
    list_display = ['user', 'tenant', 'role', 'joined_at']
    list_filter = ['role', 'tenant']
    search_fields = ['user__username', 'tenant__name']
    raw_id_fields = ['user', 'tenant']


@admin.register(WalletTransaction)
class WalletTransactionAdmin(admin.ModelAdmin):
    list_display = [
        'tenant', 'transaction_type',
        'credits_amount', 'credits_balance_after',
        'amount', 'balance_after', 'created_at',
    ]
    list_filter = ['transaction_type', 'created_at']
    search_fields = ['tenant__name', 'description']
    readonly_fields = [
        'id', 'tenant', 'transaction_type',
        'credits_amount', 'credits_balance_after',
        'amount', 'balance_after',
        'usage_record', 'execution_round', 'description', 'source', 'created_at',
    ]
    raw_id_fields = ['tenant', 'usage_record', 'execution_round']
    date_hierarchy = 'created_at'

    def has_add_permission(self, request):
        return False  # Transactions are created programmatically only

    def has_change_permission(self, request, obj=None):
        return False  # Transactions are immutable for audit purposes
