"""
Admin API views.

Cross-tenant admin endpoints. All views require is_staff=True.
"""

from decimal import Decimal

from django.contrib.auth.models import User
from django.db.models import Sum, Count, Q
from django.utils import timezone
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from api.models import Agent, Project
from tenants.models import Tenant, WalletTransaction
from execution.models import ExecutionRound
from observability.models import UsageRecord

from .permissions import IsAdminUser
from .serializers import (
    DashboardStatsSerializer,
    AdminUserSerializer,
    AdminTenantSerializer,
    AdminProjectSerializer,
    AdminAgentSerializer,
    AdminExecutionRoundSerializer,
    AdminWalletTransactionSerializer,
)


class AdminMeView(APIView):
    """Admin user profile check.

    GET /api/admin/me/
    Returns current user info with is_staff flag and must_change_password.
    Used by admin frontend to verify admin access after JWT login.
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
    Clears must_change_password flag after success.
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

        # Clear must_change_password flag
        try:
            profile = user.admin_profile
            profile.must_change_password = False
            profile.save(update_fields=['must_change_password'])
        except AdminUserProfile.DoesNotExist:
            pass

        return Response({'detail': '密码修改成功'})


class DashboardView(APIView):
    """Admin dashboard overview statistics.

    GET /api/admin/dashboard/
    Returns aggregated stats across all tenants.
    """

    permission_classes = [IsAdminUser]

    def get(self, request):
        """Return dashboard statistics."""
        today = timezone.now().date()
        today_start = timezone.make_aware(
            timezone.datetime.combine(today, timezone.datetime.min.time())
        )

        # Aggregate cost
        total_cost = UsageRecord.objects.aggregate(
            total=Sum('cost_usd')
        )['total'] or Decimal('0')
        cost_today = UsageRecord.objects.filter(
            timestamp__gte=today_start
        ).aggregate(total=Sum('cost_usd'))['total'] or Decimal('0')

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
            'total_cost_usd': total_cost,
            'cost_today_usd': cost_today,
        }

        serializer = DashboardStatsSerializer(data)
        return Response(serializer.data)


class UserViewSet(viewsets.ModelViewSet):
    """Admin user management.

    GET    /api/admin/users/          - List all users
    GET    /api/admin/users/{id}/     - User detail
    PATCH  /api/admin/users/{id}/     - Update user (toggle is_active, etc.)
    """

    permission_classes = [IsAdminUser]
    serializer_class = AdminUserSerializer
    queryset = User.objects.select_related('tenant_profile__tenant').all()
    filterset_fields = ['is_active', 'is_staff']
    search_fields = ['username', 'email', 'first_name', 'last_name']
    ordering_fields = ['date_joined', 'last_login', 'username']
    ordering = ['-date_joined']


class TenantViewSet(viewsets.ModelViewSet):
    """Admin tenant management.

    GET    /api/admin/tenants/           - List all tenants
    GET    /api/admin/tenants/{id}/      - Tenant detail
    PATCH  /api/admin/tenants/{id}/      - Update tenant (tier, quotas, etc.)
    """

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


class ProjectViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin project monitoring (read-only).

    GET  /api/admin/projects/          - List all projects
    GET  /api/admin/projects/{id}/     - Project detail
    """

    permission_classes = [IsAdminUser]
    serializer_class = AdminProjectSerializer
    queryset = Project.objects.select_related('tenant').all()
    filterset_fields = ['status', 'phase']
    search_fields = ['name', 'description']
    ordering_fields = ['created_at', 'updated_at', 'total_cost']
    ordering = ['-created_at']


class AgentViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin agent monitoring (read-only).

    GET  /api/admin/agents/          - List all agents
    GET  /api/admin/agents/{id}/     - Agent detail
    """

    permission_classes = [IsAdminUser]
    serializer_class = AdminAgentSerializer
    queryset = Agent.objects.select_related('tenant').all()
    filterset_fields = ['source_type']
    search_fields = ['name', 'agent_no', 'duty']
    ordering_fields = ['created_at', 'agent_no']
    ordering = ['agent_no']


class ExecutionRoundViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin execution monitoring (read-only).

    GET  /api/admin/executions/          - List all execution rounds
    GET  /api/admin/executions/{id}/     - Execution detail
    """

    permission_classes = [IsAdminUser]
    serializer_class = AdminExecutionRoundSerializer
    queryset = ExecutionRound.objects.select_related(
        'project', 'tenant'
    ).all()
    filterset_fields = ['status']
    search_fields = ['project__name']
    ordering_fields = ['created_at', 'total_cost_usd']
    ordering = ['-created_at']


class WalletTransactionViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin wallet transaction history (read-only).

    GET  /api/admin/wallets/          - List all wallet transactions
    """

    permission_classes = [IsAdminUser]
    serializer_class = AdminWalletTransactionSerializer
    queryset = WalletTransaction.objects.select_related('tenant').all()
    filterset_fields = ['transaction_type']
    ordering = ['-created_at']
