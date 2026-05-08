"""
Admin API views.

Cross-tenant admin endpoints. All views require is_staff=True.
"""

import datetime
from decimal import Decimal

from django.contrib.auth.models import User
from django.db import transaction as db_transaction
from django.db.models import Count, Sum
from django.utils import timezone
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from api.models import (
    Agent, Project, Conversation, Message, Notification, Requirement,
    TeamMember, Task, File, Folder, DesignSession, Ticket,
    UserAssistant, AssistantMemoryEntry,
)
from tenants.models import Tenant, WalletTransaction
from execution.models import (
    ExecutionRound, AgentSelectionDecision, ExecutionArtifact,
    ExecutionLog, ExecutionProgress, PreviewSession,
)
from observability.models import UsageRecord, ExecutionRecord, TimelineEvent
from authentication.models import SocialAccount, InvitationCode
from payments.models import PaymentOrder

from core._exceptions import BusinessError
from .permissions import IsAdminUser
from .serializers import (
    DashboardStatsSerializer,
    AdminUserSerializer,
    AdminTenantSerializer,
    AdminInvitationCodeSerializer,
    AdminSocialAccountSerializer,
    AdminProjectSerializer,
    AdminConversationSerializer,
    AdminMessageSerializer,
    AdminNotificationSerializer,
    AdminRequirementSerializer,
    AdminFileSerializer,
    AdminFolderSerializer,
    AdminDesignSessionSerializer,
    AdminTicketSerializer,
    AdminSendNotificationSerializer,
    AdminAgentSerializer,
    AdminTeamMemberSerializer,
    AdminTaskSerializer,
    AdminAgentSelectionDecisionSerializer,
    AdminExecutionRoundSerializer,
    AdminExecutionArtifactSerializer,
    AdminExecutionLogSerializer,
    AdminExecutionProgressSerializer,
    AdminPreviewSessionSerializer,
    AdminWalletTransactionSerializer,
    AdminPaymentOrderSerializer,
    AdminUsageRecordSerializer,
    AdminExecutionRecordSerializer,
    AdminTimelineEventSerializer,
    AdminUserAssistantSerializer,
    AdminAssistantMemoryEntrySerializer,
)


# ============ Auth & Profile ============

class AdminMeView(APIView):
    """Admin user profile check.

    GET /api/admin/me/
    Returns current user info with is_staff flag and must_change_password.
    """

    permission_classes = [IsAdminUser]

    def get(self, request):
        """Return current admin user info."""
        from .models import AdminUserProfile

        user = request.user
        must_change = False
        try:
            must_change = user.admin_profile.must_change_password
        except AdminUserProfile.DoesNotExist:
            pass
        return Response({
            'id': user.id,
            'username': user.username,
            'email': user.email,
            'is_staff': user.is_staff,
            'is_active': user.is_active,
            'must_change_password': must_change,
        })


class ChangePasswordView(APIView):
    """Force password change endpoint.

    POST /api/admin/change-password/
    Body: {"old_password": "...", "new_password": "..."}
    """

    permission_classes = [IsAdminUser]

    def post(self, request):
        """Change current user's password."""
        from .models import AdminUserProfile

        old_password = request.data.get('old_password', '')
        new_password = request.data.get('new_password', '')

        if not new_password or len(new_password) < 6:
            raise BusinessError(4010016)

        user = request.user
        if not user.check_password(old_password):
            raise BusinessError(4010017)

        user.set_password(new_password)
        user.save(update_fields=['password'])

        try:
            profile = user.admin_profile
            profile.must_change_password = False
            profile.save(update_fields=['must_change_password'])
        except AdminUserProfile.DoesNotExist:
            pass

        return Response({'detail': '密码修改成功'})


# ============ Dashboard ============

