"""
Admin API serializers.

Cross-tenant serializers for admin dashboard.
"""

from django.contrib.auth.models import User
from rest_framework import serializers

from api.models import Agent, Project
from tenants.models import Tenant, TenantUser, WalletTransaction
from execution.models import ExecutionRound
from observability.models import UsageRecord


# ============ Dashboard ============

class DashboardStatsSerializer(serializers.Serializer):
    """Dashboard overview statistics."""

    total_users = serializers.IntegerField()
    total_tenants = serializers.IntegerField()
    total_projects = serializers.IntegerField()
    total_agents = serializers.IntegerField()
    total_executions = serializers.IntegerField()

    # Recent activity
    new_users_today = serializers.IntegerField()
    new_projects_today = serializers.IntegerField()
    executions_today = serializers.IntegerField()

    # Cost
    total_cost_usd = serializers.DecimalField(max_digits=20, decimal_places=6)
    cost_today_usd = serializers.DecimalField(max_digits=20, decimal_places=6)


# ============ Users ============

class AdminUserSerializer(serializers.ModelSerializer):
    """User serializer for admin panel."""

    tenant_name = serializers.SerializerMethodField()
    tenant_role = serializers.SerializerMethodField()
    password = serializers.CharField(write_only=True, required=False)

    class Meta:
        model = User
        fields = [
            'id', 'username', 'email', 'first_name', 'last_name',
            'is_active', 'is_staff', 'date_joined', 'last_login',
            'tenant_name', 'tenant_role', 'password',
        ]
        read_only_fields = ['id', 'date_joined', 'last_login']

    def create(self, validated_data):
        """Create user with properly hashed password."""
        password = validated_data.pop('password', None)
        user = User(**validated_data)
        if password:
            user.set_password(password)
        else:
            user.set_unusable_password()
        user.save()
        return user

    def update(self, instance, validated_data):
        """Update user, hash password if provided."""
        password = validated_data.pop('password', None)
        instance = super().update(instance, validated_data)
        if password:
            instance.set_password(password)
            instance.save(update_fields=['password'])
        return instance

    def get_tenant_name(self, obj):
        """Get tenant name from user's tenant profile."""
        try:
            return obj.tenant_profile.tenant.name
        except (TenantUser.DoesNotExist, AttributeError):
            return None

    def get_tenant_role(self, obj):
        """Get tenant role from user's tenant profile."""
        try:
            return obj.tenant_profile.role
        except (TenantUser.DoesNotExist, AttributeError):
            return None


# ============ Tenants ============

class AdminTenantSerializer(serializers.ModelSerializer):
    """Tenant serializer for admin panel."""

    user_count = serializers.SerializerMethodField()
    project_count = serializers.SerializerMethodField()

    class Meta:
        model = Tenant
        fields = [
            'id', 'name', 'slug', 'tier', 'is_active',
            'max_tokens_per_month', 'max_projects', 'max_agents_per_project',
            'wallet_balance', 'overdraft_limit',
            'user_count', 'project_count',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def get_user_count(self, obj):
        """Get number of users in this tenant."""
        return obj.members.count()

    def get_project_count(self, obj):
        """Get number of projects in this tenant."""
        return obj.projects.count()


# ============ Projects ============

class AdminProjectSerializer(serializers.ModelSerializer):
    """Project serializer for admin panel."""

    tenant_name = serializers.SerializerMethodField()

    class Meta:
        model = Project
        fields = [
            'id', 'name', 'description', 'status', 'phase',
            'member_count', 'progress', 'total_cost',
            'tenant_name',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def get_tenant_name(self, obj):
        """Get tenant name."""
        return obj.tenant.name if obj.tenant else None


# ============ Agents ============

class AdminAgentSerializer(serializers.ModelSerializer):
    """Agent serializer for admin panel."""

    tenant_name = serializers.SerializerMethodField()

    class Meta:
        model = Agent
        fields = [
            'id', 'name', 'agent_no', 'duty', 'source_type',
            'avatar', 'cost_per_min',
            'tenant_name',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def get_tenant_name(self, obj):
        """Get tenant name."""
        return obj.tenant.name if obj.tenant else 'System'


# ============ Executions ============

class AdminExecutionRoundSerializer(serializers.ModelSerializer):
    """ExecutionRound serializer for admin panel."""

    project_name = serializers.SerializerMethodField()
    tenant_name = serializers.SerializerMethodField()

    class Meta:
        model = ExecutionRound
        fields = [
            'id', 'round_number', 'status',
            'started_at', 'completed_at',
            'total_tokens', 'total_cost_usd', 'total_llm_calls',
            'project_name', 'tenant_name',
            'created_at',
        ]

    def get_project_name(self, obj):
        """Get project name."""
        return obj.project.name if obj.project else None

    def get_tenant_name(self, obj):
        """Get tenant name."""
        return obj.tenant.name if obj.tenant else None


# ============ Wallet ============

class AdminWalletTransactionSerializer(serializers.ModelSerializer):
    """WalletTransaction serializer for admin panel."""

    tenant_name = serializers.SerializerMethodField()

    class Meta:
        model = WalletTransaction
        fields = [
            'id', 'transaction_type', 'amount', 'balance_after',
            'description', 'source',
            'tenant_name',
            'created_at',
        ]

    def get_tenant_name(self, obj):
        """Get tenant name."""
        return obj.tenant.name if obj.tenant else None
