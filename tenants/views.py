"""Tenant views."""

from rest_framework import status
from rest_framework.generics import ListAPIView
from rest_framework.pagination import PageNumberPagination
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


class TenantFileListView(ListAPIView):
    """List files across projects for current tenant.

    Switch data source via ``?source=`` query parameter:
    - ``user_upload`` (default): user-uploaded files (File model)
    - ``execution``: agent-generated delivery artifacts (ExecutionArtifact)
    - ``design``: design session EPGZ files (DesignSession)

    Common filters: ``project``, ``search``, ``ordering``.
    """

    permission_classes = [IsAuthenticated]

    # ---- serializer dispatch ----

    def get_serializer_class(self):
        source = self.request.query_params.get('source', 'user_upload')
        if source == 'execution':
            from api.serializers import ExecutionArtifactFileSerializer
            return ExecutionArtifactFileSerializer
        elif source == 'design':
            from api.serializers import DesignSessionFileSerializer
            return DesignSessionFileSerializer
        else:
            from api.serializers import TenantFileSerializer
            return TenantFileSerializer

    # ---- queryset dispatch ----

    def get_queryset(self):
        source = self.request.query_params.get('source', 'user_upload')
        tenant = getattr(self.request, 'tenant', None)
        if not tenant:
            from api.models import File
            return File.objects.none()

        if source == 'execution':
            return self._qs_execution(tenant)
        elif source == 'design':
            return self._qs_design(tenant)
        else:
            return self._qs_user_upload(tenant)

    def _qs_user_upload(self, tenant):
        from api.models import File

        qs = File.objects.filter(
            project__tenant=tenant,
        ).select_related('project', 'folder', 'uploaded_by')

        project_id = self.request.query_params.get('project')
        if project_id:
            qs = qs.filter(project_id=project_id)

        file_type = self.request.query_params.get('file_type')
        if file_type:
            qs = qs.filter(file_type=file_type)

        search = self.request.query_params.get('search')
        if search:
            qs = qs.filter(name__icontains=search)

        ordering = self.request.query_params.get('ordering', '-created_at')
        allowed = {
            'name', '-name', 'size', '-size',
            'created_at', '-created_at', 'updated_at', '-updated_at',
        }
        qs = qs.order_by(ordering if ordering in allowed else '-created_at')
        return qs

    def _qs_execution(self, tenant):
        from execution.models import ExecutionArtifact

        qs = ExecutionArtifact.objects.filter(
            execution_round__tenant=tenant,
        ).select_related(
            'execution_round__project', 'generated_by_agent',
        )

        project_id = self.request.query_params.get('project')
        if project_id:
            qs = qs.filter(execution_round__project_id=project_id)

        artifact_type = self.request.query_params.get('file_type')
        if artifact_type:
            qs = qs.filter(artifact_type=artifact_type)

        search = self.request.query_params.get('search')
        if search:
            qs = qs.filter(file_name__icontains=search)

        ordering = self.request.query_params.get('ordering', '-created_at')
        allowed = {
            'file_name', '-file_name', 'size_bytes', '-size_bytes',
            'created_at', '-created_at',
        }
        qs = qs.order_by(ordering if ordering in allowed else '-created_at')
        return qs

    def _qs_design(self, tenant):
        from api.models import DesignSession

        qs = DesignSession.objects.filter(
            tenant=tenant,
            epgz_s3_key__gt='',  # only sessions that have an EPGZ file
        ).select_related('project')

        project_id = self.request.query_params.get('project')
        if project_id:
            qs = qs.filter(project_id=project_id)

        search = self.request.query_params.get('search')
        if search:
            qs = qs.filter(project__name__icontains=search)

        qs = qs.order_by('-created_at')
        return qs


