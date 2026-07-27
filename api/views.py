"""
HiveCore API Views

ViewSets and API views for the HiveCore system.
"""

import json
import logging

from drf_spectacular.utils import extend_schema, extend_schema_view
import django_filters.rest_framework
from rest_framework import filters, permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.views import APIView


class LargeListPagination(PageNumberPagination):
    """Pagination that respects ``page_size`` query param (default 100, cap 500).

    Used by list endpoints whose rows can exceed the global DRF default of 20
    (e.g. AgentTaskItem when fix_round emits many adversarial plan-critique
    board rows alongside the user-visible tasks).
    """

    page_size = 100
    page_size_query_param = "page_size"
    max_page_size = 500

logger = logging.getLogger(__name__)

from core._exceptions import BusinessError
from tenants.mixins import TenantQuerySetMixin, ProjectTenantQuerySetMixin

from .models import (
    Agent,
    AgentCollaboration,
    AgentTaskItem,
    AgentThinking,
    AssistantMemoryEntry,
    Conversation,
    DeliveryStandard,
    DesignSession,
    File,
    Folder,
    Message,
    MessageAttachment,
    Notification,
    Project,
    ProjectDecision,
    ProjectFileRegistry,
    Requirement,
    Task,
    TeamMember,
    Ticket,
    UserAssistant,
)
from .serializers import (
    AgentCollaborationSerializer,
    AgentDetailPanelSerializer,
    AgentListSerializer,
    AgentSerializer,
    AgentTaskItemSerializer,
    AgentThinkingSerializer,
    AssistantMemoryEntrySerializer,
    AssistantMemoryListSerializer,
    ChatRequestSerializer,
    ChatResponseSerializer,
    ConversationListSerializer,
    ConversationSerializer,
    DeliveryStandardSerializer,
    DesignOperationSerializer,
    DesignSessionCreateSerializer,
    DesignSessionListSerializer,
    DesignSessionSerializer,
    FileSerializer,
    FileTreeSerializer,
    FolderListSerializer,
    FolderSerializer,
    MessageSerializer,
    MessageWithAttachmentsSerializer,
    ProjectDecisionCreateSerializer,
    ProjectDecisionListSerializer,
    ProjectDecisionSerializer,
    ProjectFileRegistrySerializer,
    ProjectListSerializer,
    ProjectSerializer,
    ProjectStatsSerializer,
    RequirementCreateSerializer,
    RequirementSerializer,
    TaskSerializer,
    TeamMemberSerializer,
    TicketCreateSerializer,
    TicketSerializer,
    NotificationSerializer,
    UserAssistantSerializer,
    UserAssistantUpdateSerializer,
)


@extend_schema_view(
    list=extend_schema(summary="Agent 列表", tags=["Agent 管理"]),
    retrieve=extend_schema(summary="Agent 详情", tags=["Agent 管理"]),
    create=extend_schema(summary="创建 Agent", tags=["Agent 管理"]),
    update=extend_schema(summary="更新 Agent", tags=["Agent 管理"]),
    partial_update=extend_schema(summary="部分更新 Agent", tags=["Agent 管理"]),
    destroy=extend_schema(summary="删除 Agent", tags=["Agent 管理"]),
)
class AgentViewSet(viewsets.ModelViewSet):
    """ViewSet for Agent CRUD operations."""

    queryset = Agent.objects.all()

    def get_serializer_class(self):
        if self.action == "list":
            return AgentListSerializer
        return AgentSerializer


@extend_schema_view(
    list=extend_schema(summary="项目列表", tags=["项目"]),
    retrieve=extend_schema(summary="项目详情", tags=["项目"]),
    create=extend_schema(summary="创建项目", tags=["项目"]),
    update=extend_schema(summary="更新项目", tags=["项目"]),
    partial_update=extend_schema(
        summary="部分更新项目", tags=["项目"]
    ),
    destroy=extend_schema(summary="删除项目", tags=["项目"]),
)
class ProjectViewSet(TenantQuerySetMixin, viewsets.ModelViewSet):
    """ViewSet for Project CRUD operations.

    Tenant-isolated: Users can only access projects belonging to their tenant.
    """

    queryset = Project.objects.all()

    def _copy_conversation_decisions(self, project):
        """Copy artifact_type, project_name, and deliverables from main conversation."""
        import logging

        conv = project.main_conversation
        if not conv or not conv.completeness_assessment:
            return
        assessment = conv.completeness_assessment
        update_fields = []

        artifact_type = assessment.get('artifact_type')
        if artifact_type and artifact_type in {'web', 'document', 'code', 'design'}:
            if not project.artifact_type:
                project.artifact_type = artifact_type
                update_fields.append('artifact_type')

        deployment_topology = assessment.get('deployment_topology')
        if deployment_topology and deployment_topology in {'static', 'server', 'multi_service'}:
            if not project.deployment_topology:
                project.deployment_topology = deployment_topology
                update_fields.append('deployment_topology')

        project_name = assessment.get('project_name')
        if project_name and (project.name.startswith('项目 ') or project.name.startswith('设计项目 ') or not project.name):
            project.name = project_name
            update_fields.append('name')

        deliverables = assessment.get('deliverables')
        if deliverables and not project.deliverables:
            project.deliverables = deliverables
            update_fields.append('deliverables')

        if update_fields:
            project.save(update_fields=update_fields)
            logging.getLogger(__name__).info(
                f"Project {project.id} copied from conversation: "
                f"artifact_type={artifact_type}, name={project_name}, "
                f"deliverables={len(deliverables) if deliverables else 0}"
            )

    def create(self, request, *args, **kwargs):
        """Create a project, but return 409 + existing_project_id if the
        target conversation is already bound to a project.

        Background: ``Project.main_conversation`` is a OneToOneField. The
        SPA used to keep POSTing /projects/ for the same conversation when
        a user reopened a 6h-old chat link, hitting a 400 ValidationError
        on the unique constraint with no fallback signal. We now detect
        the conflict up-front and return 409 with the existing project
        id, so the frontend can navigate to the bound project instead of
        retrying the create.
        """
        main_conv_id = request.data.get('main_conversation')
        if main_conv_id:
            existing = Project.objects.filter(main_conversation_id=main_conv_id).first()
            if existing is not None:
                tenant_qs = self.get_queryset().filter(pk=existing.pk)
                # Only echo back the existing id if the caller may access
                # that project under their tenant. Cross-tenant conflicts
                # are still rejected without leaking the bound project.
                if tenant_qs.exists():
                    serializer = self.get_serializer(existing)
                    return Response(
                        {
                            'detail': 'Conversation already bound to a project.',
                            'existing_project_id': existing.id,
                            'project': serializer.data,
                        },
                        status=status.HTTP_409_CONFLICT,
                    )
                return Response(
                    {'detail': 'Conversation already bound to a project.'},
                    status=status.HTTP_409_CONFLICT,
                )
        return super().create(request, *args, **kwargs)

    def perform_create(self, serializer):
        """Create project with tenant, enforce limits, and copy AA decisions."""
        tenant = getattr(self.request, 'tenant', None)
        if tenant:
            from tenants.guards import check_project_limit
            from tenants.tier_config import get_effective_limits

            can, msg = check_project_limit(tenant)
            if not can:
                from rest_framework.exceptions import PermissionDenied
                raise PermissionDenied(msg)

            # Private project gate
            if serializer.validated_data.get('is_private', False):
                limits = get_effective_limits(tenant)
                if not limits.has_private_projects:
                    from rest_framework.exceptions import PermissionDenied
                    raise PermissionDenied(
                        "Private projects require Pro tier or above."
                    )

        super().perform_create(serializer)
        project = serializer.instance

        # 兜底:每个 Project 必须挂一个 Conversation,否则侧边栏(以
        # Conversation 为锚)不可见,与 OverviewHistory(以 Project 为锚)出现
        # 项目数量不一致。任何路径(StartProjectNot、社区克隆、外部 POST)
        # 没传 main_conversation 时,这里自动建一个空 Conversation 双向绑定。
        if project.main_conversation_id is None:
            from api.models import Conversation
            conv = Conversation.objects.create(
                project=project,
                title=project.name,
                created_by=self.request.user if self.request.user.is_authenticated else None,
            )
            project.main_conversation = conv
            project.save(update_fields=["main_conversation", "updated_at"])

        self._copy_conversation_decisions(project)

    def perform_update(self, serializer):
        """Update project and copy AA decisions if main_conversation just set."""
        super().perform_update(serializer)
        project = serializer.instance
        if 'main_conversation' in serializer.validated_data:
            self._copy_conversation_decisions(project)

    def get_serializer_class(self):
        if self.action == "list":
            return ProjectListSerializer
        return ProjectSerializer

    @extend_schema(
        summary="项目统计",
        description="获取指定项目的统计信息，包含成员数、运行时长、消耗积分等。",
        tags=["项目"],
        responses={200: ProjectStatsSerializer},
    )
    @action(detail=True, methods=["get"])
    def stats(self, request, pk=None):
        """Get statistics for a specific project."""
        from django.db.models import Sum
        from execution.models import ExecutionProgress

        project = self.get_object()
        tasks = list(project.tasks.all())
        total_progress = sum(task.progress for task in tasks)
        total_progress_max = sum(task.progress_total for task in tasks) or 100
        latest_round = None

        if not tasks:
            latest_round = project.execution_rounds.order_by('-created_at').first()
            if latest_round:
                try:
                    progress = latest_round.progress
                except ExecutionProgress.DoesNotExist:
                    progress = None

                if progress:
                    total_progress = progress.progress_percent or 0
                    total_progress_max = 100

        run_time = project.run_time
        if not run_time:
            if latest_round is None:
                latest_round = project.execution_rounds.order_by('-created_at').first()
            if latest_round and latest_round.duration_seconds:
                duration_seconds = int(latest_round.duration_seconds)
                hours = duration_seconds // 3600
                minutes = (duration_seconds % 3600) // 60
                seconds = duration_seconds % 60
                run_time = f"{hours}h{minutes}m{seconds}s"

        # 从 UsageRecord 聚合 token 和 cost 数据（通过 observability 推送的实际使用数据）
        usage_stats = project.usage_records.aggregate(
            total_tokens=Sum('total_tokens'),
            total_cost=Sum('cost_usd'),
        )
        credits_usage = usage_stats.get('total_tokens') or project.credits_usage or 0
        total_cost = usage_stats.get('total_cost') or project.total_cost or 0

        stats = {
            "member_count": project.team_members.count(),
            "run_time": run_time or "0h",
            "credits_usage": credits_usage,
            "total_cost": float(total_cost),
            "progress": total_progress,
            "progress_total": total_progress_max,
        }
        serializer = ProjectStatsSerializer(stats)
        return Response(serializer.data)

    @extend_schema(
        summary="项目任务列表",
        description="获取指定项目下的所有任务。",
        tags=["项目"],
        responses={200: TaskSerializer(many=True)},
    )
    @action(detail=True, methods=["get"])
    def tasks(self, request, pk=None):
        """Get all tasks for a specific project."""
        project = self.get_object()
        tasks = project.tasks.all()
        serializer = TaskSerializer(tasks, many=True)
        return Response(serializer.data)

    @extend_schema(
        summary="项目团队成员列表",
        description="获取指定项目的所有团队成员，若尚无成员则自动初始化。",
        tags=["项目"],
        responses={200: TeamMemberSerializer(many=True)},
    )
    @action(detail=True, methods=["get"])
    def team(self, request, pk=None):
        """Get all team members for a specific project.

        Returns an empty list when the project has no TeamMembers — the
        caller should send the project through the team-estimator +
        ``confirm_team`` flow to seed members. Auto-seeding from
        ``Agent.objects.all()[:6]`` used to live here but it was an
        unscoped fallback that pulled the first 6 rows across all
        tenants, so staging projects ended up with 5/6 agents owned by
        other tenants (see proj#134 audit). The persona-as-subagent
        direction makes per-project Agent rows obsolete entirely; until
        that migration lands, an empty round-table page is still better
        than cross-tenant leakage.
        """
        project = self.get_object()
        members = project.team_members.all()
        serializer = TeamMemberSerializer(members, many=True)
        return Response(serializer.data)

    @extend_schema(
        summary="初始化项目团队(已弃用)",
        description=(
            "历史接口。从 Agent 表自动 seed 团队的逻辑会跨 tenant 拉数据,"
            "已撤回(详见 proj#134 审计)。请改走 team-estimator + "
            "confirm_team 流程。空团队会返回 200 + 空列表;已有团队照旧。"
        ),
        tags=["项目"],
        deprecated=True,
        responses={200: TeamMemberSerializer(many=True)},
    )
    @action(detail=True, methods=["post"])
    def init_team(self, request, pk=None):
        """Deprecated no-op.

        Returns the project's current TeamMembers (possibly empty) without
        seeding anything. Auto-seed from ``Agent.objects.all()[:6]`` was
        removed because it pulled cross-tenant rows; persona-as-subagent
        will replace per-project Agent instances entirely.
        """
        project = self.get_object()
        members = project.team_members.all()
        serializer = TeamMemberSerializer(members, many=True)
        return Response({
            "message": (
                "init_team is deprecated; use the team-estimator + "
                "confirm_team flow. Returning current team as-is."
            ),
            "members": serializer.data,
        })

    @extend_schema(
        summary="确认团队",
        description="""
        基于 chat-stream 阶段产出的 Project.team_plan 确认团队。

        该接口将:
        1. 读取 Project.team_plan 中的角色(每条含 name / brief / assigned_requirement_ids)
        2. 为每个角色创建一条 Agent + TeamMember 记录
        3. team_plan 为空时退化为单个"通用工程师"承接所有需求

        请求体(可选):
        {
            "conversation_id": "<uuid>"
        }
        """,
        tags=["项目"],
        responses={200: TeamMemberSerializer(many=True)},
    )
    @action(detail=True, methods=["post"], url_path="confirm-team")
    def confirm_team(self, request, pk=None):
        """Confirm team based on Project.team_plan estimated during chat-stream.

        Reads roles from ``Project.team_plan`` (populated by the in-stream
        team_estimator). Empty plans and plans that do not cover every active
        requirement in the current conversation are re-estimated inline.
        Falls back to a single "通用工程师" role owning all requirements when
        the estimator fails.

        Body:
            {"conversation_id": "<uuid>"}  # optional; used to maintain
                                            # Conversation <-> Project link

        Returns:
            ``[TeamMemberSerializer.data]`` with HTTP 200.

        Note:
            Does NOT write ``project.phase`` or ``project.member_count``.
            Phase is set to "working" immediately after by
            ``execute_project_a2a`` (``orchestration/tasks.py:665``);
            ``member_count`` is a ``SerializerMethodField`` that
            recomputes from ``team_members.count()`` on every read
            (``api/serializers.py:263``), so the DB column doesn't
            need refresh here.
        """
        import uuid
        from django.db import transaction
        # Lazy import: execution.views.* lazy-imports api.models, so a
        # top-level import here would cycle; function-scope is safe.
        from execution.views import _infer_template_from_name
        from api.team_estimator import _requirement_is_covered_by_plan

        project = self.get_object()
        conversation_id = request.data.get("conversation_id")
        tenant = getattr(request, 'tenant', None)

        # Balance gate: block team confirmation for insufficient-balance tenants
        # so they get the PricingModal at button-click instead of getting stuck
        # in phase=working/status=draft after the execute call later rejects.
        # Mirrors execution/views.py:503-515.
        if tenant:
            from tenants.guards import check_credits_balance
            can, _ = check_credits_balance(tenant)
            if not can:
                raise BusinessError(
                    4050003,
                    params={"balance": str(tenant.credits_balance)},
                )

        roles = project.team_plan or []
        # Detect old-schema entries (had `role` / `library_agent` etc.); treat
        # as empty so we go through the fallback path on legacy projects.
        roles = [r for r in roles if isinstance(r, dict) and r.get("name")]

        # A non-empty team_plan may still belong to an earlier requirement
        # snapshot.  This happens when the launch request reaches
        # confirm-team before the asynchronous chat estimator persists the
        # plan for the latest requirement batch.  Always compare the plan to
        # the current main-conversation rows before accepting it.
        target_conversation_id = project.main_conversation_id
        if (
            target_conversation_id is None
            and conversation_id
            and project.conversations.filter(id=conversation_id).exists()
        ):
            target_conversation_id = conversation_id

        req_qs = Requirement.objects.filter(
            status=Requirement.RequirementStatus.ACTIVE,
        )
        if target_conversation_id is not None:
            req_qs = req_qs.filter(
                conversation_id=target_conversation_id,
            )
        else:
            req_qs = req_qs.filter(
                conversation__in=project.conversations.all(),
            )

        req_objs = list(req_qs.values('id', 'content', 'role'))
        estimator_input = [
            {
                'id': str(r['id']),
                'content': r['content'],
                'role': r['role'] or '',
            }
            for r in req_objs if r['content']
        ]
        stale_requirement_ids = sorted(
            requirement['id']
            for requirement in estimator_input
            if not _requirement_is_covered_by_plan(requirement, roles)
        )
        stale_team_plan = bool(stale_requirement_ids)
        if stale_team_plan:
            logger.warning(
                "[confirm_team] stale team_plan for project %s: "
                "missing or role-incompatible requirement ids %s; "
                "re-estimating",
                project.id,
                stale_requirement_ids,
            )
            roles = []

        if not roles:
            # team_plan is empty/stale — either chat_stream never finished
            # (e.g. user submitted requirements via `extract_requirements`
            # API instead of chat-stream), the asynchronous estimator has not
            # persisted the latest batch yet, or estimation failed. Run the
            # LLM estimator inline so multi-agent projects do not silently
            # degrade to a stale single-role plan.
            #
            # CRITICAL: the reverse-FK accessor for Conversation -> Project
            # is `conversations` (plural), NOT `conversation_set`. Requirement
            # has no `requirement_id` field; use `id` (DB PK).
            if estimator_input:
                try:
                    from api.team_estimator import (
                        _fixup_coverage,
                        estimate_team,
                    )
                    estimate = estimate_team(estimator_input)
                    inline_roles = estimate.get('roles', []) or []
                except Exception as exc:
                    logger.warning(
                        "[confirm_team] inline estimate_team failed: %s",
                        exc,
                    )
                    inline_roles = []
                inline_roles = [
                    r for r in inline_roles
                    if isinstance(r, dict) and r.get("name")
                ]
                if inline_roles:
                    roles, fixed_ids = _fixup_coverage(
                        inline_roles,
                        estimator_input,
                    )
                    if fixed_ids:
                        logger.warning(
                            "[confirm_team] inline estimate missed "
                            "requirements %s; coverage repaired",
                            fixed_ids,
                        )
                    # Persist so a later /confirm_team retry doesn't re-call
                    # the LLM and so downstream readers (e.g. WorkSpace
                    # team-plan display) see the same shape.
                    project.team_plan = roles
                    project.save(update_fields=['team_plan', 'updated_at'])

            if not roles:
                # estimator gave nothing — keep the historical single-agent
                # safety net so confirm_team still succeeds.
                all_req_ids = [str(r['id']) for r in req_objs]
                roles = [{
                    "name": "通用工程师",
                    "brief": "负责完成所有需求",
                    "assigned_requirement_ids": all_req_ids,
                }]
                if stale_team_plan:
                    project.team_plan = roles
                    project.save(update_fields=['team_plan', 'updated_at'])

        # Enforce the tier quota (``max_agents_per_project`` was declared
        # in tier_config but never checked anywhere). Excess roles are
        # trimmed and their requirements re-attached to the kept roles so
        # coverage survives the clamp.
        _max_agents = None
        _tenant = getattr(request, 'tenant', None)
        if _tenant is not None:
            try:
                from tenants.tier_config import get_effective_limits

                _max_agents = get_effective_limits(
                    _tenant,
                ).max_agents_per_project
            except Exception:
                _max_agents = None
        if _max_agents and len(roles) > _max_agents:
            kept, dropped = roles[:_max_agents], roles[_max_agents:]
            for i, extra in enumerate(dropped):
                sink = kept[i % len(kept)]
                sink.setdefault("assigned_requirement_ids", []).extend(
                    extra.get("assigned_requirement_ids") or [],
                )
            logger.warning(
                "[confirm_team] tier quota clamp: %d roles > "
                "max_agents_per_project=%d, trimmed to %d "
                "(dropped: %s)",
                len(roles), _max_agents, len(kept),
                [d.get("name") for d in dropped],
            )
            roles = kept

        team_members = []

        with transaction.atomic():
            project.team_members.all().delete()

            for idx, role in enumerate(roles):
                agent_no = f"Agent-{project.id}-{idx + 1}-{uuid.uuid4().hex[:6]}"
                runtime_id = f"metaso_{uuid.uuid4().hex[:8]}"
                role_name = role["name"]
                role_brief = role.get("brief", "")
                assigned_req_ids = role.get("assigned_requirement_ids", [])

                # P-G 装配阶段 2: pull top1 persona from team_estimator's
                # per-role candidates. Empty when role lacks candidates
                # (legacy team_plan rows pre-dating this feature) or when
                # candidates list is empty.
                candidates = role.get("persona_candidates") or []
                role_persona = (
                    (candidates[0].get("persona_id") or "")
                    if candidates and isinstance(candidates[0], dict)
                    else ""
                )

                # Phase 5: no per-project Agent row. All runtime data
                # (agent_no / agent_name / duty / template /
                # runtime_agent_id / source_type / knowledge_collection /
                # tags / domains / profile_json) lives on TeamMember
                # directly. The agent FK stays NULL — production round
                # paths (observability / orchestration / agent_sync /
                # consensus) were migrated in Phase 1-4 to read off the
                # flat fields. Admin/CLI paths that still take an Agent
                # param (agent_loader.load_agent / agent_embedding /
                # hive_toolkit) get None for new projects; Phase 6 will
                # migrate their signatures.
                template = _infer_template_from_name(role_name)
                tm = TeamMember.objects.create(
                    project=project,
                    agent=None,
                    role=role_name,
                    persona=role_persona,
                    status=TeamMember.MemberStatus.AWAIT,
                    agent_no=agent_no,
                    agent_name=role_name,
                    duty=role_brief,
                    template=template,
                    runtime_agent_id=runtime_id,
                    source_type="metaso",
                    knowledge_collection=runtime_id.replace("-", "_"),
                    knowledge_initialized=False,
                    tags=[],
                    domains=[],
                    profile_json={
                        "tags": [],
                        "domains": [],
                        "system_prompt": "",
                        "search_query": "",
                        "assigned_requirements": assigned_req_ids,
                        "priority": "medium",
                        "mcp_configs": [],
                        "skills_search_queries": [],
                        "skill_ids": [],
                    },
                )
                team_members.append(tm)

            if conversation_id and not project.main_conversation_id:
                try:
                    conv = Conversation.objects.get(id=conversation_id)
                    project.main_conversation = conv
                    project.save(update_fields=['main_conversation', 'updated_at'])
                except Conversation.DoesNotExist:
                    pass

        return Response(
            TeamMemberSerializer(team_members, many=True).data,
            status=status.HTTP_200_OK,
        )


