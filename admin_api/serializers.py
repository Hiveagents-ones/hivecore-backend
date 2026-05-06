"""
Admin API serializers.

Cross-tenant serializers for admin dashboard.
"""

import secrets
import string

from django.contrib.auth.models import User
from rest_framework import serializers

from api.models import (
    Agent, Project, Conversation, Message, Notification, Requirement,
    TeamMember, Task, File, Folder, DesignSession, Ticket,
    UserAssistant, AssistantMemoryEntry,
)
from tenants.models import Tenant, TenantUser, WalletTransaction
from execution.models import (
    ExecutionRound, AgentSelectionDecision, ExecutionArtifact,
    ExecutionLog, ExecutionProgress, PreviewSession,
)
from observability.models import UsageRecord, ExecutionRecord, TimelineEvent
from authentication.models import SocialAccount, InvitationCode
from payments.models import PaymentOrder

from .models import AdminUserProfile


def _generate_random_password(length=15):
    """Generate a random password with letters, digits, and punctuation."""
    alphabet = string.ascii_letters + string.digits + "!@#$%&*"
    return ''.join(secrets.choice(alphabet) for _ in range(length))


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

    # Status
    running_executions = serializers.IntegerField()
    failed_executions = serializers.IntegerField()
    active_projects = serializers.IntegerField()

    # Cost
    total_cost_usd = serializers.DecimalField(max_digits=20, decimal_places=6)
    cost_today_usd = serializers.DecimalField(max_digits=20, decimal_places=6)


# ============ Users ============

class AdminUserSerializer(serializers.ModelSerializer):
    """User serializer for admin panel."""

    tenant_id = serializers.SerializerMethodField()
    tenant_name = serializers.SerializerMethodField()
    tenant_role = serializers.SerializerMethodField()
    generated_password = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = User
        fields = [
            'id', 'username', 'email', 'first_name', 'last_name',
            'is_active', 'is_staff', 'date_joined', 'last_login',
            'tenant_id', 'tenant_name', 'tenant_role', 'generated_password',
        ]
        read_only_fields = ['id', 'date_joined', 'last_login']

    def create(self, validated_data):
        """Create user with auto-generated 15-char random password."""
        password = _generate_random_password(15)
        user = User(**validated_data)
        user.set_password(password)
        user.save()
        AdminUserProfile.objects.create(user=user, must_change_password=True)
        # Stash password so get_generated_password can return it once
        user._generated_password = password
        return user

    def get_generated_password(self, obj):
        """Return generated password only on creation response."""
        return getattr(obj, '_generated_password', None)

    def get_tenant_id(self, obj):
        """Get tenant id from user's tenant profile."""
        try:
            return str(obj.tenant_profile.tenant_id)
        except (TenantUser.DoesNotExist, AttributeError):
            return None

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
    tier = serializers.CharField(source='effective_tier', read_only=True)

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


class AdminInvitationCodeSerializer(serializers.ModelSerializer):
    """InvitationCode serializer for admin panel."""

    is_valid = serializers.BooleanField(read_only=True)

    class Meta:
        model = InvitationCode
        fields = [
            'id', 'code', 'max_uses', 'used_count', 'is_active',
            'daily_reset', 'last_reset_date',
            'is_valid', 'created_at', 'expires_at',
        ]
        read_only_fields = ['id', 'used_count', 'created_at', 'last_reset_date']


class AdminSocialAccountSerializer(serializers.ModelSerializer):
    """SocialAccount serializer for admin panel."""

    username = serializers.CharField(source='user.username', read_only=True)

    class Meta:
        model = SocialAccount
        fields = [
            'id', 'username', 'provider', 'provider_uid', 'union_id',
            'created_at', 'updated_at',
        ]


# ============ Projects ============