class TenantStorageView(APIView):
    """Tenant storage overview.

    Returns:
    - ``quota``: user-upload usage vs tier limit (only uploads count toward limit)
    - ``breakdown``: storage usage split by source (user_upload, execution, design)
    - ``by_project``: per-project totals across all sources
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            return Response(
                {'error': 'No tenant found'},
                status=status.HTTP_404_NOT_FOUND,
            )

        from django.db.models import Sum, Count
        from api.models import File, DesignSession
        from execution.models import ExecutionArtifact
        from .tier_config import get_tier_limits

        limits = get_tier_limits(tenant.tier)

        # ── User uploads (File) — the ONLY source that counts toward quota ──
        upload_qs = File.objects.filter(project__tenant=tenant)
        upload_stats = upload_qs.aggregate(
            used_bytes=Sum('size'), file_count=Count('id'),
        )
        upload_bytes = upload_stats['used_bytes'] or 0
        upload_count = upload_stats['file_count'] or 0

        # ── Execution artifacts ──
        artifact_qs = ExecutionArtifact.objects.filter(
            execution_round__tenant=tenant,
        )
        artifact_stats = artifact_qs.aggregate(
            used_bytes=Sum('size_bytes'), file_count=Count('id'),
        )
        artifact_bytes = artifact_stats['used_bytes'] or 0
        artifact_count = artifact_stats['file_count'] or 0

        # ── Design files (EPGZ + element images) ──
        design_qs = DesignSession.objects.filter(
            tenant=tenant, epgz_s3_key__gt='',
        )
        design_stats = design_qs.aggregate(
            epgz_bytes=Sum('epgz_size'), session_count=Count('id'),
        )
        epgz_bytes = design_stats['epgz_bytes'] or 0
        design_count = design_stats['session_count'] or 0

        # Sum imageSize from current_state JSON (in Python — not many rows)
        design_image_bytes = 0
        design_image_count = 0
        for session in design_qs.only('current_state'):
            elements = (session.current_state or {}).get('elements', {})
            for el in elements.values():
                if el.get('imageUrl'):
                    design_image_count += 1
                    design_image_bytes += el.get('imageSize', 0)

        design_total_bytes = epgz_bytes + design_image_bytes

        # ── Per-project breakdown (all sources combined) ──
        # User uploads by project
        upload_by_proj = {
            r['project__id']: {
                'project_id': r['project__id'],
                'project_name': r['project__name'],
                'upload_bytes': r['bytes'] or 0,
                'upload_count': r['cnt'],
            }
            for r in upload_qs
            .values('project__id', 'project__name')
            .annotate(bytes=Sum('size'), cnt=Count('id'))
        }

        # Artifacts by project
        for r in (
            artifact_qs
            .values('execution_round__project_id', 'execution_round__project__name')
            .annotate(bytes=Sum('size_bytes'), cnt=Count('id'))
        ):
            pid = r['execution_round__project_id']
            entry = upload_by_proj.setdefault(pid, {
                'project_id': pid,
                'project_name': r['execution_round__project__name'],
                'upload_bytes': 0, 'upload_count': 0,
            })
            entry['artifact_bytes'] = r['bytes'] or 0
            entry['artifact_count'] = r['cnt']

        by_project = sorted(
            upload_by_proj.values(),
            key=lambda x: (
                x.get('upload_bytes', 0)
                + x.get('artifact_bytes', 0)
            ),
            reverse=True,
        )

        limit_bytes = limits.max_storage_bytes
        return Response({
            'quota': {
                'used_bytes': upload_bytes,
                'limit_bytes': limit_bytes,
                'file_count': upload_count,
                'usage_percentage': round(
                    upload_bytes / limit_bytes * 100, 2,
                ) if limit_bytes > 0 else 0,
            },
            'file_size_limit_bytes': limits.max_file_size_bytes,
            'breakdown': {
                'user_upload': {
                    'bytes': upload_bytes,
                    'count': upload_count,
                },
                'execution': {
                    'bytes': artifact_bytes,
                    'count': artifact_count,
                },
                'design': {
                    'bytes': design_total_bytes,
                    'count': design_count,
                    'epgz_bytes': epgz_bytes,
                    'image_bytes': design_image_bytes,
                    'image_count': design_image_count,
                },
            },
            'by_project': by_project,
        })