@extend_schema_view(
    list=extend_schema(summary="对话列表", tags=["对话"]),
    retrieve=extend_schema(summary="对话详情", tags=["对话"]),
    create=extend_schema(summary="创建对话", tags=["对话"]),
    update=extend_schema(summary="更新对话", tags=["对话"]),
    partial_update=extend_schema(
        summary="部分更新对话", tags=["对话"]
    ),
    destroy=extend_schema(summary="删除对话", tags=["对话"]),
)
class ConversationViewSet(ProjectTenantQuerySetMixin, viewsets.ModelViewSet):
    """ViewSet for Conversation CRUD operations.

    Tenant-isolated through project relationship.
    When project is NULL, conversations are isolated per user via created_by.
    """

    queryset = Conversation.objects.all()
    filterset_fields = ["project", "source_type"]

    def get_serializer_class(self):
        if self.action == "list":
            return ConversationListSerializer
        return ConversationSerializer

    def get_queryset(self):
        """Filter conversations: tenant-scoped via project, user-scoped when project is NULL."""
        from django.db.models import Q

        qs = super().get_queryset()
        user = self.request.user
        if user.is_authenticated:
            qs = qs.filter(
                Q(project__isnull=False) | Q(created_by=user),
            )
        return qs

    def perform_create(self, serializer):
        """Create conversation, set created_by and project's main_conversation if not already set."""
        conversation = serializer.save(
            created_by=self.request.user if self.request.user.is_authenticated else None,
        )
        project = conversation.project
        if project and not project.main_conversation_id:
            project.main_conversation = conversation
            project.save(update_fields=['main_conversation'])

    @extend_schema(
        summary="切换对话置顶状态",
        tags=["对话"],
        responses={200: ConversationListSerializer},
    )
    @action(detail=True, methods=["post"], url_path="toggle-pin")
    def toggle_pin(self, request, pk=None):
        """Toggle pin status of a conversation."""
        from django.utils import timezone

        conversation = self.get_object()
        conversation.is_pinned = not conversation.is_pinned
        conversation.pinned_at = timezone.now() if conversation.is_pinned else None
        conversation.save(update_fields=["is_pinned", "pinned_at"])
        serializer = ConversationListSerializer(conversation)
        return Response(serializer.data)

    @extend_schema(
        summary="按来源类型查询对话",
        description="获取指定来源类型的第一条对话。",
        tags=["对话"],
        responses={200: ConversationSerializer},
    )
    @action(detail=False, methods=["get"], url_path="by-source-type/(?P<source_type>[^/.]+)")
    def by_source_type(self, request, source_type=None):
        """Get the first conversation with the specified source type."""
        conversation = self.queryset.filter(source_type=source_type).first()
        if not conversation:
            from core._exceptions import BusinessError
            raise BusinessError(4990003)  # SYS: resource not found
        serializer = ConversationSerializer(conversation)
        return Response(serializer.data)

    @extend_schema(
        summary="向对话添加消息",
        description="向指定对话中新增一条消息。",
        tags=["对话"],
        request=MessageSerializer,
        responses={201: MessageSerializer},
    )
    @action(detail=True, methods=["post"])
    def add_message(self, request, pk=None):
        """Add a new message to the conversation."""
        conversation = self.get_object()
        serializer = MessageSerializer(data=request.data)
        if serializer.is_valid():
            serializer.save(conversation=conversation)
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @extend_schema(
        summary="向对话添加需求",
        description="向指定对话中新增一条需求。",
        tags=["对话"],
        request=RequirementCreateSerializer,
        responses={201: RequirementSerializer},
    )
    @action(detail=True, methods=["post"])
    def add_requirement(self, request, pk=None):
        """Add a new requirement to the conversation."""
        conversation = self.get_object()
        serializer = RequirementCreateSerializer(data=request.data)
        if serializer.is_valid():
            requirement = serializer.save(conversation=conversation)
            return Response(
                RequirementSerializer(requirement).data, status=status.HTTP_201_CREATED
            )
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @extend_schema(
        summary="与 AA 助手对话",
        description="""
        向 AA 助手发送消息并获取回复。

        AA 将会：
        1. 处理用户消息
        2. 生成智能回复
        3. 从对话中提取需求和交付标准
        4. 自动更新需求列表

        每次调用将创建：
        - 一条用户消息（type='user'）
        - 一条助手消息（type='assistant'）
        - 可选的新需求及交付标准
        """,
        tags=["对话"],
        request=ChatRequestSerializer,
        responses={201: ChatResponseSerializer},
    )
    @action(detail=True, methods=["post"])
    def chat(self, request, pk=None):
        """Chat with AA assistant and update requirements.

        This endpoint:
        1. Saves the user message with optional file attachments
        2. Calls the AA to generate a response with file context
        3. Extracts requirements from the conversation
        4. Creates/updates requirement records
        5. Returns the response with updated requirements
        6. Saves messages to user's AA memory (DBAAMemoryStore)
        """
        from .chat_service import get_chat_service, FileAttachment as ServiceFileAttachment
        from .services import DBAAMemoryStore

        conversation = self.get_object()

        # Initialize AA memory store for the current user
        user_id = str(request.user.id)
        session_id = f"conv_{conversation.id}"
        project_id = conversation.project_id if hasattr(conversation, 'project_id') else None
        memory_store = DBAAMemoryStore(session_id=session_id, project_id=project_id)

        # Validate request
        serializer = ChatRequestSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        user_content = serializer.validated_data['content']
        file_ids = serializer.validated_data.get('file_ids', [])

        # Get conversation history with tool_use data for proper API message reconstruction
        history = [
            {
                'type': msg.type,
                'content': msg.content,
                'tool_use_id': msg.tool_use_id,
                'tool_use_input': msg.tool_use_input,
            }
            for msg in conversation.messages.order_by('created_at')
        ]

        # Create user message
        user_message = Message.objects.create(
            conversation=conversation,
            type='user',
            content=user_content,
        )

        # Save user message to AA memory
        try:
            memory_store.append(user_id, 'user', user_content)
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(f"Failed to save user message to AA memory: {e}")

        # Process file attachments
        attachments = []
        if file_ids:
            files = File.objects.filter(id__in=file_ids)
            for file in files:
                # If extraction is still processing, wait briefly
                if file.content_status == "processing":
                    import time
                    for _ in range(6):  # wait up to 6s
                        time.sleep(1)
                        file.refresh_from_db(fields=["content_status", "extracted_text", "content_summary"])
                        if file.content_status != "processing":
                            break

                # If still not ready (uploaded but task not started), extract synchronously
                if file.content_status in ("uploaded", "processing"):
                    try:
                        from api.tasks.file_processing import extract_file_content
                        extract_file_content.apply(args=[file.id])
                        file.refresh_from_db()
                    except Exception as e:
                        import logging
                        logging.getLogger(__name__).warning(
                            f"Sync file extraction failed for {file.id}: {e}"
                        )

                # Populate attachment from File's extracted content
                text_content = file.extracted_text or ""
                summary = file.content_summary or ""

                attachment = MessageAttachment.objects.create(
                    message=user_message,
                    file=file,
                    filename=file.name,
                    file_type=file.file_type,
                    text_content=text_content,
                    summary=summary,
                )
                from api.tasks.chat_tasks import (
                    bind_attachment_file_to_project,
                )
                bind_attachment_file_to_project(file, conversation)

                # Create service attachment for LLM context
                attachments.append(ServiceFileAttachment(
                    id=file.id,
                    filename=file.name,
                    file_type=file.file_type,
                    content=text_content or None,
                    summary=summary or None,
                ))

        # Load AA memory from previous conversations for context
        aa_memory_context = None
        try:
            aa_memory_context = memory_store.get_memory_for_context(
                user_id,
                session_limit=10,
                exclude_session_id=session_id,
            )
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(f"Failed to load AA memory context: {e}")

        # Get existing requirements for this conversation (include ID for incremental updates)
        existing_requirements = []
        for req in conversation.requirements.prefetch_related('delivery_standards').all():
            existing_requirements.append({
                'id': req.id,
                'content': req.content,
                'type': req.type,
                'delivery_standards': [ds.content for ds in req.delivery_standards.all()],
            })

        # Call AA chat service with attachments, memory context, and existing requirements
        chat_service = get_chat_service()
        try:
            chat_response = chat_service.chat_sync(
                history,
                user_content,
                attachments=attachments if attachments else None,
                aa_memory_context=aa_memory_context if aa_memory_context else None,
                existing_requirements=existing_requirements if existing_requirements else None,
            )
        except Exception as e:
            # Rollback user message on error
            user_message.delete()
            raise BusinessError(5070003) from e

        # Create assistant message
        assistant_message = Message.objects.create(
            conversation=conversation,
            type='assistant',
            content=chat_response.content,
        )

        # Save assistant message to AA memory
        try:
            memory_store.append(user_id, 'assistant', chat_response.content)
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(f"Failed to save assistant message to AA memory: {e}")

        # Process extracted requirements - action-based incremental ops
        requirements_created = []
        requirements_updated = []
        requirements_deleted = []

        if chat_response.requirements:
            for extracted in chat_response.requirements:
                action = getattr(extracted, 'action', 'create')

                if action == 'delete':
                    if extracted.id:
                        try:
                            req = Requirement.objects.get(id=extracted.id, conversation=conversation)
                            req.status = 'cancelled'
                            req.save(update_fields=['status'])
                            requirements_deleted.append(req)
                        except Requirement.DoesNotExist:
                            pass
                    continue

                if not extracted.content:
                    continue

                if action == 'update' and extracted.id:
                    try:
                        requirement = Requirement.objects.get(id=extracted.id, conversation=conversation)
                        requirement.content = extracted.content
                        requirement.type = extracted.type
                        requirement.save()
                        requirement.delivery_standards.all().delete()
                        for idx, ds_content in enumerate(extracted.delivery_standards):
                            DeliveryStandard.objects.create(
                                requirement=requirement,
                                content=ds_content,
                                order=idx,
                            )
                        requirements_updated.append(requirement)
                    except Requirement.DoesNotExist:
                        # ID invalid, fall through to create
                        action = 'create'

                if action == 'create':
                    # Dedup: skip if identical active requirement already exists
                    existing = Requirement.objects.filter(
                        conversation=conversation,
                        content=extracted.content,
                        status='active',
                    ).first()
                    if existing:
                        requirements_updated.append(existing)
                    else:
                        requirement = Requirement.objects.create(
                            conversation=conversation,
                            content=extracted.content,
                            type=extracted.type,
                        )
                        for idx, ds_content in enumerate(extracted.delivery_standards):
                            DeliveryStandard.objects.create(
                                requirement=requirement,
                                content=ds_content,
                                order=idx,
                            )
                        requirements_created.append(requirement)

        # Ensure main_conversation is set on the project
        if conversation.project and not conversation.project.main_conversation_id:
            conversation.project.main_conversation = conversation
            conversation.project.save(update_fields=['main_conversation'])

        # Update project name if AI generated one, or fallback to conversation title
        project_name = chat_response.project_name
        if conversation.project:
            current_name = conversation.project.name
            is_placeholder = (
                current_name.startswith('项目 ')
                or current_name.startswith('设计项目 ')
                or not current_name
            )
            if is_placeholder:
                # Prefer AI-generated name, fallback to conversation title
                new_name = project_name or (
                    conversation.title[:50] if conversation.title else None
                )
                if new_name:
                    conversation.project.name = new_name
                    conversation.project.save(update_fields=['name'])
                    import logging
                    logging.getLogger(__name__).info(f"Updated project name to: {new_name}")

        # Update artifact_type if AA classified it
        if chat_response.artifact_type and conversation.project:
            valid_types = {'web', 'document', 'code', 'design'}
            if chat_response.artifact_type in valid_types:
                conversation.project.artifact_type = chat_response.artifact_type
                conversation.project.save(update_fields=['artifact_type', 'updated_at'])
                import logging
                logging.getLogger(__name__).info(f"Updated project artifact_type to: {chat_response.artifact_type}")

        # Update deployment_topology if AA classified it
        if chat_response.deployment_topology and conversation.project:
            valid_topologies = {'static', 'server', 'multi_service'}
            if chat_response.deployment_topology in valid_topologies:
                conversation.project.deployment_topology = chat_response.deployment_topology
                conversation.project.save(update_fields=['deployment_topology', 'updated_at'])
                import logging
                logging.getLogger(__name__).info(f"Updated project deployment_topology to: {chat_response.deployment_topology}")

        # Save deliverables and other decisions to completeness_assessment
        deliverables = chat_response.deliverables
        assessment = conversation.completeness_assessment or {}
        if chat_response.artifact_type:
            assessment['artifact_type'] = chat_response.artifact_type
        if chat_response.deployment_topology:
            assessment['deployment_topology'] = chat_response.deployment_topology
        if project_name:
            assessment['project_name'] = project_name
        if deliverables:
            assessment['deliverables'] = deliverables
        if assessment:
            conversation.completeness_assessment = assessment
            conversation.save(update_fields=['completeness_assessment', 'updated_at'])

        # Build response with attachments
        response_data = {
            'user_message': MessageWithAttachmentsSerializer(user_message).data,
            'assistant_message': MessageSerializer(assistant_message).data,
            'requirements_created': RequirementSerializer(requirements_created, many=True).data,
            'requirements_updated': RequirementSerializer(requirements_updated, many=True).data,
            'project_name': project_name,  # AI-generated project name
            'deliverables': deliverables,
        }

        return Response(response_data, status=status.HTTP_201_CREATED)

    @extend_schema(
        summary="流式对话",
        description="""
        异步启动与 AA 助手的流式对话。

        接口校验请求、持久化用户消息，并派发 Celery 任务通过 Centrifugo 推送事件流。

        立即返回 JSON，包含：
        - stream_id：用于订阅 Centrifugo 频道的标识
        - user_message：已持久化的用户消息
        - channel：实时更新的 Centrifugo 频道名称
        """,
        tags=["对话"],
        request=ChatRequestSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"], url_path="chat-stream")
    def chat_stream(self, request, pk=None):
        """Dispatch chat to Celery task; return stream coordinates."""
        import logging
        import uuid

        from .services import DBAAMemoryStore
        from .tasks.chat_tasks import chat_stream_task

        conversation = self.get_object()

        # Balance precheck for first chat-stream of a conversation:
        # downstream chat_stream_task auto-creates a Project for unbound
        # conversations, which is the credit-spending action. Bound
        # conversations (already linked to a project) are not checked,
        # consistent with the "execution costs, chat free" model.
        if conversation.project_id is None:
            from tenants.guards import check_credits_balance
            tenant = getattr(request, 'tenant', None)
            if tenant is not None:
                can, _ = check_credits_balance(tenant)
                if not can:
                    raise BusinessError(
                        4050003,
                        params={"balance": str(tenant.credits_balance)},
                    )

        # Validate request
        serializer = ChatRequestSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        user_content = serializer.validated_data['content']
        file_ids = serializer.validated_data.get('file_ids', [])
        stream_id = serializer.validated_data.get('stream_id', '') or str(uuid.uuid4())
        selected_elements = serializer.validated_data.get('selected_elements', [])

        user_id = str(request.user.id)

        # Create user message synchronously so client gets the ID immediately
        user_message = Message.objects.create(
            conversation=conversation,
            type='user',
            content=user_content,
        )

        # Save user message to AA memory
        session_id = f"conv_{conversation.id}"
        project_id = conversation.project_id if hasattr(conversation, 'project_id') else None
        memory_store = DBAAMemoryStore(session_id=session_id, project_id=project_id)
        try:
            memory_store.append(user_id, 'user', user_content)
        except Exception as e:
            logging.getLogger(__name__).warning(f"Failed to save user message to AA memory: {e}")

        # Resolve tenant_id for potential design project auto-creation
        tenant = getattr(request, 'tenant', None)
        tenant_id = str(tenant.id) if tenant else None

        # Create the project synchronously here — before dispatching the Celery
        # task — so the HTTP response can return project_id immediately. The
        # frontend then navigates to the project shell without waiting on the
        # task to spin up or on a realtime project_attached event (which can be
        # published before the browser finishes subscribing and get missed).
        # MUST run after the balance precheck above (which keys off
        # conversation.project_id is None) so first-chat credit checks still
        # fire. The downstream task's own _ensure_project_and_notify is then an
        # idempotent no-op. pub is a no-op: the response carries project_id, so
        # no realtime project_attached is needed on this path.
        from .tasks.chat_tasks import _ensure_project_and_notify
        project = _ensure_project_and_notify(
            conversation, tenant_id, lambda _event, _data: None,
        )

        # Dispatch background task
        chat_stream_task.delay(
            conversation_id=conversation.id,
            content=user_content,
            file_ids=file_ids,
            stream_id=stream_id,
            user_id=user_id,
            user_message_id=user_message.id,
            tenant_id=tenant_id,
            selected_elements=selected_elements if selected_elements else None,
        )

        from observability.centrifugo import make_channel
        channel = make_channel("chat", str(conversation.id), stream_id)
        return Response({
            'stream_id': stream_id,
            'user_message': {
                'id': user_message.id,
                'type': 'user',
                'content': user_content,
            },
            'channel': channel,
            'project_id': project.id,
        })

    @extend_schema(
        summary="提取需求",
        description="""
        重新分析整个对话并提取/更新所有需求。

        当需要基于完整对话内容刷新需求列表时，可调用此接口。
        """,
        tags=["对话"],
        responses={200: RequirementSerializer(many=True)},
    )
    @action(detail=True, methods=["post"])
    def extract_requirements(self, request, pk=None):
        """Extract all requirements from conversation history."""
        from .chat_service import get_extractor

        conversation = self.get_object()

        # Get conversation history
        messages = [
            {'type': msg.type, 'content': msg.content}
            for msg in conversation.messages.order_by('created_at')
        ]

        if not messages:
            return Response([])

        # Extract requirements
        extractor = get_extractor()
        try:
            extracted_list = extractor.extract_sync(messages)
        except Exception as e:
            raise BusinessError(5070002) from e

        # Clear existing requirements and create new ones
        conversation.requirements.all().delete()

        requirements = []
        for extracted in extracted_list:
            if not extracted.content:
                continue

            requirement = Requirement.objects.create(
                conversation=conversation,
                content=extracted.content,
                type=extracted.type,
            )
            for idx, ds_content in enumerate(extracted.delivery_standards):
                DeliveryStandard.objects.create(
                    requirement=requirement,
                    content=ds_content,
                    order=idx,
                )
            requirements.append(requirement)

        return Response(RequirementSerializer(requirements, many=True).data)

    # ------------------------------------------------------------------
    # Execution-time AA chat endpoints (PokeBall)
    # ------------------------------------------------------------------

    @extend_schema(
        summary="执行中向 AA 发送消息",
        description="在项目执行期间向 AA 推送用户消息，供 AA 聊天循环处理。",
        tags=["对话"],
    )
    @action(detail=True, methods=["post"], url_path="chat-exec")
    def chat_exec(self, request, pk=None):
        """Push user message to Redis queue for AA processing in ECS."""
        import json

        conversation = self.get_object()
        content = request.data.get("content", "").strip()
        if not content:
            raise BusinessError(4990004, params={"field": "content"})

        project = Project.objects.filter(main_conversation=conversation).first()
        if not project:
            raise BusinessError(4990003)

        from execution.models import ExecutionRound

        active_round = (
            ExecutionRound.objects
            .filter(project=project, status="running")
            .order_by("-started_at")
            .first()
        )
        if not active_round:
            raise BusinessError(4990003)

        # Save user message to DB
        Message.objects.create(
            conversation=conversation, type="user", content=content,
        )

        # Push to Redis queue for AA chat loop in ECS
        from observability.pubsub import _get_redis_client

        redis_client = _get_redis_client()
        if redis_client:
            tenant = getattr(request, "tenant", None)
            redis_client.lpush(
                f"aa_chat:{active_round.id}",
                json.dumps({
                    "content": content,
                    "conversation_id": str(conversation.id),
                    "project_id": str(project.id),
                    "tenant_id": str(tenant.id) if tenant else "",
                }),
            )

        return Response({"status": "sent"}, status=status.HTTP_202_ACCEPTED)

    @extend_schema(
        summary="确认 AA 需求变更提案",
        description="应用缓存的 AA 提案，对需求执行创建/更新/取消操作。",
        tags=["对话"],
    )
    @action(detail=True, methods=["post"], url_path="confirm-proposal")
    def confirm_proposal(self, request, pk=None):
        """Apply a cached AA proposal: create/update/cancel requirements."""
        import json

        from django.db import transaction
        from django.utils import timezone
        from observability.pubsub import _get_redis_client, publish_event

        conversation = self.get_object()
        proposal_id = request.data.get("proposal_id", "")
        if not proposal_id:
            raise BusinessError(4990004, params={"field": "proposal_id"})

        redis_client = _get_redis_client()
        if not redis_client:
            raise BusinessError(5990003)

        proposal_json = redis_client.get(f"aa_proposal:{proposal_id}")
        if not proposal_json:
            raise BusinessError(4990003)
        proposal = json.loads(proposal_json)

        # Resolve project + active round for event publishing
        project = Project.objects.filter(main_conversation=conversation).first()
        active_round = None
        tenant = getattr(request, "tenant", None)
        if project:
            from execution.models import ExecutionRound

            active_round = (
                ExecutionRound.objects
                .filter(project=project, status="running")
                .order_by("-started_at")
                .first()
            )

        def _publish_req_event(req, change_type):
            if not project or not active_round or not tenant:
                return
            data = {
                "change_type": change_type,
                "requirement_id": req.id,
                "content": req.content if change_type != "deleted" else None,
                "type": req.type,
                "delivery_standards": list(
                    req.delivery_standards.values_list("content", flat=True)
                ) if change_type != "deleted" else None,
                "project_id": str(project.id),
                "conversation_id": str(conversation.id),
            }
            publish_event(
                tenant_id=str(tenant.id),
                event_type="requirement_changed",
                data=data,
                project_id=str(project.id),
                execution_round_id=str(active_round.id),
            )

        with transaction.atomic():
            for change in proposal.get("changes", []):
                act = change.get("action")
                req_id = change.get("requirement_id")

                if act == "keep":
                    continue

                elif act == "cancel":
                    req = Requirement.objects.get(
                        id=req_id, conversation=conversation,
                    )
                    req.status = "cancelled"
                    req.cancelled_at = timezone.now()
                    req.cancelled_reason = change.get("reason", "")
                    req.save(update_fields=[
                        "status", "cancelled_at", "cancelled_reason",
                    ])
                    _publish_req_event(req, "deleted")

                elif act == "update":
                    req = Requirement.objects.get(
                        id=req_id, conversation=conversation,
                    )
                    req.content = change.get("new_content", req.content)
                    req.save(update_fields=["content"])
                    req.delivery_standards.all().delete()
                    for idx, ds in enumerate(
                        change.get("new_delivery_standards", [])
                    ):
                        DeliveryStandard.objects.create(
                            requirement=req, content=ds, order=idx,
                        )
                    _publish_req_event(req, "updated")

                elif act == "create":
                    req = Requirement.objects.create(
                        conversation=conversation,
                        content=change.get("new_content", ""),
                        type=change.get("type", "requirement"),
                    )
                    for idx, ds in enumerate(
                        change.get("new_delivery_standards", [])
                    ):
                        DeliveryStandard.objects.create(
                            requirement=req, content=ds, order=idx,
                        )
                    _publish_req_event(req, "created")

        # Save AA explanation as assistant message
        explanation = proposal.get("explanation", "")
        if explanation:
            Message.objects.create(
                conversation=conversation,
                type="assistant",
                content=explanation,
            )

        redis_client.delete(f"aa_proposal:{proposal_id}")
        return Response({"status": "confirmed"})


@extend_schema_view(
    list=extend_schema(summary="消息列表", tags=["消息"]),
    retrieve=extend_schema(summary="消息详情", tags=["消息"]),
    create=extend_schema(summary="创建消息", tags=["消息"]),
    update=extend_schema(summary="更新消息", tags=["消息"]),
    partial_update=extend_schema(
        summary="部分更新消息", tags=["消息"]
    ),
    destroy=extend_schema(summary="删除消息", tags=["消息"]),
)
class MessageViewSet(viewsets.ModelViewSet):
    """ViewSet for Message CRUD operations."""

    queryset = Message.objects.all()
    serializer_class = MessageSerializer
    filterset_fields = ["conversation", "type"]


@extend_schema_view(
    list=extend_schema(summary="需求列表", tags=["需求"]),
    retrieve=extend_schema(summary="需求详情", tags=["需求"]),
    create=extend_schema(summary="创建需求", tags=["需求"]),
    update=extend_schema(summary="更新需求", tags=["需求"]),
    partial_update=extend_schema(
        summary="部分更新需求", tags=["需求"]
    ),
    destroy=extend_schema(summary="删除需求", tags=["需求"]),
)
class RequirementViewSet(viewsets.ModelViewSet):
    """ViewSet for Requirement CRUD operations."""

    queryset = Requirement.objects.all()
    filterset_fields = ["conversation", "type"]

    def get_serializer_class(self):
        if self.action in ["create", "update", "partial_update"]:
            return RequirementCreateSerializer
        return RequirementSerializer

    def get_queryset(self):
        """Default to active requirements; pass ?include_cancelled=true for all."""
        qs = super().get_queryset()
        include_cancelled = self.request.query_params.get("include_cancelled", "").lower()
        if include_cancelled not in ("true", "1", "yes"):
            qs = qs.filter(status="active")
        return qs

    # ------------------------------------------------------------------
    # Publish requirement_changed events during active execution
    # ------------------------------------------------------------------

    def _publish_requirement_event(
        self, requirement: Requirement, change_type: str,
    ) -> None:
        """Publish requirement_changed event if an execution is running.

        Traces: Requirement → Conversation → Project → ExecutionRound(running).
        """
        conversation = requirement.conversation
        if not conversation:
            return

        try:
            project = Project.objects.get(main_conversation=conversation)
        except Project.DoesNotExist:
            return

        from execution.models import ExecutionRound

        active_round = (
            ExecutionRound.objects
            .filter(project=project, status="running")
            .order_by("-started_at")
            .first()
        )
        if not active_round:
            return

        tenant = getattr(self.request, "tenant", None)
        if not tenant:
            return

        from observability.pubsub import publish_event

        data = {
            "change_type": change_type,
            "requirement_id": requirement.id,
            "content": requirement.content if change_type != "deleted" else None,
            "type": requirement.type,
            "delivery_standards": list(
                requirement.delivery_standards.values_list("content", flat=True)
            ) if change_type != "deleted" else None,
            "project_id": str(project.id),
            "conversation_id": str(conversation.id),
        }
        publish_event(
            tenant_id=str(tenant.id),
            event_type="requirement_changed",
            data=data,
            project_id=str(project.id),
            execution_round_id=str(active_round.id),
        )

    def perform_create(self, serializer):
        """Publish requirement_changed on create."""
        instance = serializer.save()
        self._publish_requirement_event(instance, "created")

    def perform_update(self, serializer):
        """Publish requirement_changed on update."""
        instance = serializer.save()
        self._publish_requirement_event(instance, "updated")

    def perform_destroy(self, instance):
        """Soft-delete: set status='cancelled' instead of physical delete."""
        from django.utils import timezone

        instance.status = "cancelled"
        instance.cancelled_at = timezone.now()
        instance.save(update_fields=["status", "cancelled_at"])
        self._publish_requirement_event(instance, "deleted")


@extend_schema_view(
    list=extend_schema(
        summary="交付标准列表", tags=["交付标准"]
    ),
    retrieve=extend_schema(
        summary="交付标准详情", tags=["交付标准"]
    ),
    create=extend_schema(
        summary="创建交付标准", tags=["交付标准"]
    ),
    update=extend_schema(
        summary="更新交付标准", tags=["交付标准"]
    ),
    partial_update=extend_schema(
        summary="部分更新交付标准", tags=["交付标准"]
    ),
    destroy=extend_schema(
        summary="删除交付标准", tags=["交付标准"]
    ),
)
class DeliveryStandardViewSet(viewsets.ModelViewSet):
    """ViewSet for DeliveryStandard CRUD operations."""

    queryset = DeliveryStandard.objects.all()
    serializer_class = DeliveryStandardSerializer
    filterset_fields = ["requirement"]


@extend_schema_view(
    list=extend_schema(summary="团队成员列表", tags=["团队成员"]),
    retrieve=extend_schema(summary="团队成员详情", tags=["团队成员"]),
    create=extend_schema(summary="添加团队成员", tags=["团队成员"]),
    update=extend_schema(summary="更新团队成员", tags=["团队成员"]),
    partial_update=extend_schema(
        summary="部分更新团队成员", tags=["团队成员"]
    ),
    destroy=extend_schema(summary="移除团队成员", tags=["团队成员"]),
)
class TeamMemberViewSet(ProjectTenantQuerySetMixin, viewsets.ModelViewSet):
    """ViewSet for TeamMember CRUD operations.

    Tenant-isolated through project relationship.
    """

    queryset = TeamMember.objects.all()
    serializer_class = TeamMemberSerializer
    filterset_fields = ["project", "agent"]

    @extend_schema(
        summary="批量添加团队成员",
        description="在单次请求中向项目批量添加多名团队成员。",
        tags=["团队成员"],
        request={
            "type": "object",
            "properties": {
                "project_id": {"type": "integer", "description": "Project ID"},
                "members": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "agent_id": {"type": "integer"},
                            "role": {"type": "string"},
                        },
                        "required": ["agent_id", "role"],
                    },
                },
            },
            "required": ["project_id", "members"],
        },
        responses={201: TeamMemberSerializer(many=True)},
    )
    @action(detail=False, methods=["post"], url_path="batch-add")
    def batch_add(self, request):
        """Batch add team members to a project."""
        from django.db import transaction

        project_id = request.data.get("project_id")
        members_data = request.data.get("members", [])

        if not project_id:
            raise BusinessError(4990004, params={"field": "project_id"})

        if not members_data:
            raise BusinessError(4990004, params={"field": "members"})

        try:
            project = Project.objects.get(pk=project_id)
        except Project.DoesNotExist:
            raise BusinessError(4990003)

        # Verify tenant access
        tenant = getattr(request, "tenant", None)
        if tenant and project.tenant and project.tenant != tenant:
            raise BusinessError(4030003)

        created_members = []
        errors = []

        with transaction.atomic():
            for item in members_data:
                agent_id = item.get("agent_id")
                role = item.get("role", "")

                if not agent_id:
                    errors.append({"role": role, "error": "agent_id is required"})
                    continue

                try:
                    agent = Agent.objects.get(pk=agent_id)
                except Agent.DoesNotExist:
                    errors.append({"role": role, "error": f"Agent {agent_id} not found"})
                    continue

                try:
                    member = TeamMember.objects.create(
                        project=project,
                        agent=agent,
                        role=role or agent.duty or agent.name,
                        status=TeamMember.MemberStatus.AWAIT,
                        time_spent="0mins",
                        cost=0,
                        progress=0,
                        progress_total=100,
                    )
                    created_members.append(member)
                except Exception as e:
                    errors.append({"role": role, "error": str(e)})

            # Update project member count
            project.member_count = project.team_members.count()
            project.save(update_fields=["member_count", "updated_at"])

        response_data = {
            "created": TeamMemberSerializer(created_members, many=True).data,
            "success_count": len(created_members),
            "error_count": len(errors),
        }
        if errors:
            response_data["errors"] = errors

        return Response(response_data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['patch'], url_path='persona')
    def persona(self, request, pk=None):
        """PATCH /api/v1/team-members/{id}/persona/

        Body: ``{"persona": "<persona_id>" or ""}``

        Empty string clears the field (agent runs without persona, Claude
        CLI uses default system prompt). Non-empty must match an active
        PersonaProfile row.
        """
        member = self.get_object()
        persona_id = request.data.get('persona', '')
        if not isinstance(persona_id, str):
            raise BusinessError(4990004, params={"field": "persona"})
        if persona_id:
            from execution.models import PersonaProfile
            valid = PersonaProfile.objects.filter(
                persona_id=persona_id, is_active=True,
            ).exists()
            if not valid:
                raise BusinessError(
                    4990004,
                    params={"field": "persona", "value": persona_id},
                )
        member.persona = persona_id
        member.save(update_fields=['persona'])
        return Response(
            {'id': member.id, 'persona': member.persona},
            status=status.HTTP_200_OK,
        )


