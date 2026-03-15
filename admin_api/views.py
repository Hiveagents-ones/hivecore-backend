"""
Admin API views.

Cross-tenant admin endpoints. All views require is_staff=True.
"""

from decimal import Decimal

from django.contrib.auth.models import User
from django.db.models import Sum, Count, Q, F, Avg
from django.db.models.functions import TruncDate
from django.utils import timezone
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from collections import defaultdict
import datetime

from api.models import (
    Agent, Project, Conversation, Message, Requirement,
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
    AdminRequirementSerializer,
    AdminFileSerializer,
    AdminFolderSerializer,
    AdminDesignSessionSerializer,
    AdminTicketSerializer,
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
            return Response(
                {'error': '新密码至少需要6位'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = request.user
        if not user.check_password(old_password):
            return Response(
                {'error': '原密码不正确'},
                status=status.HTTP_400_BAD_REQUEST,
            )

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
    Returns counts + 7-day trends for users, executions, cost.
    """

    permission_classes = [IsAdminUser]

    def get(self, request):
        """Return dashboard statistics with trend data."""
        today = timezone.now().date()
        today_start = timezone.make_aware(
            timezone.datetime.combine(today, timezone.datetime.min.time())
        )
        seven_days_ago = today - datetime.timedelta(days=6)
        seven_start = timezone.make_aware(
            timezone.datetime.combine(seven_days_ago, timezone.datetime.min.time())
        )

        total_cost = UsageRecord.objects.aggregate(
            total=Sum('cost_usd')
        )['total'] or Decimal('0')
        cost_today = UsageRecord.objects.filter(
            timestamp__gte=today_start
        ).aggregate(total=Sum('cost_usd'))['total'] or Decimal('0')

        # Backward-compatible counts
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
        }

        # --- New: 7-day trends ---
        # User growth
        user_growth = (
            User.objects.filter(date_joined__date__gte=seven_days_ago)
            .annotate(date=TruncDate('date_joined'))
            .values('date')
            .annotate(count=Count('id'))
            .order_by('date')
        )
        # Execution trend
        exec_trend = (
            ExecutionRound.objects.filter(created_at__date__gte=seven_days_ago)
            .annotate(date=TruncDate('created_at'))
            .values('date')
            .annotate(count=Count('id'))
            .order_by('date')
        )
        # Cost trend
        cost_trend = (
            UsageRecord.objects.filter(timestamp__date__gte=seven_days_ago)
            .annotate(date=TruncDate('timestamp'))
            .values('date')
            .annotate(total=Sum('cost_usd'))
            .order_by('date')
        )

        # Fill 7-day series (ensure every day has a value)
        def _fill_series(qs, value_key='count'):
            lookup = {row['date']: row[value_key] for row in qs}
            return [
                {
                    'date': str(
                        seven_days_ago + datetime.timedelta(days=i)
                    ),
                    'value': float(
                        lookup.get(
                            seven_days_ago + datetime.timedelta(days=i),
                            0,
                        )
                    ),
                }
                for i in range(7)
            ]

        data['user_growth_7d'] = _fill_series(user_growth)
        data['execution_trend_7d'] = _fill_series(exec_trend)
        data['cost_trend_7d'] = _fill_series(cost_trend, 'total')

        # Active users (distinct users with recent login)
        from tenants.models import TenantUser
        week_start = timezone.make_aware(
            timezone.datetime.combine(
                today - datetime.timedelta(days=7),
                timezone.datetime.min.time(),
            )
        )
        data['active_users_today'] = (
            User.objects.filter(last_login__gte=today_start).count()
        )
        data['active_users_week'] = (
            User.objects.filter(last_login__gte=week_start).count()
        )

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


class UserDetailView(APIView):
    """Aggregated user detail for admin panel.

    GET /api/admin/users/<int:pk>/detail/
    """

    permission_classes = [IsAdminUser]

    def get(self, request, pk):
        """Return user with related projects, consumption, activity."""
        from tenants.models import TenantUser

        user = User.objects.select_related(
            'tenant_profile__tenant'
        ).get(pk=pk)
        tenant = None
        try:
            tenant = user.tenant_profile.tenant
        except (TenantUser.DoesNotExist, AttributeError):
            pass

        # Basic info
        result = {
            'id': user.id,
            'username': user.username,
            'email': user.email,
            'first_name': user.first_name,
            'last_name': user.last_name,
            'is_active': user.is_active,
            'is_staff': user.is_staff,
            'date_joined': user.date_joined,
            'last_login': user.last_login,
            'tenant': {
                'id': str(tenant.id),
                'name': tenant.name,
                'tier': tenant.tier,
                'wallet_balance': str(tenant.wallet_balance),
            } if tenant else None,
        }

        if tenant:
            # Related projects
            projects = Project.objects.filter(
                tenant=tenant
            ).order_by('-created_at')[:10]
            result['projects'] = [
                {
                    'id': p.id,
                    'name': p.name,
                    'status': p.status,
                    'phase': p.phase,
                    'created_at': p.created_at,
                }
                for p in projects
            ]

            # Consumption summary
            txn_agg = WalletTransaction.objects.filter(
                tenant=tenant
            ).aggregate(
                total_deposit=Sum('amount', filter=Q(amount__gt=0)),
                total_deduction=Sum('amount', filter=Q(amount__lt=0)),
            )
            result['consumption'] = {
                'wallet_balance': str(tenant.wallet_balance),
                'total_deposit': str(txn_agg['total_deposit'] or 0),
                'total_deduction': str(txn_agg['total_deduction'] or 0),
            }

            # Recent executions
            execs = ExecutionRound.objects.filter(
                project__tenant=tenant
            ).select_related('project').order_by('-created_at')[:5]
            result['recent_executions'] = [
                {
                    'id': str(e.id),
                    'project_name': e.project.name if e.project else None,
                    'status': e.status,
                    'total_cost_usd': str(e.total_cost_usd),
                    'created_at': e.created_at,
                }
                for e in execs
            ]

            # Recent conversations
            convos = Conversation.objects.filter(
                project__tenant=tenant
            ).order_by('-created_at')[:5]
            result['recent_conversations'] = [
                {
                    'id': c.id,
                    'title': c.title,
                    'created_at': c.created_at,
                }
                for c in convos
            ]
        else:
            result['projects'] = []
            result['consumption'] = None
            result['recent_executions'] = []
            result['recent_conversations'] = []

        # Ticket stats
        ticket_stats = (
            Ticket.objects.filter(user=user)
            .values('status')
            .annotate(count=Count('id'))
        )
        result['ticket_stats'] = {
            row['status']: row['count'] for row in ticket_stats
        }

        return Response(result)


class TenantViewSet(viewsets.ModelViewSet):
    """Admin tenant management."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminTenantSerializer
    queryset = Tenant.objects.all()
    filterset_fields = ['tier', 'is_active']
    search_fields = ['name', 'slug']
    ordering_fields = ['created_at', 'name']
    ordering = ['-created_at']

    @action(detail=True, methods=['post'])
    def adjust_balance(self, request, pk=None):
        """Manually adjust tenant wallet balance.

        POST /api/admin/tenants/{id}/adjust_balance/
        Body: {"amount": "10.00", "description": "Manual top-up"}
        """
        tenant = self.get_object()
        amount = Decimal(request.data.get('amount', '0'))
        description = request.data.get('description', '')

        if amount == 0:
            return Response(
                {'error': 'Amount must not be zero'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        tenant.wallet_balance += amount
        tenant.save(update_fields=['wallet_balance', 'updated_at'])

        WalletTransaction.objects.create(
            tenant=tenant,
            transaction_type='adjustment',
            amount=amount,
            balance_after=tenant.wallet_balance,
            description=description or f'Admin adjustment: {amount}',
            source='admin_api',
        )

        return Response({
            'wallet_balance': str(tenant.wallet_balance),
            'amount_adjusted': str(amount),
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
    filterset_fields = ['status', 'phase', 'artifact_type']
    search_fields = ['name', 'description']
    ordering_fields = ['created_at', 'updated_at', 'total_cost']
    ordering = ['-created_at']


class ProjectDetailView(APIView):
    """Aggregated project detail for admin panel.

    GET /api/admin/projects/<int:pk>/detail/
    """

    permission_classes = [IsAdminUser]

    def get(self, request, pk):
        """Return project with requirements, team, executions, cost."""
        project = Project.objects.select_related(
            'tenant', 'main_conversation'
        ).get(pk=pk)

        result = {
            'id': project.id,
            'name': project.name,
            'description': project.description,
            'status': project.status,
            'phase': project.phase,
            'artifact_type': project.artifact_type,
            'progress': project.progress,
            'total_cost': str(project.total_cost),
            'tenant': {
                'id': str(project.tenant.id),
                'name': project.tenant.name,
            } if project.tenant else None,
            'created_at': project.created_at,
            'updated_at': project.updated_at,
        }

        # Main conversation + requirements
        conv = project.main_conversation
        if conv:
            reqs = Requirement.objects.filter(
                conversation=conv
            ).order_by('created_at')
            result['main_conversation'] = {
                'id': conv.id,
                'title': conv.title,
            }
            result['requirements'] = [
                {
                    'id': r.id,
                    'content': r.content,
                    'type': r.type,
                    'status': r.status,
                    'role': r.role,
                    'delivery_standards_count': r.delivery_standards.count(),
                }
                for r in reqs
            ]
        else:
            result['main_conversation'] = None
            result['requirements'] = []

        # Team members
        members = TeamMember.objects.filter(
            project=project
        ).select_related('agent')
        result['team_members'] = [
            {
                'id': m.id,
                'agent_name': m.agent.name if m.agent else None,
                'agent_no': m.agent.agent_no if m.agent else None,
                'role': m.role,
                'status': m.status,
                'cost': str(m.cost) if m.cost else '0',
            }
            for m in members
        ]

        # Execution history
        rounds = ExecutionRound.objects.filter(
            project=project
        ).order_by('-created_at')
        result['execution_rounds'] = [
            {
                'id': str(er.id),
                'round_number': er.round_number,
                'status': er.status,
                'total_cost_usd': str(er.total_cost_usd),
                'total_tokens': er.total_tokens,
                'started_at': er.started_at,
                'completed_at': er.completed_at,
                'error_message': er.error_message,
            }
            for er in rounds
        ]

        # File / artifact stats
        result['file_count'] = File.objects.filter(project=project).count()
        result['artifact_count'] = ExecutionArtifact.objects.filter(
            execution_round__project=project
        ).count()

        # Cost breakdown by model
        cost_by_model = (
            UsageRecord.objects.filter(project=project)
            .values('model_name')
            .annotate(
                total_cost=Sum('cost_usd'),
                total_tokens=Sum('total_tokens'),
                call_count=Count('id'),
            )
            .order_by('-total_cost')
        )
        result['cost_by_model'] = [
            {
                'model_name': row['model_name'],
                'total_cost': str(row['total_cost']),
                'total_tokens': row['total_tokens'],
                'call_count': row['call_count'],
            }
            for row in cost_by_model
        ]

        return Response(result)


class ConversationViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin conversation monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminConversationSerializer
    queryset = Conversation.objects.select_related('project').all()
    filterset_fields = ['source_type']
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
    filterset_fields = ['type', 'status']
    search_fields = ['content', 'role']
    ordering = ['-created_at']


class FileViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin file monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminFileSerializer
    queryset = File.objects.select_related('project').all()
    filterset_fields = ['file_type', 'content_status']
    search_fields = ['name', 'description']
    ordering = ['-created_at']


class FolderViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin folder monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminFolderSerializer
    queryset = Folder.objects.select_related('project', 'parent').all()
    search_fields = ['name']
    ordering = ['name']


class DesignSessionViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin design session monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminDesignSessionSerializer
    queryset = DesignSession.objects.select_related('project').all()
    filterset_fields = ['status', 'is_streaming']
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
    filterset_fields = ['status']
    search_fields = ['project__name', 'agent__name', 'role']
    ordering = ['-joined_at']


class TaskViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin task monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminTaskSerializer
    queryset = Task.objects.select_related('project', 'agent').all()
    filterset_fields = ['status', 'agent_type']
    search_fields = ['title', 'project__name']
    ordering = ['-created_at']


class AgentSelectionViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin agent selection decision monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminAgentSelectionDecisionSerializer
    queryset = AgentSelectionDecision.objects.all()
    filterset_fields = ['is_selected']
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
    filterset_fields = ['status', 'execution_phase', 'user_acceptance']
    search_fields = ['project__name']
    ordering_fields = ['created_at', 'total_cost_usd']
    ordering = ['-created_at']


class ExecutionDetailView(APIView):
    """Aggregated execution detail for admin panel.

    GET /api/admin/executions/<uuid:pk>/detail/
    """

    permission_classes = [IsAdminUser]

    def get(self, request, pk):
        """Return execution with selections, logs, artifacts, progress."""
        er = ExecutionRound.objects.select_related(
            'project', 'tenant'
        ).get(pk=pk)

        result = {
            'id': str(er.id),
            'round_number': er.round_number,
            'status': er.status,
            'execution_phase': er.execution_phase,
            'started_at': er.started_at,
            'completed_at': er.completed_at,
            'total_tokens': er.total_tokens,
            'total_cost_usd': str(er.total_cost_usd),
            'total_llm_calls': er.total_llm_calls,
            'error_message': er.error_message,
            'summary': er.summary,
            'project_name': er.project.name if er.project else None,
            'tenant_name': er.tenant.name if er.tenant else None,
        }

        # Agent selection decisions
        selections = AgentSelectionDecision.objects.filter(
            execution_round=er
        ).order_by('selection_order')
        result['agent_selections'] = [
            {
                'id': s.id,
                'agent_name': s.agent_name,
                's_base_score': str(s.s_base_score) if s.s_base_score else None,
                'requirement_fit_score': (
                    str(s.requirement_fit_score)
                    if s.requirement_fit_score else None
                ),
                'total_score': (
                    str(s.total_score) if s.total_score else None
                ),
                'is_selected': s.is_selected,
                'role_assigned': s.role_assigned,
                'selection_order': s.selection_order,
            }
            for s in selections
        ]

        # Logs (latest 100)
        logs = ExecutionLog.objects.filter(
            execution_round=er
        ).select_related('agent').order_by('-timestamp')[:100]
        result['logs'] = [
            {
                'id': lg.id,
                'level': lg.level,
                'message': lg.message[:500] if lg.message else '',
                'agent_name': lg.agent.name if lg.agent else None,
                'source': lg.source,
                'timestamp': lg.timestamp,
            }
            for lg in logs
        ]

        # Artifacts
        artifacts = ExecutionArtifact.objects.filter(
            execution_round=er
        ).select_related('generated_by_agent')
        result['artifacts'] = [
            {
                'id': a.id,
                'artifact_type': a.artifact_type,
                'file_path': a.file_path,
                'file_name': a.file_name,
                'language': a.language,
                'size_bytes': a.size_bytes,
                'agent_name': (
                    a.generated_by_agent.name
                    if a.generated_by_agent else None
                ),
            }
            for a in artifacts
        ]

        # Progress (OneToOne)
        try:
            prog = er.progress
            result['progress'] = {
                'current_phase': prog.current_phase,
                'current_agent': prog.current_agent,
                'current_task': prog.current_task,
                'progress_percent': prog.progress_percent,
                'completed_tasks': prog.completed_tasks,
                'total_tasks': prog.total_tasks,
            }
        except ExecutionProgress.DoesNotExist:
            result['progress'] = None

        # Preview session (OneToOne)
        try:
            ps = er.preview_session
            result['preview_session'] = {
                'id': str(ps.id),
                'status': ps.status,
                'preview_type': ps.preview_type,
                'preview_url': (
                    ps.preview_url if hasattr(ps, 'preview_url') else None
                ),
            }
        except PreviewSession.DoesNotExist:
            result['preview_session'] = None

        return Response(result)


class ExecutionArtifactViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin execution artifact monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminExecutionArtifactSerializer
    queryset = ExecutionArtifact.objects.select_related(
        'generated_by_agent'
    ).all()
    filterset_fields = ['artifact_type']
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
    filterset_fields = ['status', 'preview_type']
    ordering = ['-created_at']


# ============ Operations ============

class OperationsOverviewView(APIView):
    """Operations overview for admin panel.

    GET /api/admin/operations/overview/
    """

    permission_classes = [IsAdminUser]

    def get(self, request):
        """Return running executions, recent failures, success rate trend."""
        today = timezone.now().date()
        seven_days_ago = today - datetime.timedelta(days=6)

        # Running executions
        running = ExecutionRound.objects.filter(
            status='running'
        ).select_related('project', 'tenant').order_by('-started_at')[:20]
        running_list = [
            {
                'id': str(e.id),
                'project_name': e.project.name if e.project else None,
                'tenant_name': e.tenant.name if e.tenant else None,
                'started_at': e.started_at,
                'execution_phase': e.execution_phase,
                'total_cost_usd': str(e.total_cost_usd),
            }
            for e in running
        ]

        # Recently failed
        failed = ExecutionRound.objects.filter(
            status='failed'
        ).select_related('project').order_by('-completed_at')[:10]
        failed_list = [
            {
                'id': str(e.id),
                'project_name': e.project.name if e.project else None,
                'error_message': (e.error_message or '')[:200],
                'completed_at': e.completed_at,
                'total_cost_usd': str(e.total_cost_usd),
            }
            for e in failed
        ]

        # Success rate trend (7 days)
        daily = (
            ExecutionRound.objects.filter(
                created_at__date__gte=seven_days_ago,
                status__in=['completed', 'failed'],
            )
            .annotate(date=TruncDate('created_at'))
            .values('date', 'status')
            .annotate(count=Count('id'))
            .order_by('date')
        )
        by_day = defaultdict(lambda: {'completed': 0, 'failed': 0})
        for row in daily:
            by_day[row['date']][row['status']] = row['count']

        success_trend = []
        for i in range(7):
            d = seven_days_ago + datetime.timedelta(days=i)
            stats = by_day.get(d, {'completed': 0, 'failed': 0})
            total = stats['completed'] + stats['failed']
            rate = (
                round(stats['completed'] / total * 100, 1)
                if total > 0 else 0
            )
            success_trend.append({
                'date': str(d),
                'success_rate': rate,
                'total': total,
                'completed': stats['completed'],
                'failed': stats['failed'],
            })

        return Response({
            'running_executions': running_list,
            'recent_failures': failed_list,
            'success_trend_7d': success_trend,
        })


# ============ Finance ============

class WalletTransactionViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin wallet transaction history (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminWalletTransactionSerializer
    queryset = WalletTransaction.objects.select_related(
        'tenant', 'execution_round'
    ).all()
    filterset_fields = ['transaction_type']
    search_fields = ['tenant__name', 'description']
    ordering = ['-created_at']


class PaymentOrderViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin payment order monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminPaymentOrderSerializer
    queryset = PaymentOrder.objects.select_related('tenant', 'user').all()
    filterset_fields = ['status', 'payment_method']
    search_fields = ['order_no', 'trade_no', 'tenant__name']
    ordering = ['-created_at']


class UsageRecordViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin usage record monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminUsageRecordSerializer
    queryset = UsageRecord.objects.select_related('project').all()
    filterset_fields = ['model_name']
    search_fields = ['agent_name', 'model_name']
    ordering = ['-timestamp']


class FinanceOverviewView(APIView):
    """Finance overview for admin panel.

    GET /api/admin/finance/overview/
    """

    permission_classes = [IsAdminUser]

    def get(self, request):
        """Return finance metrics: balance distribution, trends, top consumers."""
        today = timezone.now().date()
        thirty_days_ago = today - datetime.timedelta(days=29)

        # Balance distribution by tier
        balance_by_tier = (
            Tenant.objects.filter(is_active=True)
            .values('tier')
            .annotate(
                count=Count('id'),
                total_balance=Sum('wallet_balance'),
                avg_balance=Avg('wallet_balance'),
            )
            .order_by('tier')
        )
        tier_dist = [
            {
                'tier': row['tier'],
                'count': row['count'],
                'total_balance': str(row['total_balance'] or 0),
                'avg_balance': str(round(row['avg_balance'] or 0, 4)),
            }
            for row in balance_by_tier
        ]

        # Low balance warning
        low_balance = Tenant.objects.filter(
            is_active=True, wallet_balance__lt=Decimal('1.0')
        ).values(
            'id', 'name', 'tier', 'wallet_balance'
        ).order_by('wallet_balance')[:20]
        low_list = [
            {
                'id': str(t['id']),
                'name': t['name'],
                'tier': t['tier'],
                'wallet_balance': str(t['wallet_balance']),
            }
            for t in low_balance
        ]

        # 30-day charge/consumption trend
        txn_trend = (
            WalletTransaction.objects.filter(
                created_at__date__gte=thirty_days_ago
            )
            .annotate(date=TruncDate('created_at'))
            .values('date')
            .annotate(
                deposits=Sum('amount', filter=Q(amount__gt=0)),
                deductions=Sum('amount', filter=Q(amount__lt=0)),
            )
            .order_by('date')
        )
        txn_lookup = {row['date']: row for row in txn_trend}
        finance_trend = []
        for i in range(30):
            d = thirty_days_ago + datetime.timedelta(days=i)
            row = txn_lookup.get(d, {})
            finance_trend.append({
                'date': str(d),
                'deposits': str(row.get('deposits') or 0),
                'deductions': str(abs(row.get('deductions') or 0)),
            })

        # Cost by model
        cost_by_model = (
            UsageRecord.objects.values('model_name')
            .annotate(total_cost=Sum('cost_usd'), call_count=Count('id'))
            .order_by('-total_cost')[:10]
        )
        model_dist = [
            {
                'model_name': row['model_name'],
                'total_cost': str(row['total_cost']),
                'call_count': row['call_count'],
            }
            for row in cost_by_model
        ]

        # Top 10 high-consumption tenants
        top_tenants = (
            Tenant.objects.annotate(
                total_spend=Sum(
                    'wallet_transactions__amount',
                    filter=Q(wallet_transactions__amount__lt=0),
                )
            )
            .exclude(total_spend=None)
            .order_by('total_spend')[:10]
        )
        top_list = [
            {
                'id': str(t.id),
                'name': t.name,
                'tier': t.tier,
                'total_spend': str(abs(t.total_spend or 0)),
                'wallet_balance': str(t.wallet_balance),
            }
            for t in top_tenants
        ]

        return Response({
            'balance_by_tier': tier_dist,
            'low_balance_warnings': low_list,
            'finance_trend_30d': finance_trend,
            'cost_by_model': model_dist,
            'top_consumers': top_list,
        })


# ============ Observability ============

class ExecutionRecordViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin execution record monitoring (read-only)."""

    permission_classes = [IsAdminUser]
    serializer_class = AdminExecutionRecordSerializer
    queryset = ExecutionRecord.objects.select_related('project').all()
    filterset_fields = ['status']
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