class DashboardView(APIView):
    """Admin dashboard overview statistics.

    GET /api/admin/dashboard/
    """

    permission_classes = [IsAdminUser]

    def get(self, request):
        """Return dashboard statistics with alerts, trends, and rankings."""
        now = timezone.now()
        today = now.date()
        today_start = timezone.make_aware(
            timezone.datetime.combine(today, timezone.datetime.min.time())
        )

        total_cost = UsageRecord.objects.aggregate(
            total=Sum('cost_usd')
        )['total'] or Decimal('0')
        cost_today = UsageRecord.objects.filter(
            timestamp__gte=today_start
        ).aggregate(total=Sum('cost_usd'))['total'] or Decimal('0')

        failed_24h = ExecutionRound.objects.filter(
            status='failed',
            created_at__gte=now - datetime.timedelta(hours=24),
        )
        running_long = ExecutionRound.objects.filter(
            status='running',
            started_at__lte=now - datetime.timedelta(minutes=30),
        )
        low_balance_tenants = Tenant.objects.filter(
            is_active=True,
            wallet_balance__lt=Decimal('10'),
        )

        # Alerts
        alerts = []
        if failed_24h.exists():
            alerts.append({
                'type': 'error',
                'message': f'{failed_24h.count()} 个执行在过去 24 小时内失败',
                'count': failed_24h.count(),
                'link': '/executions?status=failed',
            })
        if running_long.exists():
            alerts.append({
                'type': 'warning',
                'message': f'{running_long.count()} 个执行运行超过 30 分钟',
                'count': running_long.count(),
                'link': '/executions?status=running',
            })
        if low_balance_tenants.exists():
            alerts.append({
                'type': 'warning',
                'message': f'{low_balance_tenants.count()} 个租户余额不足',
                'count': low_balance_tenants.count(),
                'link': '/tenants',
            })

        # 7-day trends
        seven_days_ago = today - datetime.timedelta(days=6)
        daily_executions = []
        daily_cost = []
        for i in range(7):
            d = seven_days_ago + datetime.timedelta(days=i)
            d_start = timezone.make_aware(
                timezone.datetime.combine(d, timezone.datetime.min.time())
            )
            d_end = timezone.make_aware(
                timezone.datetime.combine(
                    d + datetime.timedelta(days=1),
                    timezone.datetime.min.time(),
                )
            )
            daily_executions.append({
                'date': d.isoformat(),
                'count': ExecutionRound.objects.filter(
                    created_at__gte=d_start, created_at__lt=d_end
                ).count(),
            })
            day_cost = UsageRecord.objects.filter(
                timestamp__gte=d_start, timestamp__lt=d_end
            ).aggregate(total=Sum('cost_usd'))['total'] or Decimal('0')
            daily_cost.append({
                'date': d.isoformat(),
                'cost': str(day_cost),
            })

        # Top 5 tenants by cost
        top_tenants = list(
            UsageRecord.objects.values('project__tenant__id', 'project__tenant__name')
            .annotate(total_cost=Sum('cost_usd'))
            .filter(project__tenant__isnull=False)
            .order_by('-total_cost')[:5]
        )

        # Recent 10 executions
        recent_executions = list(
            ExecutionRound.objects.select_related('project')
            .order_by('-created_at')[:10]
            .values('id', 'project__name', 'status', 'started_at', 'total_cost_usd')
        )

        data = {
            'total_users': User.objects.count(),
            'total_tenants': Tenant.objects.count(),
            'total_projects': Project.objects.count(),
            'total_agents': Agent.objects.count(),
            'total_executions': ExecutionRound.objects.count(),
            'new_users_today': User.objects.filter(
                date_joined__gte=today_start
            ).count(),
            'new_projects_today': Project.objects.filter(
                created_at__gte=today_start
            ).count(),
            'executions_today': ExecutionRound.objects.filter(
                created_at__gte=today_start
            ).count(),
            'running_executions': ExecutionRound.objects.filter(
                status='running'
            ).count(),
            'failed_executions': ExecutionRound.objects.filter(
                status='failed'
            ).count(),
            'active_projects': Project.objects.filter(
                status='in_progress'
            ).count(),
            'total_cost_usd': total_cost,
            'cost_today_usd': cost_today,
            # Enhanced fields
            'alerts': alerts,
            'trends': {
                'daily_executions': daily_executions,
                'daily_cost': daily_cost,
            },
            'top_tenants': [
                {
                    'id': str(t['project__tenant__id']),
                    'name': t['project__tenant__name'],
                    'total_cost': str(t['total_cost'] or 0),
                    'project_count': Project.objects.filter(
                        tenant_id=t['project__tenant__id']
                    ).count(),
                }
                for t in top_tenants
            ],
            'recent_executions': [
                {
                    'id': str(e['id']),
                    'project_name': e['project__name'] or '-',
                    'status': e['status'],
                    'started_at': e['started_at'].isoformat() if e['started_at'] else None,
                    'total_cost_usd': str(e['total_cost_usd']),
                }
                for e in recent_executions
            ],
        }

        return Response(data)