@extend_schema_view(
    list=extend_schema(summary="任务列表", tags=["任务"]),
    retrieve=extend_schema(summary="任务详情", tags=["任务"]),
    create=extend_schema(summary="创建任务", tags=["任务"]),
    update=extend_schema(summary="更新任务", tags=["任务"]),
    partial_update=extend_schema(summary="部分更新任务", tags=["任务"]),
    destroy=extend_schema(summary="删除任务", tags=["任务"]),
)
class TaskViewSet(ProjectTenantQuerySetMixin, viewsets.ModelViewSet):
    """ViewSet for Task CRUD operations.

    Tenant-isolated through project relationship.
    """

    queryset = Task.objects.all()
    serializer_class = TaskSerializer
    filterset_fields = ["project", "agent", "status", "agent_type"]


# ============ Agent Detail Panel ViewSets ============


@extend_schema_view(
    list=extend_schema(summary="Agent 思考列表", tags=["Agent 详情"]),
    retrieve=extend_schema(summary="Agent 思考详情", tags=["Agent 详情"]),
    create=extend_schema(summary="创建 Agent 思考记录", tags=["Agent 详情"]),
    update=extend_schema(summary="更新 Agent 思考记录", tags=["Agent 详情"]),
    partial_update=extend_schema(
        summary="部分更新 Agent 思考记录", tags=["Agent 详情"]
    ),
    destroy=extend_schema(summary="删除 Agent 思考记录", tags=["Agent 详情"]),
)
class AgentThinkingViewSet(ProjectTenantQuerySetMixin, viewsets.ModelViewSet):
    """ViewSet for AgentThinking CRUD operations.

    Tenant-isolated through project relationship.
    """

    queryset = AgentThinking.objects.all()
    serializer_class = AgentThinkingSerializer
    filterset_fields = ["agent", "project"]