class AdminProjectSerializer(serializers.ModelSerializer):
    """Project serializer for admin panel."""

    tenant_name = serializers.SerializerMethodField()

    class Meta:
        model = Project
        fields = [
            'id', 'name', 'description', 'status', 'phase', 'artifact_type',
            'member_count', 'progress', 'total_cost', 'credits_usage',
            'latest_execution_round_id',
            'tenant_id', 'tenant_name',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def get_tenant_name(self, obj):
        """Get tenant name."""
        return obj.tenant.name if obj.tenant else None


class AdminConversationSerializer(serializers.ModelSerializer):
    """Conversation serializer for admin panel."""

    project_name = serializers.CharField(source='project.name', default=None, read_only=True)
    message_count = serializers.SerializerMethodField()

    class Meta:
        model = Conversation
        fields = [
            'id', 'project_id', 'project_name', 'title', 'source_type',
            'first_user_message', 'message_count',
            'created_at', 'updated_at',
        ]

    def get_message_count(self, obj):
        """Get number of messages in this conversation."""
        return obj.messages.count()


class AdminMessageSerializer(serializers.ModelSerializer):
    """Message serializer for admin panel."""

    content_preview = serializers.SerializerMethodField()

    class Meta:
        model = Message
        fields = [
            'id', 'conversation_id', 'type', 'content_preview',
            'tool_use_id', 'created_at',
        ]

    def get_content_preview(self, obj):
        """Get truncated content."""
        return obj.content[:200] if obj.content else ''


class AdminRequirementSerializer(serializers.ModelSerializer):
    """Requirement serializer for admin panel."""

    conversation_id = serializers.IntegerField(source='conversation.id', default=None, read_only=True)
    delivery_standards_count = serializers.SerializerMethodField()

    class Meta:
        model = Requirement
        fields = [
            'id', 'conversation_id', 'content', 'type', 'status', 'role',
            'delivery_standards_count', 'created_at',
        ]

    def get_delivery_standards_count(self, obj):
        """Get number of delivery standards."""
        return obj.delivery_standards.count()


class AdminFileSerializer(serializers.ModelSerializer):
    """File serializer for admin panel."""

    project_name = serializers.CharField(source='project.name', default=None, read_only=True)

    class Meta:
        model = File
        fields = [
            'id', 'project_id', 'project_name', 'name', 'file_type', 'size',
            'content_status', 'url', 'created_at',
        ]


class AdminFolderSerializer(serializers.ModelSerializer):
    """Folder serializer for admin panel."""

    project_name = serializers.CharField(source='project.name', default=None, read_only=True)
    parent_name = serializers.CharField(source='parent.name', default=None, read_only=True)

    class Meta:
        model = Folder
        fields = [
            'id', 'project_name', 'name', 'parent_name', 'created_at',
        ]


class AdminDesignSessionSerializer(serializers.ModelSerializer):
    """DesignSession serializer for admin panel."""

    project_name = serializers.CharField(source='project.name', default=None, read_only=True)

    class Meta:
        model = DesignSession
        fields = [
            'id', 'project_id', 'project_name', 'status', 'version', 'is_streaming',
            'created_at', 'updated_at',
        ]


class AdminTicketSerializer(serializers.ModelSerializer):
    """Ticket serializer for admin panel."""

    username = serializers.CharField(source='user.username', read_only=True)
    description_preview = serializers.SerializerMethodField()

    class Meta:
        model = Ticket
        fields = [
            'id', 'username', 'description_preview', 'status',
            'file_url', 'created_at',
        ]

    def get_description_preview(self, obj):
        """Get truncated description."""
        return obj.description[:200] if obj.description else ''


# ============ Notifications ============

class AdminNotificationSerializer(serializers.ModelSerializer):
    """Notification serializer for admin panel.

    Provides cross-tenant view of all notifications with recipient info.
    """

    recipient_username = serializers.CharField(
        source='recipient.username', read_only=True,
    )

    class Meta:
        model = Notification
        fields = [
            'id', 'recipient', 'recipient_username', 'tenant',
            'notification_type', 'title', 'content', 'link',
            'is_read', 'read_at', 'metadata', 'created_by', 'created_at',
        ]
        read_only_fields = ['id', 'created_by', 'created_at']


class AdminSendNotificationSerializer(serializers.Serializer):
    """Serializer for admin notification send action.

    Supports sending to specific users or broadcasting to a tenant / all users.
    """

    notification_type = serializers.ChoiceField(
        choices=Notification.NotificationType.choices,
        default="announcement",
    )
    title = serializers.CharField(max_length=200)
    content = serializers.CharField(required=False, allow_blank=True, default="")
    link = serializers.CharField(required=False, allow_blank=True, default="")
    metadata = serializers.JSONField(required=False, default=dict)
    user_ids = serializers.ListField(
        child=serializers.IntegerField(),
        required=False,
        help_text="Send to specific user IDs",
    )
    tenant_id = serializers.UUIDField(
        required=False,
        help_text="Broadcast to all users in this tenant",
    )
    broadcast = serializers.BooleanField(
        default=False,
        help_text="Broadcast to all active users",
    )


# ============ Agents ============

class AdminAgentSerializer(serializers.ModelSerializer):
    """Agent serializer for admin panel."""

    tenant_name = serializers.SerializerMethodField()

    class Meta:
        model = Agent
        fields = [
            'id', 'name', 'agent_no', 'duty', 'source_type',
            'avatar', 'cost_per_min', 'tags', 'domains',
            'tenant_name',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def get_tenant_name(self, obj):
        """Get tenant name."""
        return obj.tenant.name if obj.tenant else 'System'


class AdminTeamMemberSerializer(serializers.ModelSerializer):
    """TeamMember serializer for admin panel."""

    project_name = serializers.CharField(source='project.name', read_only=True)
    agent_name = serializers.CharField(source='agent.name', read_only=True)
    agent_no = serializers.CharField(source='agent.agent_no', read_only=True)

    class Meta:
        model = TeamMember
        fields = [
            'id', 'project_id', 'project_name', 'agent_name', 'agent_no',
            'role', 'status', 'cost', 'progress', 'progress_total',
            'joined_at',
        ]


class AdminTaskSerializer(serializers.ModelSerializer):
    """Task serializer for admin panel."""

    project_name = serializers.CharField(source='project.name', read_only=True)
    agent_name = serializers.SerializerMethodField()

    class Meta:
        model = Task
        fields = [
            'id', 'project_id', 'project_name', 'agent_name', 'title', 'status',
            'agent_type', 'cost', 'progress', 'progress_total',
            'created_at',
        ]

    def get_agent_name(self, obj):
        """Get agent name."""
        return obj.agent.name if obj.agent else None


class AdminAgentSelectionDecisionSerializer(serializers.ModelSerializer):
    """AgentSelectionDecision serializer for admin panel."""

    class Meta:
        model = AgentSelectionDecision
        fields = [
            'id', 'execution_round_id', 'agent_name',
            's_base_score', 'requirement_fit_score', 'total_score',
            'is_selected', 'is_cold_start', 'role_assigned',
            'selection_order', 'created_at',
        ]


# ============ Execution ============

class AdminExecutionRoundSerializer(serializers.ModelSerializer):
    """ExecutionRound serializer for admin panel."""

    project_name = serializers.SerializerMethodField()
    tenant_name = serializers.SerializerMethodField()

    class Meta:
        model = ExecutionRound
        fields = [
            'id', 'round_number', 'status', 'execution_phase',
            'started_at', 'completed_at',
            'total_tokens', 'total_cost_usd', 'total_llm_calls',
            'current_inner_round', 'total_inner_rounds',
            'total_requirements', 'passed_requirements', 'failed_requirements',
            'user_acceptance',
            'error_message', 'summary',
            'project_id', 'project_name', 'tenant_id', 'tenant_name',
            'created_at',
        ]

    def get_project_name(self, obj):
        """Get project name."""
        return obj.project.name if obj.project else None

    def get_tenant_name(self, obj):
        """Get tenant name."""
        return obj.tenant.name if obj.tenant else None


class AdminExecutionArtifactSerializer(serializers.ModelSerializer):
    """ExecutionArtifact serializer for admin panel."""

    agent_name = serializers.SerializerMethodField()

    class Meta:
        model = ExecutionArtifact
        fields = [
            'id', 'execution_round_id', 'artifact_type', 'file_path',
            'file_name', 'language', 'size_bytes', 'agent_name',
            'created_at',
        ]

    def get_agent_name(self, obj):
        """Get generator agent name."""
        return obj.generated_by_agent.name if obj.generated_by_agent else None


class AdminExecutionLogSerializer(serializers.ModelSerializer):
    """ExecutionLog serializer for admin panel."""

    agent_name = serializers.SerializerMethodField()
    message_preview = serializers.SerializerMethodField()

    class Meta:
        model = ExecutionLog
        fields = [
            'id', 'execution_round_id', 'level', 'message_preview',
            'agent_name', 'source', 'timestamp',
        ]

    def get_agent_name(self, obj):
        """Get agent name."""
        return obj.agent.name if obj.agent else None

    def get_message_preview(self, obj):
        """Get truncated message."""
        return obj.message[:200] if obj.message else ''


class AdminExecutionProgressSerializer(serializers.ModelSerializer):
    """ExecutionProgress serializer for admin panel."""

    execution_round_id = serializers.UUIDField(source='execution_round.id', read_only=True)

    class Meta:
        model = ExecutionProgress
        fields = [
            'execution_round_id', 'current_phase', 'current_agent',
            'current_task', 'progress_percent',
            'completed_tasks', 'total_tasks',
            'completed_requirements', 'total_requirements',
            'updated_at',
        ]


class AdminPreviewSessionSerializer(serializers.ModelSerializer):
    """PreviewSession serializer for admin panel."""

    preview_url = serializers.CharField(read_only=True)

    class Meta:
        model = PreviewSession
        fields = [
            'id', 'execution_round_id', 'status', 'preview_type',
            'container_ip', 'exposed_port', 'preview_hash', 'preview_url',
            'created_at', 'started_at', 'expires_at',
        ]


# ============ Finance ============

class AdminWalletTransactionSerializer(serializers.ModelSerializer):
    """WalletTransaction serializer for admin panel."""

    tenant_name = serializers.SerializerMethodField()
    execution_round_id = serializers.UUIDField(
        source='execution_round.id', default=None, read_only=True
    )

    class Meta:
        model = WalletTransaction
        fields = [
            'id', 'tenant_id', 'transaction_type', 'amount', 'balance_after',
            'description', 'source', 'execution_round_id',
            'tenant_name',
            'created_at',
        ]

    def get_tenant_name(self, obj):
        """Get tenant name."""
        return obj.tenant.name if obj.tenant else None


class AdminPaymentOrderSerializer(serializers.ModelSerializer):
    """PaymentOrder serializer for admin panel."""

    tenant_name = serializers.SerializerMethodField()
    username = serializers.CharField(source='user.username', read_only=True)

    class Meta:
        model = PaymentOrder
        fields = [
            'id', 'order_no', 'tenant_id', 'tenant_name', 'username',
            'amount_cny', 'amount_usd', 'exchange_rate',
            'payment_method', 'status', 'trade_no',
            'created_at', 'paid_at',
        ]

    def get_tenant_name(self, obj):
        """Get tenant name."""
        return obj.tenant.name if obj.tenant else None


class AdminUsageRecordSerializer(serializers.ModelSerializer):
    """UsageRecord serializer for admin panel."""

    project_name = serializers.SerializerMethodField()

    class Meta:
        model = UsageRecord
        fields = [
            'id', 'project_id', 'project_name', 'agent_name', 'model_name',
            'input_tokens', 'output_tokens', 'total_tokens',
            'cost_usd', 'duration_ms', 'timestamp',
        ]

    def get_project_name(self, obj):
        """Get project name."""
        return obj.project.name if obj.project else None


# ============ Observability ============

class AdminExecutionRecordSerializer(serializers.ModelSerializer):
    """ExecutionRecord serializer for admin panel."""

    project_name = serializers.SerializerMethodField()

    class Meta:
        model = ExecutionRecord
        fields = [
            'id', 'project_id', 'project_name', 'agent_name', 'node_id',
            'status', 'duration_ms', 'llm_calls',
            'total_tokens', 'total_cost_usd',
            'start_time', 'end_time',
        ]

    def get_project_name(self, obj):
        """Get project name."""
        return obj.project.name if obj.project else None


class AdminTimelineEventSerializer(serializers.ModelSerializer):
    """TimelineEvent serializer for admin panel."""

    message_preview = serializers.SerializerMethodField()

    class Meta:
        model = TimelineEvent
        fields = [
            'id', 'event_type', 'agentscope_agent_id', 'node_id',
            'message_preview', 'timestamp',
        ]

    def get_message_preview(self, obj):
        """Get truncated message."""
        return obj.message[:200] if obj.message else ''


# ============ AI Assistant ============

class AdminUserAssistantSerializer(serializers.ModelSerializer):
    """UserAssistant serializer for admin panel."""

    username = serializers.CharField(source='user.username', read_only=True)

    class Meta:
        model = UserAssistant
        fields = [
            'id', 'username', 'name', 'knowledge_initialized',
            'created_at', 'updated_at',
        ]


class AdminAssistantMemoryEntrySerializer(serializers.ModelSerializer):
    """AssistantMemoryEntry serializer for admin panel."""

    content_preview = serializers.SerializerMethodField()

    class Meta:
        model = AssistantMemoryEntry
        fields = [
            'id', 'user_assistant_id', 'session_id', 'entry_type',
            'role', 'content_preview', 'created_at',
        ]

    def get_content_preview(self, obj):
        """Get truncated content."""
        return obj.content[:200] if obj.content else ''