# ============ Users & Auth ============

class UserViewSet(viewsets.ModelViewSet):
    """Admin user management."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminUserSerializer
    queryset = User.objects.select_related('tenant_profile__tenant').all()
    filterset_fields = ['is_active', 'is_staff']
    search_fields = ['username', 'email', 'first_name', 'last_name']
    ordering_fields = ['date_joined', 'last_login', 'username']
    ordering = ['-date_joined']

    def get_queryset(self):
        """Support filtering by tenant via ?tenant=<id>."""
        qs = super().get_queryset()
        tenant_id = self.request.query_params.get('tenant')
        if tenant_id:
            qs = qs.filter(tenant_profile__tenant_id=tenant_id)
        return qs


class TenantViewSet(viewsets.ModelViewSet):
    """Admin tenant management."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminTenantSerializer
    queryset = Tenant.objects.all()
    filterset_fields = ['is_active']
    search_fields = ['name', 'slug']
    ordering_fields = ['created_at', 'name']
    ordering = ['-created_at']

    @action(detail=True, methods=['post'])
    def adjust_balance(self, request, pk=None):
        """Manually adjust tenant wallet balance.

        Dual-writes wallet_balance (CNY) and credits_balance (1 CNY = 10 credits)
        atomically under row lock, mirroring `tenants.wallet.add_balance` semantics.

        POST /api/admin/tenants/{id}/adjust_balance/
        Body: {"amount": "10.00", "description": "Manual top-up"}
        """
        amount = Decimal(request.data.get('amount', '0'))
        description = request.data.get('description', '') or f'Admin adjustment: {amount}'

        if amount == 0:
            raise BusinessError(4990005, params={"detail": "Amount must not be zero"})

        credits_delta = int(amount * 10)

        with db_transaction.atomic():
            tenant = Tenant.objects.select_for_update().get(pk=pk)
            tenant.wallet_balance += amount
            tenant.credits_balance += credits_delta
            tenant.save(update_fields=['wallet_balance', 'credits_balance', 'updated_at'])

            WalletTransaction.objects.create(
                tenant=tenant,
                transaction_type='adjustment',
                amount=amount,
                balance_after=tenant.wallet_balance,
                credits_amount=credits_delta,
                credits_balance_after=tenant.credits_balance,
                description=description,
                source='admin_api',
            )

        return Response({
            'wallet_balance': str(tenant.wallet_balance),
            'credits_balance': tenant.credits_balance,
            'amount_adjusted': str(amount),
        })

    @action(detail=True, methods=['get'])
    def summary(self, request, pk=None):
        """Tenant overview with aggregated stats.

        GET /api/admin/tenants/{id}/summary/
        """
        tenant = self.get_object()
        execution_count = ExecutionRound.objects.filter(
            tenant=tenant,
        ).count()
        total_cost = UsageRecord.objects.filter(
            project__tenant=tenant,
        ).aggregate(total=Sum('cost_usd'))['total'] or Decimal('0')

        return Response({
            'id': str(tenant.id),
            'name': tenant.name,
            'slug': tenant.slug,
            'tier': tenant.effective_tier,
            'is_active': tenant.is_active,
            'wallet_balance': str(tenant.wallet_balance),
            'overdraft_limit': str(tenant.overdraft_limit),
            'max_tokens_per_month': tenant.max_tokens_per_month,
            'max_projects': tenant.max_projects,
            'user_count': tenant.members.count(),
            'project_count': tenant.projects.count(),
            'execution_count': execution_count,
            'total_cost_usd': str(total_cost),
            'created_at': tenant.created_at.isoformat(),
        })

    @action(detail=True, methods=['get'])
    def cost_breakdown(self, request, pk=None):
        """Tenant cost breakdown by project and model.

        GET /api/admin/tenants/{id}/cost_breakdown/
        """
        tenant = self.get_object()

        by_project = list(
            UsageRecord.objects.filter(project__tenant=tenant)
            .values('project__name')
            .annotate(
                total_cost=Sum('cost_usd'),
                execution_count=Count('id'),
            )
            .order_by('-total_cost')[:20]
        )

        by_model = list(
            UsageRecord.objects.filter(project__tenant=tenant)
            .values('model_name')
            .annotate(
                total_tokens=Sum('total_tokens'),
                total_cost=Sum('cost_usd'),
            )
            .order_by('-total_cost')[:10]
        )

        return Response({
            'by_project': [
                {
                    'project_name': item['project__name'] or '(unknown)',
                    'total_cost': str(item['total_cost'] or 0),
                    'execution_count': item['execution_count'],
                }
                for item in by_project
            ],
            'by_model': [
                {
                    'model_name': item['model_name'] or '(unknown)',
                    'total_tokens': item['total_tokens'] or 0,
                    'total_cost': str(item['total_cost'] or 0),
                }
                for item in by_model
            ],
        })