@extend_schema_view(
    list=extend_schema(summary="Agent 任务项列表", tags=["Agent 详情"]),
    retrieve=extend_schema(summary="Agent 任务项详情", tags=["Agent 详情"]),
    create=extend_schema(summary="创建 Agent 任务项", tags=["Agent 详情"]),
    update=extend_schema(summary="更新 Agent 任务项", tags=["Agent 详情"]),
    partial_update=extend_schema(
        summary="部分更新 Agent 任务项", tags=["Agent 详情"]
    ),
    destroy=extend_schema(summary="删除 Agent 任务项", tags=["Agent 详情"]),
)
class AgentTaskItemViewSet(ProjectTenantQuerySetMixin, viewsets.ModelViewSet):
    """ViewSet for AgentTaskItem CRUD operations.

    Tenant-isolated through project relationship.
    """

    queryset = AgentTaskItem.objects.all()
    serializer_class = AgentTaskItemSerializer
    pagination_class = LargeListPagination
    filterset_fields = ["agent", "project", "category", "is_checked"]


@extend_schema_view(
    list=extend_schema(summary="Agent 协作列表", tags=["Agent 详情"]),
    retrieve=extend_schema(
        summary="Agent 协作详情", tags=["Agent 详情"]
    ),
    create=extend_schema(summary="创建 Agent 协作记录", tags=["Agent 详情"]),
    update=extend_schema(summary="更新 Agent 协作记录", tags=["Agent 详情"]),
    partial_update=extend_schema(
        summary="部分更新 Agent 协作记录", tags=["Agent 详情"]
    ),
    destroy=extend_schema(summary="删除 Agent 协作记录", tags=["Agent 详情"]),
)
class AgentCollaborationViewSet(ProjectTenantQuerySetMixin, viewsets.ModelViewSet):
    """ViewSet for AgentCollaboration CRUD operations.

    Tenant-isolated through project relationship.
    """

    queryset = AgentCollaboration.objects.all()
    serializer_class = AgentCollaborationSerializer
    filter_backends = [
        django_filters.rest_framework.DjangoFilterBackend,
        filters.SearchFilter,
        filters.OrderingFilter,
    ]
    filterset_fields = [
        "agent", "project", "direction", "from_agent", "to_agent",
        "inner_round_number", "tag", "phase",
    ]
    ordering_fields = ["created_at", "inner_round_number"]


# ============ File Management ViewSets ============


@extend_schema_view(
    list=extend_schema(summary="文件夹列表", tags=["文件管理"]),
    retrieve=extend_schema(summary="文件夹详情", tags=["文件管理"]),
    create=extend_schema(summary="创建文件夹", tags=["文件管理"]),
    update=extend_schema(summary="更新文件夹", tags=["文件管理"]),
    partial_update=extend_schema(summary="部分更新文件夹", tags=["文件管理"]),
    destroy=extend_schema(summary="删除文件夹", tags=["文件管理"]),
)
class FolderViewSet(ProjectTenantQuerySetMixin, viewsets.ModelViewSet):
    """ViewSet for Folder CRUD operations.

    Tenant-isolated through project relationship.
    When project is NULL, folders are isolated per user via created_by.
    """

    queryset = Folder.objects.all()
    filterset_fields = ["project", "parent"]

    def get_serializer_class(self):
        if self.action == "list":
            return FolderListSerializer
        return FolderSerializer

    def get_queryset(self):
        """Filter by tenant (via project) and by user for personal folders."""
        from django.db.models import Q

        qs = super().get_queryset()
        user = self.request.user
        if user.is_authenticated:
            # Personal folders (project=null) are only visible to their creator
            qs = qs.filter(
                Q(project__isnull=False) | Q(created_by=user),
            )
        return qs

    def perform_create(self, serializer):
        """Auto-set created_by to the current user."""
        serializer.save(
            created_by=self.request.user if self.request.user.is_authenticated else None,
        )


