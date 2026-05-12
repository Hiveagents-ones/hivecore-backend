"""Tenant views."""

from drf_spectacular.utils import extend_schema, extend_schema_view, OpenApiParameter
from rest_framework import status
from rest_framework.generics import ListAPIView
from rest_framework.pagination import PageNumberPagination
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated

from core._exceptions import BusinessError
from .models import Tenant, TenantUser
from .serializers import TenantSerializer, TenantDetailSerializer


@extend_schema(tags=["租户"], summary="租户详情", description="获取当前租户的基本信息。管理员可获取详细信息（含 API Key、配额等），普通成员仅返回基础字段。")
class TenantDetailView(APIView):
    """Get current tenant details."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            raise BusinessError(4990006)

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


@extend_schema_view(
    get=extend_schema(tags=["租户"], summary="获取 API Key", description="获取当前租户的 API Key，仅管理员可操作。"),
    post=extend_schema(tags=["租户"], summary="重新生成 API Key", description="重新生成当前租户的 API Key，原 Key 立即失效，仅管理员可操作。"),
)
class APIKeyView(APIView):
    """Manage tenant API key."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        """Get current API key (admin only)."""
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            raise BusinessError(4990006)

        try:
            tenant_user = request.user.tenant_profile
            if not tenant_user.is_admin:
                raise BusinessError(4030003)
        except TenantUser.DoesNotExist:
            raise BusinessError(4030003)

        return Response({'api_key': tenant.api_key})

    def post(self, request):
        """Regenerate API key (admin only)."""
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            raise BusinessError(4990006)

        try:
            tenant_user = request.user.tenant_profile
            if not tenant_user.is_admin:
                raise BusinessError(4030003)
        except TenantUser.DoesNotExist:
            raise BusinessError(4030003)

        new_key = tenant.regenerate_api_key()
        return Response({'api_key': new_key})


@extend_schema(tags=["租户"], summary="配额用量", description="查询当前租户的套餐等级、积分余额、并发任务数、项目数、存储用量及功能权限等配额信息。")
class QuotaView(APIView):
    """Get tenant quota usage with tier info, credits, and feature flags."""

    def get_permissions(self):
        """Allow both JWT auth and API key auth."""
        from observability.views import IsAuthenticatedOrAPIKey
        return [IsAuthenticatedOrAPIKey()]

    def get(self, request):
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            raise BusinessError(4990006)

        from django.db.models import Sum, Count
        from .tier_config import get_effective_limits

        limits = get_effective_limits(tenant)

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

        return Response({
            'tier': tenant.effective_tier,
            'supporter_number': tenant.supporter_number,
            'is_supporter': tenant.is_supporter,
            'pro_expires_at': (
                tenant.pro_expires_at.isoformat()
                if tenant.pro_expires_at else None
            ),
            'max_expires_at': (
                tenant.max_expires_at.isoformat()
                if tenant.max_expires_at else None
            ),
            'credits_balance': tenant.credits_balance,
            'wallet_balance_cny': str(tenant.wallet_balance),
            # Overdraft-aware balance fields (P2-T1).
            # `has_balance` is the canonical "can start task?" gate that
            # mirrors :pyattr:`Tenant.has_balance`, so frontend stops
            # making its own (now-stale) "wallet > 0" judgement.
            'overdraft_limit': f"{tenant.overdraft_limit:.2f}",
            'available_balance_cny': f"{tenant.get_available_balance():.2f}",
            'has_balance': tenant.has_balance,
            'subscription_expires_at': (
                tenant.subscription_expires_at.isoformat()
                if tenant.subscription_expires_at else None
            ),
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
            'credits_per_month': limits.credits_per_month,
            # DEPRECATED: kept for backward compat; will be removed once
            # frontend migrates to credits_per_month.
            'monthly_credits': limits.credits_per_month,
            'support_response_hours': limits.support_response_hours,
        })


@extend_schema(
    tags=["租户"],
    summary="Supporter 计数",
    description="公开端点(无需鉴权),返回 supporter 当前已售份数与剩余份数。营销页 / Pricing 页用于展示库存与售罄状态。",
)
class SupporterStatsView(APIView):
    """Public stats for supporter membership.

    No authentication required - this is marketing data, safe to expose.
    """

    permission_classes = []
    authentication_classes = []

    SUPPORTER_LIMIT = 100

    def get(self, request):
        from .models import Tenant

        current = (Tenant.objects
                   .exclude(supporter_number__isnull=True)
                   .exclude(supporter_number='')
                   .count())
        remaining = max(0, self.SUPPORTER_LIMIT - current)
        return Response({
            'total_limit': self.SUPPORTER_LIMIT,
            'current_count': current,
            'remaining': remaining,
        })


@extend_schema(
    summary="租户文件列表",
    description=(
        "跨项目查看当前租户的所有文件。\n\n"
        "通过 `source` 参数切换数据来源：\n"
        "- `user_upload`（默认）：用户上传的文件\n"
        "- `execution`：Agent 交付的代码/文档\n"
        "- `design`：设计原型 EPGZ 文件\n\n"
        "支持按项目、文件类型、关键词筛选和排序。"
    ),
    tags=["租户 - 文件管理"],
    parameters=[
        OpenApiParameter(
            name="source", type=str, location="query",
            description="数据来源：user_upload（用户上传）、execution（交付文件）、design（设计文件）",
            enum=["user_upload", "execution", "design"],
        ),
        OpenApiParameter(
            name="project", type=int, location="query",
            description="按项目 ID 筛选",
        ),
        OpenApiParameter(
            name="file_type", type=str, location="query",
            description="按文件类型筛选（user_upload: document/image/video/…；execution: code/config/document/…）",
        ),
        OpenApiParameter(
            name="search", type=str, location="query",
            description="按文件名关键词搜索",
        ),
        OpenApiParameter(
            name="ordering", type=str, location="query",
            description="排序字段，如 -created_at、name、-size",
        ),
    ],
)
class TenantFileListView(ListAPIView):
    """跨项目查看当前租户的所有文件，支持按来源切换。"""

    permission_classes = [IsAuthenticated]

    def paginate_queryset(self, queryset):
        """Skip pagination when filtering by project (bounded result set)."""
        if self.request.query_params.get('project'):
            return None
        return super().paginate_queryset(queryset)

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
        from django.db.models import Q
        from api.models import File

        qs = File.objects.filter(
            Q(project__tenant=tenant) |
            Q(project__isnull=True, uploaded_by__tenant_profile__tenant=tenant)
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
        from django.db.models import Q
        from api.models import DesignSession

        qs = DesignSession.objects.filter(
            Q(epgz_s3_key__gt='') | Q(epgz_url__gt=''),
            tenant=tenant,
        ).select_related('project')

        project_id = self.request.query_params.get('project')
        if project_id:
            qs = qs.filter(project_id=project_id)

        search = self.request.query_params.get('search')
        if search:
            qs = qs.filter(project__name__icontains=search)

        qs = qs.order_by('-created_at')
        return qs


@extend_schema(
    summary="租户文件按项目分组统计",
    description=(
        "返回当前租户的文件按项目分组的统计信息。\n\n"
        "通过 `source` 参数选择数据来源（execution / design / user_upload）。\n"
        "返回每个项目的文件数量和总大小。"
    ),
    tags=["租户 - 文件管理"],
    parameters=[
        OpenApiParameter(
            name="source", type=str, location="query",
            description="数据来源",
            enum=["user_upload", "execution", "design"],
        ),
    ],
    responses={
        200: {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "project_id": {"type": "integer"},
                    "project_name": {"type": "string"},
                    "file_count": {"type": "integer"},
                    "total_size": {"type": "integer"},
                },
            },
        }
    },
)
class TenantFileProjectSummaryView(APIView):
    """按项目分组统计租户文件数量和大小。"""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        from django.db.models import Count, Sum

        tenant = getattr(request, 'tenant', None)
        if not tenant:
            return Response([], status=status.HTTP_200_OK)

        source = request.query_params.get('source', 'user_upload')

        if source == 'execution':
            from execution.models import ExecutionArtifact

            rows = (
                ExecutionArtifact.objects
                .filter(execution_round__tenant=tenant)
                .values(
                    'execution_round__project__id',
                    'execution_round__project__name',
                )
                .annotate(
                    file_count=Count('id'),
                    total_size=Sum('size_bytes'),
                )
                .order_by('-file_count')
            )
            result = [
                {
                    'project_id': r['execution_round__project__id'],
                    'project_name': r['execution_round__project__name'] or '未关联项目',
                    'file_count': r['file_count'],
                    'total_size': r['total_size'] or 0,
                }
                for r in rows
                if r['execution_round__project__id'] is not None
            ]
        elif source == 'design':
            from django.db.models import Q
            from api.models import DesignSession

            rows = (
                DesignSession.objects
                .filter(
                    Q(epgz_s3_key__gt='') | Q(epgz_url__gt=''),
                    tenant=tenant,
                )
                .values('project__id', 'project__name')
                .annotate(
                    file_count=Count('id'),
                    total_size=Sum('epgz_size'),
                )
                .order_by('-file_count')
            )
            result = [
                {
                    'project_id': r['project__id'],
                    'project_name': r['project__name'] or '未关联项目',
                    'file_count': r['file_count'],
                    'total_size': r['total_size'] or 0,
                }
                for r in rows
                if r['project__id'] is not None
            ]
        else:
            from api.models import File

            rows = (
                File.objects
                .filter(project__tenant=tenant)
                .values('project__id', 'project__name')
                .annotate(
                    file_count=Count('id'),
                    total_size=Sum('size'),
                )
                .order_by('-file_count')
            )
            result = [
                {
                    'project_id': r['project__id'],
                    'project_name': r['project__name'] or '未关联项目',
                    'file_count': r['file_count'],
                    'total_size': r['total_size'] or 0,
                }
                for r in rows
                if r['project__id'] is not None
            ]

        return Response(result)


@extend_schema(
    summary="租户存储概览",
    description=(
        "获取当前租户的存储使用情况。\n\n"
        "返回内容：\n"
        "- `quota`：用户上传配额用量（**仅用户上传计入配额**，交付文件不受限）\n"
        "  - `used_bytes`：已用字节数\n"
        "  - `limit_bytes`：套餐上限字节数\n"
        "  - `file_count`：文件数量\n"
        "  - `usage_percentage`：使用百分比\n"
        "- `file_size_limit_bytes`：当前套餐单文件大小上限\n"
        "- `breakdown`：按来源分类的存储明细\n"
        "  - `user_upload`：用户上传文件\n"
        "  - `execution`：Agent 交付文件（代码/文档/配置）\n"
        "  - `design`：设计文件（EPGZ + 生成图片）\n"
        "- `by_project`：按项目汇总（含上传 + 交付）"
    ),
    tags=["租户 - 文件管理"],
    responses={200: {
        "type": "object",
        "properties": {
            "quota": {
                "type": "object",
                "description": "用户上传配额（仅上传文件计入限额）",
                "properties": {
                    "used_bytes": {"type": "integer", "description": "已用字节数"},
                    "limit_bytes": {"type": "integer", "description": "套餐存储上限（字节）"},
                    "file_count": {"type": "integer", "description": "文件数量"},
                    "usage_percentage": {"type": "number", "description": "使用百分比"},
                },
            },
            "file_size_limit_bytes": {
                "type": "integer",
                "description": "当前套餐单文件大小上限（字节）",
            },
            "breakdown": {
                "type": "object",
                "description": "按来源分类的存储明细",
                "properties": {
                    "user_upload": {
                        "type": "object",
                        "description": "用户上传文件",
                        "properties": {
                            "bytes": {"type": "integer", "description": "总字节数"},
                            "count": {"type": "integer", "description": "文件数量"},
                        },
                    },
                    "execution": {
                        "type": "object",
                        "description": "Agent 交付文件",
                        "properties": {
                            "bytes": {"type": "integer", "description": "总字节数"},
                            "count": {"type": "integer", "description": "文件数量"},
                        },
                    },
                    "design": {
                        "type": "object",
                        "description": "设计文件（EPGZ + 生成图片）",
                        "properties": {
                            "bytes": {"type": "integer", "description": "总字节数"},
                            "count": {"type": "integer", "description": "设计会话数"},
                            "epgz_bytes": {"type": "integer", "description": "EPGZ 文件字节数"},
                            "image_bytes": {"type": "integer", "description": "生成图片字节数"},
                            "image_count": {"type": "integer", "description": "生成图片数量"},
                        },
                    },
                },
            },
            "by_project": {
                "type": "array",
                "description": "按项目汇总",
                "items": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "integer", "description": "项目 ID"},
                        "project_name": {"type": "string", "description": "项目名称"},
                        "upload_bytes": {"type": "integer", "description": "上传文件字节数"},
                        "upload_count": {"type": "integer", "description": "上传文件数量"},
                        "artifact_bytes": {"type": "integer", "description": "交付文件字节数"},
                        "artifact_count": {"type": "integer", "description": "交付文件数量"},
                    },
                },
            },
        },
    }},
)
class TenantStorageView(APIView):
    """获取当前租户的存储使用概览，含配额、来源分类和项目汇总。"""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            raise BusinessError(4990006)

        from django.db.models import Sum, Count, Q
        from api.models import File, DesignSession
        from execution.models import ExecutionArtifact
        from .tier_config import get_effective_limits

        limits = get_effective_limits(tenant)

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
            Q(epgz_s3_key__gt='') | Q(epgz_url__gt=''),
            tenant=tenant,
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
