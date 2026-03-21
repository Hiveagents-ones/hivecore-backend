from django.contrib import admin
from .models import Tenant, TenantUser, WalletTransaction


@admin.register(Tenant)
class TenantAdmin(admin.ModelAdmin):
    list_display = [
        'name', 'slug', 'tier', 'credits_balance',
        'wallet_balance', 'overdraft_limit', 'is_active', 'created_at',
    ]
    list_filter = ['tier', 'is_active']
    search_fields = ['name', 'slug']
    readonly_fields = ['id', 'api_key', 'created_at', 'updated_at']

    fieldsets = (
        (None, {
            'fields': ('id', 'name', 'slug', 'tier')
        }),
        ('API Access', {
            'fields': ('api_key',),
            'classes': ('collapse',)
        }),
        ('Credits', {
            'fields': ('credits_balance', 'last_monthly_grant_at'),
            'description': 'Primary consumption unit. 1 credit = 0.10 CNY.',
        }),
        ('Wallet (CNY Audit)', {
            'fields': ('wallet_balance', 'overdraft_limit'),
            'description': 'CNY balance retained for financial audit.',
        }),
        ('Quotas', {
            'fields': ('max_tokens_per_month', 'max_projects', 'max_agents_per_project')
        }),
        ('Status', {
            'fields': ('is_active', 'created_at', 'updated_at')
        }),
    )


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