@extend_schema_view(
    list=extend_schema(summary="文件列表", tags=["文件管理"]),
    retrieve=extend_schema(summary="文件详情", tags=["文件管理"]),
    create=extend_schema(summary="创建文件记录", tags=["文件管理"]),
    update=extend_schema(summary="更新文件", tags=["文件管理"]),
    partial_update=extend_schema(summary="部分更新文件", tags=["文件管理"]),
    destroy=extend_schema(summary="删除文件", description="删除文件记录并清理云存储对象。", tags=["文件管理"]),
)
class FileViewSet(ProjectTenantQuerySetMixin, viewsets.ModelViewSet):
    """ViewSet for File CRUD operations.

    Tenant-isolated through project relationship.
    When project is NULL, files are isolated per user via uploaded_by.
    """

    queryset = File.objects.all()
    serializer_class = FileSerializer
    filterset_fields = ["project", "folder", "file_type", "source"]

    def get_queryset(self):
        """Filter by tenant (via project) and by user for personal files."""
        from django.db.models import Q

        qs = super().get_queryset()
        user = self.request.user
        if user.is_authenticated:
            qs = qs.filter(
                Q(project__isnull=False) | Q(uploaded_by=user),
            )
        return qs

    # 可预览文件的类型和扩展名
    PREVIEWABLE_FILE_TYPES = ["document", "spreadsheet", "presentation"]
    PREVIEWABLE_EXTENSIONS = [
        ".pdf", ".doc", ".docx", ".xls", ".xlsx",
        ".ppt", ".pptx", ".txt", ".md"
    ]

    @extend_schema(
        summary="搜索文件",
        description=(
            "按文件名关键词搜索，支持按项目、来源、文件类型筛选。\n"
            "关键词参数: `q` 或 `name`（二选一）。"
        ),
        tags=["文件管理"],
        responses={200: FileSerializer(many=True)},
    )
    @action(detail=False, methods=["get"])
    def search(self, request):
        """Search files by name."""
        query = request.query_params.get("q") or request.query_params.get("name", "")
        project_id = request.query_params.get("project")
        source = request.query_params.get("source")
        file_type = request.query_params.get("file_type")
        files = self.get_queryset().filter(name__icontains=query)
        if project_id:
            files = files.filter(project_id=project_id)
        if source:
            files = files.filter(source=source)
        if file_type:
            files = files.filter(file_type=file_type)
        serializer = self.get_serializer(files, many=True)
        return Response(serializer.data)

    @extend_schema(
        summary="搜索可预览文件",
        description="搜索文档、表格、演示文稿等可预览文件。",
        tags=["文件管理"],
        responses={200: FileSerializer(many=True)},
    )
    @action(detail=False, methods=["get"], url_path="search-previewable")
    def search_previewable(self, request):
        """Search previewable files (documents, spreadsheets, presentations).

        Query parameters:
        - q: Search query (matches file name, case-insensitive)
        - project: Filter by project ID
        """
        from django.db.models import Q

        query = request.query_params.get("q", "")
        project_id = request.query_params.get("project")

        # 构建可预览文件的筛选条件
        # 条件1: file_type 在可预览类型列表中
        type_filter = Q(file_type__in=self.PREVIEWABLE_FILE_TYPES)

        # 条件2: 文件扩展名匹配
        extension_filter = Q()
        for ext in self.PREVIEWABLE_EXTENSIONS:
            extension_filter |= Q(name__iendswith=ext)

        # 组合条件：类型匹配 OR 扩展名匹配
        files = self.get_queryset().filter(type_filter | extension_filter)

        # 按项目筛选
        if project_id:
            files = files.filter(project_id=project_id)

        # 按名称搜索
        if query:
            files = files.filter(name__icontains=query)

        serializer = self.get_serializer(files, many=True)
        return Response(serializer.data)

    @extend_schema(
        summary="获取可预览文件列表",
        description="获取所有文档、表格、演示文稿等可预览文件。",
        tags=["文件管理"],
        responses={200: FileSerializer(many=True)},
    )
    @action(detail=False, methods=["get"], url_path="previewable")
    def previewable(self, request):
        """Get all previewable files (documents, spreadsheets, presentations).

        Query parameters:
        - project: Filter by project ID
        """
        from django.db.models import Q

        project_id = request.query_params.get("project")

        # 构建可预览文件的筛选条件
        type_filter = Q(file_type__in=self.PREVIEWABLE_FILE_TYPES)
        extension_filter = Q()
        for ext in self.PREVIEWABLE_EXTENSIONS:
            extension_filter |= Q(name__iendswith=ext)

        files = self.get_queryset().filter(type_filter | extension_filter)

        if project_id:
            files = files.filter(project_id=project_id)

        serializer = self.get_serializer(files, many=True)
        return Response(serializer.data)

    @extend_schema(
        summary="获取文件上传预签名 URL",
        description=(
            "创建待上传的 File 记录，返回预签名 PUT URL。\n"
            "客户端使用该 URL 直接上传文件到云存储，上传完成后调用 confirm-upload 确认。\n\n"
            "**配额校验**：会检查单文件大小限制和租户总存储配额，超限返回 403。\n"
            "conversation_id 和 folder 均为可选，不传则作为用户个人文件上传。"
        ),
        tags=["文件管理"],
        request={
            "application/json": {
                "type": "object",
                "properties": {
                    "filename": {"type": "string", "description": "原始文件名"},
                    "content_type": {"type": "string", "description": "MIME 类型"},
                    "size": {"type": "integer", "description": "文件大小（字节）"},
                    "conversation_id": {"type": "integer", "description": "所属对话 ID（可选）"},
                    "folder": {"type": "integer", "description": "目标文件夹 ID（可选）"},
                },
                "required": ["filename", "content_type", "size"],
            }
        },
        responses={
            200: {
                "type": "object",
                "properties": {
                    "file_id": {"type": "integer", "description": "创建的文件记录 ID"},
                    "upload_url": {"type": "string", "description": "预签名上传 URL（PUT）"},
                    "s3_key": {"type": "string", "description": "云存储对象 key"},
                },
            }
        },
    )
    @action(detail=False, methods=["post"], url_path="presigned-upload")
    def presigned_upload(self, request):
        """获取文件上传预签名 URL，含配额校验。"""
        from .services.s3_upload import (
            generate_upload_key,
            generate_presigned_upload_url,
            MAX_FILE_SIZE,
        )

        filename = request.data.get("filename")
        content_type = request.data.get("content_type", "application/octet-stream")
        size = request.data.get("size", 0)
        conversation_id = request.data.get("conversation_id")  # optional
        folder_id = request.data.get("folder")  # optional

        if not filename:
            raise BusinessError(4990004, params={"field": "filename"})

        if size > MAX_FILE_SIZE:
            raise BusinessError(4040001, params={"tier": "当前", "limit": f"{MAX_FILE_SIZE // (1024*1024)}MB"})

        # Quota guards
        tenant = getattr(request, "tenant", None)
        if tenant:
            from tenants.guards import check_file_size, check_storage_limit

            allowed, msg = check_file_size(tenant, size)
            if not allowed:
                raise BusinessError(4040001, params={"tier": "当前", "limit": msg})
            allowed, msg = check_storage_limit(tenant, size)
            if not allowed:
                raise BusinessError(4040003, params={"used": "N/A", "total": "N/A"})

        # Resolve project from conversation (if provided)
        project = None
        if conversation_id:
            try:
                conversation = Conversation.objects.get(id=conversation_id)
                project = conversation.project
            except Conversation.DoesNotExist:
                raise BusinessError(4990003)

        # Resolve folder (if provided)
        folder = None
        if folder_id:
            try:
                folder = Folder.objects.get(id=folder_id)
            except Folder.DoesNotExist:
                raise BusinessError(4990003)

        # Generate S3 key
        user_id = request.user.id if request.user.is_authenticated else None
        s3_key = generate_upload_key(
            filename,
            conversation_id=conversation_id,
            user_id=user_id,
        )

        # Generate presigned URL
        upload_url = generate_presigned_upload_url(s3_key, content_type)
        if not upload_url:
            raise BusinessError(5040003)

        # Determine file type from extension/mime
        file_type = self._detect_file_type(filename, content_type)

        # Create pending File record with s3_key field
        file_obj = File.objects.create(
            project=project,
            folder=folder,
            name=filename,
            file_type=file_type,
            size=size,
            mime_type=content_type,
            url="",  # Empty = pending upload
            s3_key=s3_key,
            uploaded_by=request.user if request.user.is_authenticated else None,
        )

        return Response({
            "file_id": file_obj.id,
            "upload_url": upload_url,
            "s3_key": s3_key,
        })

    @extend_schema(
        summary="确认文件上传完成",
        description=(
            "客户端完成云存储上传后调用此接口确认。\n"
            "验证文件已在云存储中存在，更新 File 记录的 URL 和状态，"
            "并触发异步内容提取任务。"
        ),
        tags=["文件管理"],
        responses={200: FileSerializer},
    )
    @action(detail=True, methods=["post"], url_path="confirm-upload")
    def confirm_upload(self, request, pk=None):
        """确认文件上传完成，更新 URL 并触发内容提取。
        """
        from .services.s3_upload import check_file_exists, get_file_url

        try:
            file_obj = File.objects.get(pk=pk)
        except File.DoesNotExist:
            raise BusinessError(4990003)

        # Read s3_key from dedicated field, fallback to description for legacy
        s3_key = file_obj.s3_key or file_obj.description

        if not s3_key or not s3_key.startswith("uploads/"):
            raise BusinessError(4990005, params={"detail": "Invalid file state"})

        # Verify file exists in S3
        if not check_file_exists(s3_key):
            raise BusinessError(5040003)

        # Update file with final URL and persist s3_key
        file_url = get_file_url(s3_key)
        file_obj.url = file_url or s3_key
        file_obj.s3_key = s3_key
        file_obj.content_status = "uploaded"
        file_obj.save(
            update_fields=[
                "url", "s3_key", "content_status", "updated_at",
            ]
        )

        # Trigger async content extraction
        try:
            from api.tasks.file_processing import extract_file_content
            extract_file_content.delay(file_obj.id)
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(
                f"Failed to queue file extraction for {file_obj.id}: {e}"
            )

        serializer = self.get_serializer(file_obj)
        return Response(serializer.data)

    @extend_schema(
        summary="初始化分片上传",
        description=(
            "用于大文件上传。创建待上传的 File 记录，返回分片上传所需信息。\n"
            "流程：init → presign（获取各分片 URL）→ complete（合并）。\n\n"
            "**配额校验**：会检查单文件大小限制和租户总存储配额，超限返回 403。\n"
            "conversation_id 和 folder 均为可选，不传则作为用户个人文件上传。"
        ),
        tags=["文件管理"],
        request={
            "application/json": {
                "type": "object",
                "properties": {
                    "filename": {"type": "string", "description": "原始文件名"},
                    "content_type": {"type": "string", "description": "MIME 类型"},
                    "size": {"type": "integer", "description": "文件大小（字节）"},
                    "conversation_id": {"type": "integer", "description": "所属对话 ID（可选）"},
                    "folder": {"type": "integer", "description": "目标文件夹 ID（可选）"},
                },
                "required": ["filename", "content_type", "size"],
            }
        },
        responses={
            200: {
                "type": "object",
                "properties": {
                    "file_id": {"type": "integer", "description": "创建的文件记录 ID"},
                    "upload_id": {"type": "string", "description": "分片上传 ID"},
                    "s3_key": {"type": "string", "description": "云存储对象 key"},
                    "part_count": {"type": "integer", "description": "分片数量"},
                    "part_size": {"type": "integer", "description": "每片大小（字节）"},
                },
            }
        },
    )
    @action(detail=False, methods=["post"], url_path="multipart-upload/init")
    def multipart_init(self, request):
        """初始化分片上传，含配额校验。"""
        import math

        from .services.s3_upload import (
            generate_upload_key,
            create_multipart_upload,
            MAX_FILE_SIZE,
            MULTIPART_PART_SIZE,
        )

        filename = request.data.get("filename")
        content_type = request.data.get("content_type", "application/octet-stream")
        size = request.data.get("size", 0)
        conversation_id = request.data.get("conversation_id")  # optional
        folder_id = request.data.get("folder")  # optional

        if not filename:
            raise BusinessError(4990004, params={"field": "filename"})

        if size > MAX_FILE_SIZE:
            raise BusinessError(4040001, params={"tier": "当前", "limit": f"{MAX_FILE_SIZE // (1024*1024)}MB"})

        # Quota guards
        tenant = getattr(request, "tenant", None)
        if tenant:
            from tenants.guards import check_file_size, check_storage_limit

            allowed, msg = check_file_size(tenant, size)
            if not allowed:
                raise BusinessError(4040001, params={"tier": "当前", "limit": msg})
            allowed, msg = check_storage_limit(tenant, size)
            if not allowed:
                raise BusinessError(4040003, params={"used": "N/A", "total": "N/A"})

        # Resolve project from conversation (if provided)
        project = None
        if conversation_id:
            try:
                conversation = Conversation.objects.get(id=conversation_id)
                project = conversation.project
            except Conversation.DoesNotExist:
                raise BusinessError(4990003)

        # Resolve folder (if provided)
        folder = None
        if folder_id:
            try:
                folder = Folder.objects.get(id=folder_id)
            except Folder.DoesNotExist:
                raise BusinessError(4990003)

        # Generate S3 key
        user_id = request.user.id if request.user.is_authenticated else None
        s3_key = generate_upload_key(
            filename,
            conversation_id=conversation_id,
            user_id=user_id,
        )

        # Create multipart upload
        upload_id = create_multipart_upload(s3_key, content_type)
        if not upload_id:
            raise BusinessError(5040003)

        # Calculate part count
        part_count = math.ceil(size / MULTIPART_PART_SIZE)

        # Determine file type from extension/mime
        file_type = self._detect_file_type(filename, content_type)

        # Create pending File record with s3_key field
        file_obj = File.objects.create(
            project=project,
            folder=folder,
            name=filename,
            file_type=file_type,
            size=size,
            mime_type=content_type,
            url="",  # Empty = pending upload
            s3_key=s3_key,
            uploaded_by=request.user if request.user.is_authenticated else None,
        )

        return Response({
            "file_id": file_obj.id,
            "upload_id": upload_id,
            "s3_key": s3_key,
            "part_count": part_count,
            "part_size": MULTIPART_PART_SIZE,
        })

    @extend_schema(
        summary="获取分片上传预签名 URL",
        description="为分片上传的各个分片生成预签名 PUT URL。",
        tags=["文件管理"],
        request={
            "application/json": {
                "type": "object",
                "properties": {
                    "s3_key": {"type": "string", "description": "来自 multipart-init 的云存储 key"},
                    "upload_id": {"type": "string", "description": "来自 multipart-init 的上传 ID"},
                    "part_numbers": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "需要获取 URL 的分片编号列表",
                    },
                },
                "required": ["s3_key", "upload_id", "part_numbers"],
            }
        },
        responses={
            200: {
                "type": "object",
                "properties": {
                    "urls": {
                        "type": "object",
                        "description": "分片编号到预签名 URL 的映射",
                    },
                },
            }
        },
    )
    @action(detail=False, methods=["post"], url_path="multipart-upload/presign")
    def multipart_presign(self, request):
        """获取分片上传各分片的预签名 URL。"""
        from .services.s3_upload import generate_presigned_part_urls

        s3_key = request.data.get("s3_key")
        upload_id = request.data.get("upload_id")
        part_numbers = request.data.get("part_numbers")

        if not s3_key or not upload_id or not part_numbers:
            raise BusinessError(4990004, params={"field": "s3_key, upload_id"})

        if not isinstance(part_numbers, list) or not part_numbers:
            raise BusinessError(4990004, params={"field": "parts"})

        part_count = max(part_numbers)
        urls = generate_presigned_part_urls(s3_key, upload_id, part_count)
        if urls is None:
            raise BusinessError(5040003)

        # Build mapping: part_number -> url (only for requested parts)
        urls_map = {
            pn: urls[pn - 1] for pn in part_numbers if pn <= len(urls)
        }

        return Response({"urls": urls_map})

    @extend_schema(
        summary="完成分片上传",
        description=(
            "合并所有已上传分片，完成分片上传。\n"
            "更新 File 记录的 URL 和状态，并触发异步内容提取。"
        ),
        tags=["文件管理"],
        request={
            "application/json": {
                "type": "object",
                "properties": {
                    "file_id": {"type": "integer", "description": "来自 multipart-init 的文件 ID"},
                    "s3_key": {"type": "string", "description": "来自 multipart-init 的云存储 key"},
                    "upload_id": {"type": "string", "description": "来自 multipart-init 的上传 ID"},
                    "parts": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "part_number": {"type": "integer", "description": "分片编号"},
                                "etag": {"type": "string", "description": "分片 ETag"},
                            },
                        },
                        "description": "已上传分片列表，包含分片编号和 ETag",
                    },
                },
                "required": ["file_id", "s3_key", "upload_id", "parts"],
            }
        },
        responses={200: FileSerializer},
    )
    @action(detail=False, methods=["post"], url_path="multipart-upload/complete")
    def multipart_complete(self, request):
        """完成分片上传，合并分片并更新文件记录。"""
        from .services.s3_upload import (
            complete_multipart_upload,
            check_file_exists,
            get_file_url,
        )

        file_id = request.data.get("file_id")
        s3_key = request.data.get("s3_key")
        upload_id = request.data.get("upload_id")
        parts_data = request.data.get("parts")

        if not file_id or not s3_key or not upload_id or not parts_data:
            raise BusinessError(4990004, params={"field": "file_id, s3_key"})

        # Look up the pending File record
        try:
            file_obj = File.objects.get(pk=file_id)
        except File.DoesNotExist:
            raise BusinessError(4990003)

        # Verify file is still in pending state
        if file_obj.description != s3_key:
            raise BusinessError(4990005, params={"detail": "Invalid file state"})

        # Convert parts to S3 format
        s3_parts = [
            {
                "PartNumber": p["part_number"],
                "ETag": p["etag"],
            }
            for p in parts_data
        ]

        # Complete the multipart upload in S3
        if not complete_multipart_upload(s3_key, upload_id, s3_parts):
            raise BusinessError(5040003)

        # Verify file exists in S3
        if not check_file_exists(s3_key):
            raise BusinessError(5040003)

        # Update file with final URL
        file_url = get_file_url(s3_key)
        file_obj.url = file_url or s3_key
        file_obj.description = ""  # Clear temporary s3_key storage
        file_obj.content_status = "uploaded"
        file_obj.save(
            update_fields=[
                "url", "description", "content_status", "updated_at",
            ]
        )

        # Trigger async content extraction
        try:
            from api.tasks.file_processing import extract_file_content
            extract_file_content.delay(file_obj.id)
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(
                f"Failed to queue file extraction for {file_obj.id}: {e}"
            )

        serializer = self.get_serializer(file_obj)
        return Response(serializer.data)

    def perform_destroy(self, instance):
        """Delete file from DB and clean up cloud storage object."""
        if instance.s3_key:
            from .services.s3_upload import delete_file
            delete_file(instance.s3_key)
        instance.delete()

    @extend_schema(
        summary="批量删除文件",
        description=(
            "批量删除文件，同时清理云存储对象。\n"
            "先删除数据库记录，再删除云存储文件。单次最多 100 个。"
        ),
        tags=["文件管理"],
        request={
            "application/json": {
                "type": "object",
                "properties": {
                    "file_ids": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "要删除的文件 ID 列表（最多 100 个）",
                    },
                },
                "required": ["file_ids"],
            }
        },
        responses={200: {"type": "object", "properties": {
            "deleted": {"type": "integer", "description": "实际删除的文件数量"},
        }}},
    )
    @action(detail=False, methods=["post"], url_path="batch-delete")
    def batch_delete(self, request):
        """批量删除文件并清理云存储。"""
        file_ids = request.data.get("file_ids", [])
        if not file_ids:
            raise BusinessError(4990004, params={"field": "file_ids"})
        if len(file_ids) > 100:
            raise BusinessError(4990005, params={"detail": "Maximum 100 files per batch delete"})

        files = self.get_queryset().filter(id__in=file_ids)
        s3_keys = [f.s3_key for f in files if f.s3_key]
        count = files.count()
        files.delete()

        # Clean up cloud storage objects
        if s3_keys:
            from backend.cloud_storage import delete_objects
            delete_objects(s3_keys)

        return Response({"deleted": count})

    @extend_schema(
        summary="生成下载链接",
        description="生成预签名下载 URL，有效期 1 小时。",
        tags=["文件管理"],
        responses={200: {"type": "object", "properties": {
            "download_url": {"type": "string", "description": "预签名下载 URL"},
            "expires_in": {"type": "integer", "description": "有效期（秒）"},
        }}},
    )
    @action(detail=True, methods=["post"], url_path="download-url")
    def download_url(self, request, pk=None):
        """生成预签名下载 URL（1 小时有效）。"""
        file_obj = self.get_object()

        s3_key = file_obj.s3_key
        if not s3_key:
            raise BusinessError(4990005, params={"detail": "File has no cloud storage key"})

        from .services.s3_upload import generate_presigned_download_url

        url = generate_presigned_download_url(s3_key, expires_in=3600)
        if not url:
            raise BusinessError(5040003)

        return Response({
            "download_url": url,
            "expires_in": 3600,
        })

    @extend_schema(
        summary="重命名文件",
        description="仅修改数据库中的文件名，不改变云存储 key。",
        tags=["文件管理"],
        request={
            "application/json": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "新文件名"},
                },
                "required": ["name"],
            }
        },
        responses={200: FileSerializer},
    )
    @action(detail=True, methods=["post"])
    def rename(self, request, pk=None):
        """重命名文件（仅 DB，不改云存储 key）。"""
        file_obj = self.get_object()
        new_name = request.data.get("name")
        if not new_name or not new_name.strip():
            raise BusinessError(4990004, params={"field": "name"})
        file_obj.name = new_name.strip()
        file_obj.save(update_fields=["name", "updated_at"])
        serializer = self.get_serializer(file_obj)
        return Response(serializer.data)

    @extend_schema(
        summary="移动文件",
        description=(
            "将文件移动到其他文件夹或项目。\n"
            "- `folder=null` 移到根目录\n"
            "- 跨项目移动需要两个项目属于同一租户"
        ),
        tags=["文件管理"],
        request={
            "application/json": {
                "type": "object",
                "properties": {
                    "folder": {
                        "type": "integer",
                        "nullable": True,
                        "description": "目标文件夹 ID（null = 根目录）",
                    },
                    "project": {
                        "type": "integer",
                        "nullable": True,
                        "description": "目标项目 ID（跨项目移动）",
                    },
                },
            }
        },
        responses={200: FileSerializer},
    )
    @action(detail=True, methods=["post"])
    def move(self, request, pk=None):
        """移动文件到其他文件夹或项目，跨项目需同租户。"""
        file_obj = self.get_object()
        update_fields = ["updated_at"]

        # Handle project change
        target_project_id = request.data.get("project")
        if target_project_id is not None:
            try:
                target_project = Project.objects.get(id=target_project_id)
            except Project.DoesNotExist:
                raise BusinessError(4990003)
            # Verify same tenant
            tenant = getattr(request, "tenant", None)
            if tenant and target_project.tenant_id != tenant.id:
                raise BusinessError(4030003)
            file_obj.project = target_project
            file_obj.folder = None  # Reset folder on cross-project move
            update_fields += ["project", "folder"]

        # Handle folder change
        if "folder" in request.data and "project" not in update_fields:
            folder_id = request.data.get("folder")
            if folder_id is None:
                file_obj.folder = None
            else:
                try:
                    folder = Folder.objects.get(
                        id=folder_id, project=file_obj.project,
                    )
                except Folder.DoesNotExist:
                    raise BusinessError(4990003)
                file_obj.folder = folder
            if "folder" not in update_fields:
                update_fields.append("folder")

        file_obj.save(update_fields=update_fields)
        serializer = self.get_serializer(file_obj)
        return Response(serializer.data)

    @extend_schema(
        summary="文件类型统计",
        description="按 file_type 分组统计当前用户可见文件的数量，用于快速访问面板。",
        tags=["文件管理"],
        responses={
            200: {
                "type": "object",
                "properties": {
                    "total": {"type": "integer"},
                    "counts": {
                        "type": "object",
                        "additionalProperties": {"type": "integer"},
                    },
                },
            }
        },
    )
    @action(detail=False, methods=["get"])
    def stats(self, request):
        """Get file count grouped by file_type."""
        from django.db.models import Count

        qs = self.get_queryset()
        rows = qs.values("file_type").annotate(count=Count("id"))
        counts = {row["file_type"]: row["count"] for row in rows}
        total = sum(counts.values())
        return Response({"total": total, "counts": counts})

    def _detect_file_type(self, filename: str, mime_type: str) -> str:
        """Detect file type from filename and mime type.

        Args:
            filename (`str`):
                Original filename
            mime_type (`str`):
                MIME type

        Returns:
            `str`:
                File type choice value
        """
        ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""

        # Check by extension first
        doc_exts = {"pdf", "doc", "docx", "txt", "md", "rtf"}
        image_exts = {"jpg", "jpeg", "png", "gif", "webp", "svg", "bmp"}
        video_exts = {"mp4", "mov", "avi", "mkv", "webm"}
        spreadsheet_exts = {"xls", "xlsx", "csv"}
        presentation_exts = {"ppt", "pptx"}
        code_exts = {"py", "js", "ts", "jsx", "tsx", "java", "c", "cpp", "h", "go", "rs", "rb", "php"}

        if ext in doc_exts:
            return File.FileType.DOCUMENT
        if ext in image_exts:
            return File.FileType.IMAGE
        if ext in video_exts:
            return File.FileType.VIDEO
        if ext in spreadsheet_exts:
            return File.FileType.SPREADSHEET
        if ext in presentation_exts:
            return File.FileType.PRESENTATION
        if ext in code_exts:
            return File.FileType.CODE

        # Fallback to mime type
        if mime_type.startswith("image/"):
            return File.FileType.IMAGE
        if mime_type.startswith("video/"):
            return File.FileType.VIDEO
        if mime_type.startswith("text/"):
            return File.FileType.DOCUMENT

        return File.FileType.OTHER