class InvitationCodeViewSet(viewsets.ModelViewSet):
    """Admin invitation code management."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminInvitationCodeSerializer
    queryset = InvitationCode.objects.all()
    filterset_fields = ['is_active']
    search_fields = ['code']
    ordering = ['-created_at']


class SocialAccountViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin social account monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminSocialAccountSerializer
    queryset = SocialAccount.objects.select_related('user').all()
    filterset_fields = ['provider']
    search_fields = ['user__username', 'provider_uid']
    ordering = ['-created_at']


# ============ Project Center ============

class ProjectViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin project monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminProjectSerializer
    queryset = Project.objects.select_related('tenant').all()
    filterset_fields = ['status', 'phase', 'artifact_type', 'tenant']
    search_fields = ['name', 'description']
    ordering_fields = ['created_at', 'updated_at', 'total_cost']
    ordering = ['-created_at']

    @action(detail=True, methods=['get'])
    def summary(self, request, pk=None):
        """Project overview with aggregated stats.

        GET /api/admin/projects/{id}/summary/
        """
        project = self.get_object()
        execution_count = project.execution_rounds.count()
        conversation_count = project.conversations.count()
        requirement_count = Requirement.objects.filter(
            conversation__project=project,
        ).count()
        file_count = project.files.count()
        team_member_count = project.team_members.count()
        total_usage_cost = UsageRecord.objects.filter(
            project=project,
        ).aggregate(total=Sum('cost_usd'))['total'] or Decimal('0')

        return Response({
            'id': project.id,
            'name': project.name,
            'description': project.description,
            'status': project.status,
            'phase': project.phase,
            'artifact_type': project.artifact_type,
            'tenant_id': str(project.tenant_id) if project.tenant_id else None,
            'tenant_name': project.tenant.name if project.tenant else None,
            'member_count': project.member_count,
            'progress': project.progress,
            'total_cost': str(project.total_cost),
            'requirement_count': requirement_count,
            'file_count': file_count,
            'execution_count': execution_count,
            'conversation_count': conversation_count,
            'team_member_count': team_member_count,
            'total_usage_cost_usd': str(total_usage_cost),
            'created_at': project.created_at.isoformat(),
            'updated_at': project.updated_at.isoformat(),
        })


class ConversationViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin conversation monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminConversationSerializer
    queryset = Conversation.objects.select_related('project').all()
    filterset_fields = ['source_type', 'project']
    search_fields = ['title', 'first_user_message']
    ordering = ['-created_at']


class MessageViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin message monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminMessageSerializer
    queryset = Message.objects.all()
    filterset_fields = ['conversation', 'type']
    ordering = ['-created_at']


class RequirementViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin requirement monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminRequirementSerializer
    queryset = Requirement.objects.select_related('conversation').all()
    filterset_fields = ['type', 'status', 'conversation__project']
    search_fields = ['content', 'role']
    ordering = ['-created_at']


class FileViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin file monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminFileSerializer
    queryset = File.objects.select_related('project').all()
    filterset_fields = ['file_type', 'content_status', 'project']
    search_fields = ['name', 'description']
    ordering = ['-created_at']


class FolderViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin folder monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminFolderSerializer
    queryset = Folder.objects.select_related('project', 'parent').all()
    filterset_fields = ['project']
    search_fields = ['name']
    ordering = ['name']


class DesignSessionViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin design session monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminDesignSessionSerializer
    queryset = DesignSession.objects.select_related('project').all()
    filterset_fields = ['status', 'is_streaming', 'project']
    ordering = ['-created_at']


class TicketViewSet(viewsets.ModelViewSet):
    """Admin ticket management.

    Supports updating ticket status.
    """

    permission_classes = [IsAdminUser]
    serializer_class = AdminTicketSerializer
    queryset = Ticket.objects.select_related('user').all()
    filterset_fields = ['status']
    search_fields = ['description']
    ordering = ['-created_at']


class NotificationViewSet(viewsets.ModelViewSet):
    """Admin notification management.

    list:
        GET /api/admin/notifications/ - List all notifications.
    destroy:
        DELETE /api/admin/notifications/{id}/ - Delete a notification.

    Custom actions:
        POST /api/admin/notifications/send/ - Send to specific users.
        POST /api/admin/notifications/broadcast/ - Broadcast to all users.
    """

    permission_classes = [IsAdminUser]
    serializer_class = AdminNotificationSerializer
    queryset = Notification.objects.select_related('recipient').all()
    filterset_fields = ['notification_type', 'is_read', 'tenant']
    search_fields = ['title', 'content', 'recipient__username']
    ordering = ['-created_at']

    @action(detail=False, methods=['post'])
    def send(self, request):
        """Send notification to specific users.

        Args (POST body):
            notification_type, title, content, link, metadata, user_ids.
        """
        from api.services.notification_service import send_notification

        serializer = AdminSendNotificationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        user_ids = data.get('user_ids', [])
        if not user_ids:
            raise BusinessError(4990004, params={"field": "user_ids"})

        created = []
        for uid in user_ids:
            notif = send_notification(
                recipient_id=uid,
                title=data['title'],
                content=data.get('content', ''),
                notification_type=data.get('notification_type', 'system'),
                link=data.get('link', ''),
                metadata=data.get('metadata', {}),
                created_by_id=request.user.id,
            )
            created.append(str(notif.id))

        return Response({'created': len(created), 'ids': created})

    @action(detail=False, methods=['post'])
    def broadcast(self, request):
        """Broadcast notification to all users or tenant users.

        Args (POST body):
            notification_type, title, content, link, metadata.
            Optional: tenant_id (scope to a tenant).
        """
        from api.services.notification_service import broadcast_notification

        serializer = AdminSendNotificationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        tenant_id = str(data['tenant_id']) if data.get('tenant_id') else None

        count = broadcast_notification(
            title=data['title'],
            content=data.get('content', ''),
            notification_type=data.get('notification_type', 'announcement'),
            link=data.get('link', ''),
            metadata=data.get('metadata', {}),
            tenant_id=tenant_id,
            created_by_id=request.user.id,
        )

        return Response({'created': count})


# ============ Agent Center ============

class AgentViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin agent monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminAgentSerializer
    queryset = Agent.objects.select_related('tenant').all()
    filterset_fields = ['source_type']
    search_fields = ['name', 'agent_no', 'duty']
    ordering_fields = ['created_at', 'agent_no']
    ordering = ['agent_no']


class TeamMemberViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin team member monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminTeamMemberSerializer
    queryset = TeamMember.objects.select_related('project', 'agent').all()
    filterset_fields = ['status', 'project']
    search_fields = ['project__name', 'agent__name', 'role']
    ordering = ['-joined_at']


class TaskViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin task monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminTaskSerializer
    queryset = Task.objects.select_related('project', 'agent').all()
    filterset_fields = ['status', 'agent_type', 'project']
    search_fields = ['title', 'project__name']
    ordering = ['-created_at']


class AgentSelectionViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin agent selection decision monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminAgentSelectionDecisionSerializer
    queryset = AgentSelectionDecision.objects.all()
    filterset_fields = ['is_selected', 'execution_round']
    search_fields = ['agent_name']
    ordering = ['-created_at']


# ============ Execution Engine ============

class ExecutionRoundViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin execution monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminExecutionRoundSerializer
    queryset = ExecutionRound.objects.select_related(
        'project', 'tenant'
    ).all()
    filterset_fields = ['status', 'execution_phase', 'user_acceptance', 'project', 'tenant']
    search_fields = ['project__name']
    ordering_fields = ['created_at', 'total_cost_usd']
    ordering = ['-created_at']


class ExecutionArtifactViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin execution artifact monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminExecutionArtifactSerializer
    queryset = ExecutionArtifact.objects.select_related(
        'generated_by_agent'
    ).all()
    filterset_fields = ['artifact_type', 'execution_round']
    search_fields = ['file_path', 'file_name']
    ordering = ['-created_at']


class ExecutionLogViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin execution log monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminExecutionLogSerializer
    queryset = ExecutionLog.objects.select_related('agent').all()
    filterset_fields = ['level', 'execution_round']
    search_fields = ['message', 'source']
    ordering = ['-timestamp']


class ExecutionProgressViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin execution progress monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminExecutionProgressSerializer
    queryset = ExecutionProgress.objects.select_related('execution_round').all()
    ordering = ['-updated_at']


class PreviewSessionViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin preview session monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminPreviewSessionSerializer
    queryset = PreviewSession.objects.all()
    filterset_fields = ['status', 'preview_type', 'execution_round']
    ordering = ['-created_at']


# ============ Finance ============

class WalletTransactionViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin wallet transaction history (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminWalletTransactionSerializer
    queryset = WalletTransaction.objects.select_related(
        'tenant', 'execution_round'
    ).all()
    filterset_fields = ['transaction_type', 'tenant']
    search_fields = ['tenant__name', 'description']
    ordering = ['-created_at']


class PaymentOrderViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin payment order monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminPaymentOrderSerializer
    queryset = PaymentOrder.objects.select_related('tenant', 'user').all()
    filterset_fields = ['status', 'payment_method', 'tenant']
    search_fields = ['order_no', 'trade_no', 'tenant__name']
    ordering = ['-created_at']


class UsageRecordViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin usage record monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminUsageRecordSerializer
    queryset = UsageRecord.objects.select_related('project').all()
    filterset_fields = ['model_name', 'project']
    search_fields = ['agent_name', 'model_name']
    ordering = ['-timestamp']


# ============ Observability ============

class ExecutionRecordViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin execution record monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminExecutionRecordSerializer
    queryset = ExecutionRecord.objects.select_related('project').all()
    filterset_fields = ['status', 'project']
    search_fields = ['agent_name']
    ordering = ['-start_time']


class TimelineEventViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin timeline event monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminTimelineEventSerializer
    queryset = TimelineEvent.objects.all()
    filterset_fields = ['event_type']
    search_fields = ['message']
    ordering = ['-timestamp']


# ============ AI Assistant ============

class UserAssistantViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin user assistant monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminUserAssistantSerializer
    queryset = UserAssistant.objects.select_related('user').all()
    search_fields = ['user__username', 'name']
    ordering = ['-created_at']


class AssistantMemoryViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin assistant memory monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminAssistantMemoryEntrySerializer
    queryset = AssistantMemoryEntry.objects.all()
    filterset_fields = ['entry_type', 'role']
    ordering = ['-created_at']
