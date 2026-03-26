"""Tenant views."""

from rest_framework import status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated

from .models import Tenant, TenantUser
from .serializers import TenantSerializer, TenantDetailSerializer


class TenantDetailView(APIView):
    """Get current tenant details."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            return Response(
                {'error': 'No tenant associated with this user'},
                status=status.HTTP_404_NOT_FOUND
            )

        # Check if user is admin
        try:
            tenant_user = request.user.tenant_profile
            is_admin = tenant_user.is_admin
        except TenantUser.DoesNotExist:
            is_admin = False

        if is_admin:
            serializer = TenantDetailSerializer(tenant)
        else:
            serializer = TenantSerializer(tenant)

        return Response(serializer.data)


class APIKeyView(APIView):
    """Manage tenant API key."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        """Get current API key (admin only)."""
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            return Response(
                {'error': 'No tenant found'},
                status=status.HTTP_404_NOT_FOUND
            )

        try:
            tenant_user = request.user.tenant_profile
            if not tenant_user.is_admin:
                return Response(
                    {'error': 'Admin access required'},
                    status=status.HTTP_403_FORBIDDEN
                )
        except TenantUser.DoesNotExist:
            return Response(
                {'error': 'User not associated with tenant'},
                status=status.HTTP_403_FORBIDDEN
            )

        return Response({'api_key': tenant.api_key})

    def post(self, request):
        """Regenerate API key (admin only)."""
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            return Response(
                {'error': 'No tenant found'},
                status=status.HTTP_404_NOT_FOUND
            )

        try:
            tenant_user = request.user.tenant_profile
            if not tenant_user.is_admin:
                return Response(
                    {'error': 'Admin access required'},
                    status=status.HTTP_403_FORBIDDEN
                )
        except TenantUser.DoesNotExist:
            return Response(
                {'error': 'User not associated with tenant'},
                status=status.HTTP_403_FORBIDDEN
            )

        new_key = tenant.regenerate_api_key()
        return Response({'api_key': new_key})


class QuotaView(APIView):
    """Get tenant quota usage with tier info, credits, and feature flags."""

    def get_permissions(self):
        """Allow both JWT auth and API key auth."""
        from observability.views import IsAuthenticatedOrAPIKey
        return [IsAuthenticatedOrAPIKey()]

    def get(self, request):
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            return Response(
                {'error': 'No tenant found'},
                status=status.HTTP_404_NOT_FOUND
            )

        from django.db.models import Sum, Count
        from .tier_config import get_tier_limits

        limits = get_tier_limits(tenant.tier)

        # Running execution rounds
        from execution.models import ExecutionRound
        running_tasks = ExecutionRound.objects.filter(
            tenant=tenant,
            status__in=['pending', 'running'],
        ).count()

        # Project count
        from api.models import Project
        project_count = Project.objects.filter(tenant=tenant).count()

        # Storage usage
        from api.models import File
        storage_stats = File.objects.filter(
            project__tenant=tenant,
        ).aggregate(
            total_size=Sum('size'),
            file_count=Count('id'),
        )
        used_bytes = storage_stats['total_size'] or 0

        subscription_expires_at = (
            tenant.subscription_expires_at.isoformat()
            if tenant.subscription_expires_at else None
        )

        return Response({
            'tier': tenant.tier,
            'credits_balance': tenant.credits_balance,
            'wallet_balance_cny': str(tenant.wallet_balance),
            'subscription_expires_at': subscription_expires_at,
            'concurrent_tasks': {
                'running': running_tasks,
                'limit': limits.max_concurrent_tasks,
            },
            'projects': {
                'used': project_count,
                'limit': limits.max_projects,
            },
            'storage': {
                'used_bytes': used_bytes,
                'limit_bytes': limits.max_storage_bytes,
                'file_count': storage_stats['file_count'] or 0,
            },
            'file_size_limit_bytes': limits.max_file_size_bytes,
            'features': {
                'video_generation': limits.has_video_generation,
                'music_generation': limits.has_music_generation,
                'private_projects': limits.has_private_projects,
                'export': limits.has_export,
                'api_access': limits.has_api_access,
                'priority_queue': limits.has_priority_queue,
                'usage_analytics': limits.has_usage_analytics,
                'supporter_badge': limits.has_supporter_badge,
                'early_access': limits.has_early_access,
                'direct_feedback': limits.has_direct_feedback,
                'supporter_wall': limits.has_supporter_wall,
            },
            'monthly_credits': limits.monthly_credits,
            'support_response_hours': limits.support_response_hours,
        })