# ============ Combined Endpoints ============


@extend_schema_view(
    list=extend_schema(summary="Agent 列表", tags=["Agent 管理"]),
    retrieve=extend_schema(summary="Agent 详情", tags=["Agent 管理"]),
    create=extend_schema(summary="创建 Agent", tags=["Agent 管理"]),
    update=extend_schema(summary="更新 Agent", tags=["Agent 管理"]),
    partial_update=extend_schema(summary="部分更新 Agent", tags=["Agent 管理"]),
    destroy=extend_schema(summary="删除 Agent", tags=["Agent 管理"]),
)
class AgentViewSetExtended(AgentViewSet):
    """Extended AgentViewSet with detail panel endpoint."""

    @extend_schema(
        summary="Agent 详情面板数据",
        description="获取指定 Agent 在某项目中的完整详情面板数据，包含思考、任务项和协作记录。",
        tags=["Agent 详情"],
        responses={200: AgentDetailPanelSerializer},
    )
    @action(detail=True, methods=["get"], url_path="detail-panel")
    def detail_panel(self, request, pk=None):
        """Get complete detail panel data for an agent in a project."""
        agent = self.get_object()
        project_id = request.query_params.get("project")

        if not project_id:
            raise BusinessError(4990004, params={"field": "project"})

        try:
            project = Project.objects.get(id=project_id)
        except Project.DoesNotExist:
            raise BusinessError(4990003)

        thinking = AgentThinking.objects.filter(
            agent=agent, project=project
        ).first()
        task_items = AgentTaskItem.objects.filter(agent=agent, project=project)
        collaborations = AgentCollaboration.objects.filter(agent=agent, project=project)

        data = {
            "agent": agent,
            "thinking": thinking,
            "task_items": task_items,
            "collaborations": collaborations,
        }

        serializer = AgentDetailPanelSerializer(data)
        return Response(serializer.data)


def _get_latest_round(project):
    """Return the latest ExecutionRound of a project or None.

    Args:
        project (`Project`):
            The project to look up the latest execution round for.

    Returns:
        `ExecutionRound | None`:
            ``project.latest_execution_round_id`` resolved to a row when it
            still exists, otherwise the highest ``round_number`` row for the
            project. When that row is cancelled, the latest completed round
            from an earlier round number is returned instead so the
            lifecycle can expose its delivery for acceptance or continuation.
    """
    from execution.models import ExecutionRound

    round_obj = None
    if project.latest_execution_round_id:
        found = ExecutionRound.objects.filter(
            id=project.latest_execution_round_id,
            project=project,
        ).first()
        if found is not None:
            round_obj = found
    if round_obj is None:
        round_obj = (
            ExecutionRound.objects.filter(project=project)
            .order_by("-round_number", "-created_at")
            .first()
        )
    if round_obj is not None and round_obj.status == "cancelled":
        return (
            ExecutionRound.objects.filter(
                project=project,
                status="completed",
                round_number__lt=round_obj.round_number,
            )
            .order_by("-round_number", "-created_at")
            .first()
        ) or round_obj
    return round_obj


def _derive_lifecycle_stage(project, round_obj):
    """Map Project.phase + latest round state to the 5-stage lifecycle.

    Args:
        project (`Project`):
            The project whose lifecycle stage is being derived.
        round_obj (`ExecutionRound | None`):
            The latest execution round for the project, if any.

    Returns:
        `str`:
            One of ``ideate | clarify | execute | accept | deliver``.
    """
    # An active round always wins — a delivered project that fires a
    # continuation round must flip back to "execute" (P0 continuation),
    # and waiting_user renders in ExecuteStage (confirmation card).
    if round_obj is not None and round_obj.status in (
        "pending", "running", "waiting_user",
    ):
        return "execute"
    if project.phase == "delivery":
        return "deliver"
    if round_obj is not None and round_obj.status == "completed":
        if getattr(round_obj, "user_acceptance", "pending") == "accepted":
            return "deliver"
        return "accept"
    # Terminal rounds with no delivery must expose the clarification/retry
    # path.  Falling through to ``project.phase == working`` would render the
    # failed round as "AI 团队工作中" forever and leave no way to continue.
    if round_obj is not None and round_obj.status in ("failed", "cancelled"):
        return "clarify"
    if project.phase in ("team_building", "working"):
        return "execute"
    if project.phase == "conversation":
        return "clarify"
    return "ideate"


def _serialize_round_summary(round_obj):
    """Return a compact dict of the round for the lifecycle payload.

    Args:
        round_obj (`ExecutionRound | None`):
            The execution round to serialize.

    Returns:
        `dict | None`:
            Compact round summary, or ``None`` when ``round_obj`` is ``None``.
    """
    if round_obj is None:
        return None
    return {
        "id": str(round_obj.id),
        "status": round_obj.status,
        "execution_phase": round_obj.execution_phase,
        "round_number": round_obj.round_number,
        "started_at": round_obj.started_at.isoformat() if round_obj.started_at else None,
        "completed_at": round_obj.completed_at.isoformat() if round_obj.completed_at else None,
        "passed_requirements": round_obj.passed_requirements,
        "total_requirements": round_obj.total_requirements,
    }


def _estimate_eta_seconds(round_obj):
    """Estimate remaining seconds for an active round.

    Heuristic: 20 minutes per requirement, clamped to [1h, 4h] total,
    minus elapsed time since the round started; floored at 10 minutes so
    the UI never shows an implausible "almost done".

    Args:
        round_obj (`ExecutionRound | None`):
            The execution round to estimate remaining time for.

    Returns:
        `int | None`:
            Estimated remaining seconds, or ``None`` for finished/absent
            rounds or when ``started_at`` is unset.
    """
    if round_obj is None or round_obj.status not in ("pending", "running"):
        return None
    if round_obj.started_at is None:
        return None
    from django.utils import timezone

    total = max(round_obj.total_requirements or 0, 1)
    estimated_total = min(max(total * 1200, 3600), 14400)
    elapsed = (timezone.now() - round_obj.started_at).total_seconds()
    return int(max(estimated_total - elapsed, 600))


def _get_preview_url(round_obj):
    """Return the running PreviewSession url for the round, if any.

    Args:
        round_obj (`ExecutionRound | None`):
            The execution round whose preview session should be looked up.

    Returns:
        `str | None`:
            The preview URL when a preview session exists and is running,
            otherwise ``None``.
    """
    if round_obj is None:
        return None
    from execution.models import PreviewSession

    session = PreviewSession.objects.filter(execution_round=round_obj).first()
    if session is None:
        return None
    return session.preview_url or None


@extend_schema_view(
    list=extend_schema(summary="项目列表", tags=["项目"]),
    retrieve=extend_schema(summary="项目详情", tags=["项目"]),
    create=extend_schema(summary="创建项目", tags=["项目"]),
    update=extend_schema(summary="更新项目", tags=["项目"]),
    partial_update=extend_schema(
        summary="部分更新项目", tags=["项目"]
    ),
    destroy=extend_schema(summary="删除项目", tags=["项目"]),
)
class ProjectViewSetExtended(ProjectViewSet):
    """Extended ProjectViewSet with file tree endpoint."""

    @extend_schema(
        summary="项目生命周期聚合",
        description="""
        聚合 Project.phase/status/progress + 最新 ExecutionRound + PreviewSession,
        供前端 ProjectShell 驱动 ideate/clarify/execute/accept/deliver 五阶段展示。
        """,
        tags=["项目"],
    )
    @action(detail=True, methods=["get"], url_path="lifecycle")
    def lifecycle(self, request, pk=None):
        """Aggregate project lifecycle state for the ProjectShell frontend.

        Returns:
            `Response`:
                stage (ideate|clarify|execute|accept|deliver), project meta,
                latest execution round summary and preview url.
        """
        project = self.get_object()
        round_obj = _get_latest_round(project)
        return Response(
            {
                "project_id": project.id,
                "stage": _derive_lifecycle_stage(project, round_obj),
                "status": project.status,
                "phase": project.phase,
                "progress": project.progress,
                "artifact_type": project.artifact_type,
                "conversation_id": project.main_conversation_id,
                "round": _serialize_round_summary(round_obj),
                "preview_url": _get_preview_url(round_obj),
                "eta_seconds": _estimate_eta_seconds(round_obj),
            }
        )

    @extend_schema(
        summary="获取项目文件树",
        description="获取项目的完整文件夹 + 文件树结构。",
        tags=["文件管理"],
        responses={200: FileTreeSerializer},
    )
    @action(detail=True, methods=["get"], url_path="file-tree")
    def file_tree(self, request, pk=None):
        """Get complete file tree for a project.

        Combines data from:
        1. File/Folder models (legacy/manual uploads)
        2. ExecutionArtifact model (auto-generated from execution)
        """
        project = self.get_object()

        # Get root folders (no parent)
        root_folders = Folder.objects.filter(project=project, parent__isnull=True)
        # Get root files (no folder)
        root_files = File.objects.filter(project=project, folder__isnull=True)
        # Get total file count from File model
        total_files = File.objects.filter(project=project).count()

        # Also get files from ExecutionArtifact
        from execution.models import ExecutionArtifact
        artifacts = ExecutionArtifact.objects.filter(
            execution_round__project=project
        ).order_by('-updated_at')

        # Build artifact files list (convert to File-like structure)
        artifact_files = []
        artifact_folders = {}  # Track folders from artifact paths

        for artifact in artifacts:
            file_path = artifact.file_path or artifact.file_name
            if not file_path:
                continue

            # Parse path to extract folder structure
            parts = file_path.split('/')
            if len(parts) > 1:
                # Has folder structure
                folder_name = parts[0]
                if folder_name not in artifact_folders:
                    artifact_folders[folder_name] = {
                        'name': folder_name,
                        'files': [],
                    }
                artifact_folders[folder_name]['files'].append({
                    'id': str(artifact.id),
                    'name': '/'.join(parts[1:]),
                    'file_path': file_path,
                    'size_bytes': artifact.size_bytes or 0,
                    'artifact_type': artifact.artifact_type,
                    'language': artifact.language or '',
                    'created_at': artifact.created_at.isoformat() if artifact.created_at else None,
                    'updated_at': artifact.updated_at.isoformat() if artifact.updated_at else None,
                    'change_type': artifact.change_type,
                    'additions': artifact.additions,
                    'deletions': artifact.deletions,
                    'author_agent_name': artifact.author_agent_name,
                })
            else:
                # Root level file
                artifact_files.append({
                    'id': str(artifact.id),
                    'name': file_path,
                    'file_path': file_path,
                    'size_bytes': artifact.size_bytes or 0,
                    'artifact_type': artifact.artifact_type,
                    'language': artifact.language or '',
                    'created_at': artifact.created_at.isoformat() if artifact.created_at else None,
                    'updated_at': artifact.updated_at.isoformat() if artifact.updated_at else None,
                    'change_type': artifact.change_type,
                    'additions': artifact.additions,
                    'deletions': artifact.deletions,
                    'author_agent_name': artifact.author_agent_name,
                })

        # Combine counts
        total_artifacts = artifacts.count()
        combined_total = total_files + total_artifacts

        data = {
            "total_files": combined_total,
            "folders": root_folders,
            "root_files": root_files,
            # Include artifact data separately for frontend flexibility
            "artifact_folders": list(artifact_folders.values()),
            "artifact_files": artifact_files,
            "artifact_count": total_artifacts,
        }

        serializer = FileTreeSerializer(data)
        return Response(serializer.data)


@extend_schema_view(
    list=extend_schema(tags=["项目"], summary="项目决策列表"),
    retrieve=extend_schema(tags=["项目"], summary="项目决策详情"),
    create=extend_schema(tags=["项目"], summary="创建项目决策"),
    update=extend_schema(tags=["项目"], summary="更新项目决策"),
    partial_update=extend_schema(tags=["项目"], summary="部分更新项目决策"),
    destroy=extend_schema(tags=["项目"], summary="删除项目决策"),
)
class ProjectDecisionViewSet(viewsets.ModelViewSet):
    """ViewSet for project decisions.

    Provides CRUD operations for project-level technology and
    architecture decisions.

    Tenant-isolated through project relationship.

    Endpoints:
        GET /api/v1/decisions/                  - List all decisions
        GET /api/v1/decisions/{id}/             - Get decision details
        POST /api/v1/decisions/                 - Create new decision
        GET /api/v1/projects/{id}/decisions/    - List project decisions (via ProjectViewSet)
    """

    queryset = ProjectDecision.objects.all()
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]

    def get_serializer_class(self):
        if self.action == 'list':
            return ProjectDecisionListSerializer
        if self.action == 'create':
            return ProjectDecisionCreateSerializer
        return ProjectDecisionSerializer

    def get_queryset(self):
        qs = super().get_queryset()

        # Tenant isolation
        tenant = getattr(self.request, 'tenant', None)
        if tenant:
            qs = qs.filter(project__tenant=tenant)
        else:
            qs = qs.none()

        # Filter by project
        project_id = self.request.query_params.get('project')
        if project_id:
            qs = qs.filter(project_id=project_id)

        # Filter by category
        category = self.request.query_params.get('category')
        if category:
            qs = qs.filter(category=category)

        # Filter by active status (default: only active)
        include_inactive = self.request.query_params.get('include_inactive', 'false')
        if include_inactive.lower() != 'true':
            qs = qs.filter(is_active=True)

        # Filter by execution round
        round_id = self.request.query_params.get('execution_round')
        if round_id:
            qs = qs.filter(execution_round_id=round_id)

        return qs.select_related('project', 'made_by_agent', 'execution_round')


@extend_schema_view(
    list=extend_schema(tags=["文件管理"], summary="文件注册表列表"),
    retrieve=extend_schema(tags=["文件管理"], summary="文件注册表详情"),
    create=extend_schema(tags=["文件管理"], summary="创建文件注册表"),
    update=extend_schema(tags=["文件管理"], summary="更新文件注册表"),
    partial_update=extend_schema(tags=["文件管理"], summary="部分更新文件注册表"),
    destroy=extend_schema(tags=["文件管理"], summary="删除文件注册表"),
)
class ProjectFileRegistryViewSet(viewsets.ModelViewSet):
    """ViewSet for project file registry.

    Tenant-isolated through project relationship.
    """

    queryset = ProjectFileRegistry.objects.all()
    serializer_class = ProjectFileRegistrySerializer
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]

    def get_queryset(self):
        qs = super().get_queryset()

        # Tenant isolation
        tenant = getattr(self.request, 'tenant', None)
        if tenant:
            qs = qs.filter(project__tenant=tenant)
        else:
            qs = qs.none()

        # Filter by project
        project_id = self.request.query_params.get('project')
        if project_id:
            qs = qs.filter(project_id=project_id)

        return qs.select_related('project', 'created_by_agent')


@extend_schema(tags=["项目"], summary="获取项目上下文", methods=["GET"])
class ProjectContextView(APIView):
    """Get complete project context for agent prompts.

    GET /api/v1/projects/{id}/context/

    Returns all active decisions and file registry formatted
    for use in agent prompts.
    """

    permission_classes = [permissions.IsAuthenticatedOrReadOnly]

    def get(self, request, project_id):
        from django.shortcuts import get_object_or_404

        project = get_object_or_404(Project, pk=project_id)

        # Get active decisions
        decisions = ProjectDecision.objects.filter(
            project=project,
            is_active=True,
        ).select_related('made_by_agent').order_by('category', 'key')

        # Get file registry
        file_registry = ProjectFileRegistry.objects.filter(
            project=project,
        ).order_by('file_path')

        # Generate context for prompt (similar to AgentScope's get_context_for_prompt)
        context_lines = ["## 项目记忆 (Project Memory)", ""]

        if decisions.exists():
            context_lines.append(
                "以下是本项目已确定的技术决策和约束，**请务必遵循这些决策**，"
                "不要引入冲突的技术栈或库。"
            )
            context_lines.append("")

            # Group by category
            categories = {
                'tech_stack': "### 技术栈",
                'architecture': "### 架构决策",
                'api_design': "### API 设计",
                'component': "### 组件设计",
                'dependency': "### 依赖包",
                'constraint': "### 约束条件",
                'file_structure': "### 文件结构",
                'tooling': "### 开发工具",
            }

            for cat_key, header in categories.items():
                cat_decisions = [d for d in decisions if d.category == cat_key]
                if cat_decisions:
                    context_lines.append(header)
                    for d in cat_decisions:
                        context_lines.append(f"- **{d.key}**: {d.value}")
                        if d.description:
                            context_lines.append(f"  - {d.description}")
                    context_lines.append("")

            # Add file registry
            if file_registry.exists() and file_registry.count() <= 30:
                context_lines.append("### 已创建的文件")
                for f in file_registry:
                    context_lines.append(f"- `{f.file_path}`: {f.description}")
                context_lines.append("")
        else:
            context_lines.append("这是一个新项目，尚未做出任何技术决策。")
            context_lines.append("")

        context_for_prompt = "\n".join(context_lines)

        return Response({
            'decisions': ProjectDecisionListSerializer(decisions, many=True).data,
            'file_registry': ProjectFileRegistrySerializer(file_registry, many=True).data,
            'context_for_prompt': context_for_prompt,
        })


# ============ User Assistant Endpoints ============


class UserAssistantView(APIView):
    """API view for managing the current user's AA (Assistant Agent).

    Each user has exactly one AA that persists across all projects.
    The AA has its own memory and knowledge base, isolated from other users.

    Endpoints:
        GET /api/v1/assistant/ - Get current user's AA
        PUT /api/v1/assistant/ - Update AA configuration
    """

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        summary="获取当前用户的助手",
        description="获取当前已认证用户的 AA（助手 Agent）信息。",
        tags=["AI 助手"],
        responses={200: UserAssistantSerializer},
    )
    def get(self, request):
        """Get the current user's assistant."""
        assistant, created = UserAssistant.objects.get_or_create(user=request.user)
        if created:
            assistant.knowledge_collection = assistant.get_knowledge_collection_name()
            assistant.save(update_fields=['knowledge_collection'])

        serializer = UserAssistantSerializer(assistant)
        return Response(serializer.data)

    @extend_schema(
        summary="更新当前用户的助手",
        description="更新 AA 配置（名称、系统提示词、偏好设置等）。",
        tags=["AI 助手"],
        request=UserAssistantUpdateSerializer,
        responses={200: UserAssistantSerializer},
    )
    def put(self, request):
        """Update the current user's assistant."""
        assistant, _ = UserAssistant.objects.get_or_create(user=request.user)

        serializer = UserAssistantUpdateSerializer(assistant, data=request.data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return Response(UserAssistantSerializer(assistant).data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class UserAssistantMemoryView(APIView):
    """API view for managing user assistant memory.

    Endpoints:
        GET /api/v1/assistant/memory/ - Get conversation history
        POST /api/v1/assistant/memory/ - Add a memory entry
        DELETE /api/v1/assistant/memory/ - Clear memory (with filters)
    """

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        summary="获取助手记忆",
        description="""
        获取用户 AA 的对话历史和知识条目。

        查询参数：
        - entry_type：按类型过滤（conversation、summary、fact）
        - session_id：按会话 ID 过滤
        - limit：最多返回条目数（默认 100）
        - offset：跳过条目数
        """,
        tags=["AI 助手"],
        responses={200: AssistantMemoryListSerializer},
    )
    def get(self, request):
        """Get assistant memory entries."""
        assistant, _ = UserAssistant.objects.get_or_create(user=request.user)

        queryset = AssistantMemoryEntry.objects.filter(user_assistant=assistant)

        # Apply filters
        entry_type = request.query_params.get('entry_type')
        if entry_type:
            queryset = queryset.filter(entry_type=entry_type)

        session_id = request.query_params.get('session_id')
        if session_id:
            queryset = queryset.filter(session_id=session_id)

        # Pagination
        total_count = queryset.count()
        limit = int(request.query_params.get('limit', 100))
        offset = int(request.query_params.get('offset', 0))
        entries = queryset.order_by('-created_at')[offset:offset + limit]

        return Response({
            'total_count': total_count,
            'entries': AssistantMemoryEntrySerializer(entries, many=True).data,
        })

    @extend_schema(
        summary="添加记忆条目",
        description="新增一条记忆条目（对话消息或知识事实）。",
        tags=["AI 助手"],
        request=AssistantMemoryEntrySerializer,
        responses={201: AssistantMemoryEntrySerializer},
    )
    def post(self, request):
        """Add a new memory entry."""
        assistant, _ = UserAssistant.objects.get_or_create(user=request.user)

        serializer = AssistantMemoryEntrySerializer(data=request.data)
        if serializer.is_valid():
            serializer.save(user_assistant=assistant)
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @extend_schema(
        summary="清除记忆",
        description="""
        清除用户 AA 的记忆条目。

        查询参数：
        - session_id：仅清除该会话的条目
        - entry_type：仅清除该类型的条目
        - all：设为 'true' 则清除全部条目（需显式确认）
        """,
        tags=["AI 助手"],
        responses={200: {"type": "object", "properties": {"deleted_count": {"type": "integer"}}}},
    )
    def delete(self, request):
        """Clear memory entries."""
        assistant, _ = UserAssistant.objects.get_or_create(user=request.user)

        queryset = AssistantMemoryEntry.objects.filter(user_assistant=assistant)

        # Safety: require explicit 'all=true' or specific filters
        clear_all = request.query_params.get('all', 'false').lower() == 'true'
        session_id = request.query_params.get('session_id')
        entry_type = request.query_params.get('entry_type')

        if not clear_all and not session_id and not entry_type:
            raise BusinessError(4990004, params={"field": "session_id, entry_type"})

        if session_id:
            queryset = queryset.filter(session_id=session_id)
        if entry_type:
            queryset = queryset.filter(entry_type=entry_type)

        deleted_count, _ = queryset.delete()
        return Response({'deleted_count': deleted_count})


# ============ Design Session Endpoints ============


@extend_schema_view(
    list=extend_schema(summary="设计会话列表", tags=["设计"]),
    retrieve=extend_schema(summary="设计会话详情", tags=["设计"]),
    create=extend_schema(summary="创建设计会话", tags=["设计"]),
    update=extend_schema(summary="更新设计会话", tags=["设计"]),
    partial_update=extend_schema(
        summary="部分更新设计会话", tags=["设计"]
    ),
    destroy=extend_schema(summary="删除设计会话", tags=["设计"]),
)
class DesignSessionViewSet(TenantQuerySetMixin, viewsets.ModelViewSet):
    """ViewSet for DesignSession CRUD operations.

    Tenant-isolated through tenant relationship.

    Endpoints:
        GET /api/v1/design/sessions/                    - List sessions
        GET /api/v1/design/sessions/{id}/               - Get session details
        POST /api/v1/design/sessions/                   - Create session
        POST /api/v1/design/sessions/{id}/apply-op/     - Apply single operation
    """

    queryset = DesignSession.objects.all()
    permission_classes = [permissions.IsAuthenticated]
    filterset_fields = ["project", "conversation", "status"]

    def get_serializer_class(self):
        if self.action == "list":
            return DesignSessionListSerializer
        if self.action == "create":
            return DesignSessionCreateSerializer
        return DesignSessionSerializer

    def get_queryset(self):
        qs = super().get_queryset()

        # Filter by tenant
        tenant = getattr(self.request, "tenant", None)
        if tenant:
            qs = qs.filter(tenant=tenant)
        else:
            qs = qs.none()

        return qs.select_related("conversation", "project")

    def perform_create(self, serializer):
        """Set tenant on create."""
        tenant = getattr(self.request, "tenant", None)
        serializer.save(tenant=tenant)

    @extend_schema(
        summary="应用设计操作",
        description="""
        向会话应用单个设计操作。

        操作采用 JSON Lines 格式：
        - page_start: {"event":"page_start","page":{"id":"p1","name":"Page",...}}
        - element add: {"event":"element","op":"add","element":{...}}
        - element update: {"event":"element","op":"update","elementId":"e1","changes":{...}}
        - element delete: {"event":"element","op":"delete","elementId":"e1"}
        - page_end: {"event":"page_end","pageId":"p1"}
        - done: {"event":"done"}
        """,
        tags=["设计"],
        request=DesignOperationSerializer,
        responses={
            200: {
                "type": "object",
                "properties": {
                    "success": {"type": "boolean"},
                    "version": {"type": "integer"},
                    "error": {"type": "string"},
                },
            }
        },
    )
    @action(detail=True, methods=["post"], url_path="apply-op")
    def apply_operation(self, request, pk=None):
        """Apply a single design operation."""
        from .services.design.state_manager import DesignStateManager

        session = self.get_object()

        # Validate operation
        serializer = DesignOperationSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        # Apply operation
        manager = DesignStateManager(session)
        result = manager.apply_operation(request.data)

        if not result.success:
            return Response(
                {"success": False, "error": result.error, "version": session.version},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Save state
        manager.save()

        # Publish SSE event
        from observability.pubsub import publish_design_operation

        tenant = getattr(request, "tenant", None)
        if tenant:
            publish_design_operation(
                design_session_id=str(session.id),
                tenant_id=str(tenant.id),
                operation=request.data,
                version=session.version,
                project_id=str(session.project_id) if session.project_id else None,
            )

        return Response({"success": True, "version": session.version})

    @extend_schema(
        summary="后台设计生成",
        description="通知运行中的设计任务切换到后台模式继续执行。",
        tags=["设计"],
        responses={200: {"type": "object", "properties": {"ok": {"type": "boolean"}}}},
    )
    @action(detail=True, methods=["post"], url_path="background")
    def background(self, request, pk=None):
        """Move design generation to background."""
        from api.services.design.tools import _set_session_signal

        session = self.get_object()
        if session.status not in ("active", "generating"):
            return Response(
                {"ok": False, "error": f"Cannot background session in status '{session.status}'"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        _set_session_signal(str(session.id), "background")
        return Response({"ok": True})

    @extend_schema(
        summary="停止设计生成",
        description="通知运行中的设计任务停止执行。",
        tags=["设计"],
        responses={200: {"type": "object", "properties": {"ok": {"type": "boolean"}}}},
    )
    @action(detail=True, methods=["post"], url_path="stop")
    def stop(self, request, pk=None):
        """Stop design generation."""
        from api.services.design.tools import _set_session_signal

        session = self.get_object()
        if session.status not in ("active", "generating", "background"):
            return Response(
                {"ok": False, "error": f"Cannot stop session in status '{session.status}'"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        _set_session_signal(str(session.id), "stop")
        return Response({"ok": True})

    @extend_schema(
        summary="获取设计状态",
        description="获取会话当前的设计状态 JSON 数据。",
        tags=["设计"],
        responses={
            200: {
                "type": "object",
                "properties": {
                    "session_id": {"type": "string"},
                    "version": {"type": "integer"},
                    "state": {
                        "type": "object",
                        "properties": {
                            "pages": {"type": "array"},
                            "elements": {"type": "object"},
                        },
                    },
                },
            }
        },
    )
    @action(detail=True, methods=["get"], url_path="state")
    def get_state(self, request, pk=None):
        """Get the current design state."""
        session = self.get_object()
        return Response(
            {
                "session_id": str(session.id),
                "version": session.version,
                "state": session.current_state or {"pages": [], "elements": {}},
            }
        )

    @extend_schema(
        summary="生成 EPGZ 文件",
        description="根据当前设计状态生成 Pencil EPGZ 文件并上传至 S3。",
        tags=["设计"],
        responses={
            200: {
                "type": "object",
                "properties": {
                    "success": {"type": "boolean"},
                    "epgz_url": {"type": "string"},
                    "error": {"type": "string"},
                },
            }
        },
    )
    @action(detail=True, methods=["post"], url_path="generate-epgz")
    def generate_epgz(self, request, pk=None):
        """Generate EPGZ file and upload to S3."""
        from .services.design.pencil_generator import PencilGenerator
        from .services.s3_upload import upload_bytes_to_s3

        session = self.get_object()

        try:
            # Generate EPGZ
            generator = PencilGenerator()
            epgz_bytes = generator.generate_epgz(session.current_state or {})

            # Upload to S3
            s3_key = f"designs/{session.project_id}/{session.id}.epgz"
            url = upload_bytes_to_s3(
                epgz_bytes,
                s3_key,
                content_type="application/gzip",
            )

            if url:
                session.epgz_s3_key = s3_key
                session.epgz_url = url
                session.save(update_fields=["epgz_s3_key", "epgz_url", "updated_at"])

                return Response({"success": True, "epgz_url": url})
            else:
                return Response(
                    {"success": False, "error": "Failed to upload to S3"},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )

        except Exception as e:
            return Response(
                {"success": False, "error": str(e)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


# ============ Ticket Endpoints ============


class TicketViewSet(viewsets.GenericViewSet):
    """ViewSet for user feedback tickets.

    Provides ticket creation with presigned S3 upload URL
    and upload confirmation.

    Endpoints:
        POST /api/v1/tickets/                       - Create ticket + get presigned URL
        POST /api/v1/tickets/{id}/confirm-upload/    - Confirm upload completed
    """

    queryset = Ticket.objects.all()
    serializer_class = TicketSerializer
    permission_classes = [permissions.IsAuthenticated]
    lookup_field = 'pk'

    @extend_schema(
        summary="创建工单并获取上传 URL",
        description="创建用户反馈工单，返回截图上传的预签名 URL。",
        tags=["工单"],
        request=TicketCreateSerializer,
        responses={
            201: {
                "type": "object",
                "properties": {
                    "ticket_id": {"type": "string"},
                    "upload_url": {"type": "string"},
                    "s3_key": {"type": "string"},
                },
            }
        },
    )
    def create(self, request):
        """Create a feedback ticket and return presigned URL for screenshot upload."""
        from .services.s3_upload import (
            generate_ticket_key,
            generate_presigned_upload_url,
        )

        serializer = TicketCreateSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        data = serializer.validated_data

        # Create ticket record
        ticket = Ticket.objects.create(
            user=request.user,
            description=data.get('description', ''),
            metadata=data.get('metadata', {}),
        )

        # Generate S3 key and presigned URL
        s3_key = generate_ticket_key(
            user_id=request.user.id,
            ticket_id=str(ticket.id),
            filename=data['filename'],
        )
        upload_url = generate_presigned_upload_url(s3_key, data['content_type'])

        if not upload_url:
            ticket.delete()
            raise BusinessError(5040003)

        # Save s3_key to ticket
        ticket.s3_key = s3_key
        ticket.save(update_fields=['s3_key'])

        return Response(
            {
                "ticket_id": str(ticket.id),
                "upload_url": upload_url,
                "s3_key": s3_key,
            },
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(
        summary="确认工单截图上传",
        description="确认截图已成功上传至 S3，更新工单状态和文件 URL。",
        tags=["工单"],
        responses={
            200: {
                "type": "object",
                "properties": {
                    "ticket_id": {"type": "string"},
                    "file_url": {"type": "string"},
                    "status": {"type": "string"},
                },
            }
        },
    )
    @action(detail=True, methods=["post"], url_path="confirm-upload")
    def confirm_upload(self, request, pk=None):
        """Confirm that screenshot upload to S3 has completed."""
        from .services.s3_upload import check_file_exists, get_file_url

        try:
            ticket = Ticket.objects.get(pk=pk, user=request.user)
        except Ticket.DoesNotExist:
            raise BusinessError(4990003)

        if not ticket.s3_key:
            raise BusinessError(4990005, params={"detail": "No upload in progress"})

        # Verify file exists in S3
        if not check_file_exists(ticket.s3_key):
            raise BusinessError(5040003)

        # Update ticket with file URL and status
        file_url = get_file_url(ticket.s3_key) or ''
        ticket.file_url = file_url
        ticket.status = Ticket.Status.UPLOADED
        ticket.save(update_fields=['file_url', 'status', 'updated_at'])

        return Response({
            "ticket_id": str(ticket.id),
            "file_url": file_url,
            "status": ticket.status,
        })


# ============ Notifications ============


@extend_schema_view(
    list=extend_schema(tags=["通知"], summary="通知列表"),
    retrieve=extend_schema(tags=["通知"], summary="通知详情"),
    partial_update=extend_schema(tags=["通知"], summary="更新通知"),
    destroy=extend_schema(tags=["通知"], summary="删除通知"),
)
class NotificationViewSet(viewsets.ModelViewSet):
    """User notification management.

    list:
        GET /api/v1/notifications/ - List current user's notifications.
        Supports ?is_read=true/false filter.
    retrieve:
        GET /api/v1/notifications/{id}/ - Get a single notification.
    partial_update:
        PATCH /api/v1/notifications/{id}/ - Mark as read (is_read=true).
    destroy:
        DELETE /api/v1/notifications/{id}/ - Delete a notification.

    Custom actions:
        POST /api/v1/notifications/mark-all-read/ - Mark all as read.
        GET /api/v1/notifications/unread-count/ - Get unread count.
    """

    serializer_class = NotificationSerializer
    permission_classes = [permissions.IsAuthenticated]
    lookup_field = 'pk'
    http_method_names = ['get', 'patch', 'delete', 'head', 'options']
    queryset = Notification.objects.none()  # placeholder for drf-spectacular schema generation

    def get_queryset(self):
        """Return notifications for the current user only."""
        if getattr(self, 'swagger_fake_view', False):
            return Notification.objects.none()
        qs = Notification.objects.filter(recipient=self.request.user)
        is_read = self.request.query_params.get('is_read')
        if is_read is not None:
            qs = qs.filter(is_read=is_read.lower() == 'true')
        return qs

    def perform_update(self, serializer):
        """Auto-set read_at when marking as read."""
        from django.utils import timezone

        instance = serializer.save()
        if instance.is_read and not instance.read_at:
            instance.read_at = timezone.now()
            instance.save(update_fields=['read_at'])

    @extend_schema(
        summary="全部标记为已读",
        description="将当前用户的所有未读通知标记为已读。",
        tags=["通知"],
        responses={200: {"type": "object", "properties": {"updated": {"type": "integer"}}}},
    )
    @action(detail=False, methods=['post'], url_path='mark-all-read')
    def mark_all_read(self, request):
        """Mark all unread notifications as read."""
        from api.services.notification_service import mark_all_read

        updated = mark_all_read(request.user.id)
        return Response({"updated": updated})

    @extend_schema(
        summary="获取未读通知数量",
        description="返回当前用户的未读通知条数。",
        tags=["通知"],
        responses={200: {"type": "object", "properties": {"count": {"type": "integer"}}}},
    )
    @action(detail=False, methods=['get'], url_path='unread-count')
    def unread_count(self, request):
        """Return the number of unread notifications."""
        from api.services.notification_service import get_unread_count

        count = get_unread_count(request.user.id)
        return Response({"count": count})


# ============ Coupling Estimator Endpoint ============


class CouplingEstimateView(APIView):
    """Predict project Tier (S/A/B/C) from a natural-language requirement.

    Used by the homepage to tell the user, before they invest agent
    resources, whether HiveCore is likely to converge their project to
    ≥90%, and if not, what to split.

    Backed by ``orchestration._coupling_estimator.estimate``. Empirical
    accuracy: 4/7 completely correct + 3/7 within ±1 tier (100%
    acceptable) on historical projects 323/335/516/491/484/401/482.

    Endpoints:
        POST /api/v1/intent/coupling-estimate/
            Body: {"requirement_text": "..."}
            Response: estimate dict (see ``_coupling_estimator``).
    """

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        summary="评估项目耦合度与收敛预期",
        description=(
            "根据自然语言需求文字预测项目的 Tier 分级 (S/A/B/C)、"
            "项目类型 (archetype)、共享中枢文件、收敛预期和拆分建议。"
            "在主页让用户提交需求前先得到一个'能否收敛 90%'的判断。"
        ),
        tags=["AI 助手"],
        request={
            "application/json": {
                "type": "object",
                "required": ["requirement_text"],
                "properties": {
                    "requirement_text": {
                        "type": "string",
                        "description": "User-submitted requirement text",
                    },
                },
            },
        },
        responses={
            200: {
                "type": "object",
                "properties": {
                    "project_archetype": {"type": "string"},
                    "tier": {"type": "string"},
                    "expected_convergence": {"type": "string"},
                    "true_conflict_centrals": {"type": "array"},
                    "req_count": {"type": "integer"},
                    "split_recommendations": {"type": "array"},
                    "reasoning": {"type": "string"},
                    "elapsed_s": {"type": "number"},
                    "usage": {"type": "object"},
                },
            },
        },
    )
    def post(self, request):
        """Run the coupling estimator on the given requirement text."""
        from orchestration._coupling_estimator import estimate_sync

        text = (request.data or {}).get("requirement_text") or ""
        if not text.strip():
            return Response(
                {"error": "requirement_text must be non-empty"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            result = estimate_sync(text)
        except ValueError as exc:
            return Response(
                {"error": str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except Exception as exc:
            import logging
            logging.getLogger(__name__).exception(
                "coupling_estimator failed",
            )
            return Response(
                {"error": f"estimator failed: {exc}"},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        return Response(result)


from observability.pubsub import _get_redis_client  # noqa: E402


class AcceptanceEventsView(APIView):
    """Backfill endpoint for AcceptanceDrawer.

    Reads the Redis history list ``stream_events:{round_id}`` and returns
    events whose ``data.node_id == 'accept-main'`` and ``data.inner_round_number``
    matches the query.
    """

    def get(self, request, round_id):
        """Return filtered acceptance events from Redis history.

        Args:
            request (`Request`):
                DRF request; honours ``?inner_round=<int>`` query param.
            round_id (`str`):
                The execution round identifier (UUID or arbitrary string).

        Returns:
            `Response`:
                JSON ``{"events": [...]}`` where each item is a parsed
                event dict with ``data.node_id == 'accept-main'`` and
                ``data.inner_round_number == inner_round``.
        """
        try:
            inner_round = int(request.query_params.get("inner_round", "1"))
        except (TypeError, ValueError):
            inner_round = 1

        client = _get_redis_client()
        if client is None:
            return Response({"events": []})

        try:
            raw = client.lrange(f"stream_events:{round_id}", 0, -1)
        except Exception:
            return Response({"events": []})

        events = []
        for payload in raw:
            try:
                msg = json.loads(payload)
            except (TypeError, ValueError):
                continue
            data = msg.get("data", {}) or {}
            if data.get("node_id") != "accept-main":
                continue
            if int(data.get("inner_round_number") or 1) != inner_round:
                continue
            events.append(msg)
        return Response({"events": events})
