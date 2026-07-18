"""
Observability views for agentscope integration.

Provides:
1. Ingest APIs for agentscope to push data
2. Query APIs for frontend to retrieve data
3. SSE stream for real-time updates
"""

import json
import logging
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings

from drf_spectacular.utils import extend_schema, extend_schema_view, OpenApiParameter

from observability.pubsub import _extract_user_friendly_message

logger = logging.getLogger(__name__)
from django.db.models import Sum, Avg, Count, Q
from django.db.models.functions import TruncHour, TruncDay
from django.utils import timezone
from datetime import timedelta

from rest_framework import viewsets, status
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated, AllowAny, BasePermission

from core._exceptions import BusinessError


class IsAuthenticatedOrAPIKey(BasePermission):
    """Allow access if user is authenticated OR has valid API key."""

    def has_permission(self, request, view):
        # Check if authenticated via JWT
        if request.user and request.user.is_authenticated:
            return True
        # Check if has tenant (via API key)
        if hasattr(request, 'tenant') and request.tenant:
            return True
        return False

from tenants.mixins import TenantQuerySetMixin
from .models import UsageRecord, ExecutionRecord, TimelineEvent
from .serializers import (
    UsageRecordSerializer, UsageRecordIngestSerializer,
    ExecutionRecordSerializer, ExecutionRecordIngestSerializer,
    TimelineEventSerializer, TimelineEventIngestSerializer,
    ExecutionLogIngestSerializer,
)


# =============================================================================
# Ingest APIs (for agentscope)
# =============================================================================

@extend_schema(
    tags=["可观测性 - 数据上报"],
    summary="上报用量数据",
    description="AgentScope 上报 LLM Token 用量记录。需通过 X-API-Key 请求头传入租户 API 密钥。",
)
class IngestUsageView(APIView):
    """Ingest token usage data from agentscope.

    POST /api/v1/observability/ingest/usage/

    Headers:
        X-API-Key: hc_xxxxx

    Body:
        {
            "timestamp": "2024-01-01T00:00:00Z",
            "agentscope_project_id": "proj-123",
            "agentscope_agent_id": "agent-456",
            "agent_name": "Strategy Agent",
            "model_name": "gpt-4",
            "input_tokens": 100,
            "output_tokens": 50,
            "total_tokens": 150,
            "cost_usd": 0.01,
            "duration_ms": 1500
        }
    """

    # Allow API key auth (no user required)
    permission_classes = [AllowAny]

    def post(self, request):
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            return Response(
                {'error': 'Invalid or missing API key'},
                status=status.HTTP_401_UNAUTHORIZED
            )

        serializer = UsageRecordIngestSerializer(data=request.data)
        if not serializer.is_valid():
            logger.warning(f"[IngestUsage] Validation failed: {serializer.errors}, data={request.data}")
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        data = serializer.validated_data

        # Map agentscope_project_id to Django Project (if it's a valid ID)
        django_project = None
        agentscope_project_id = data.get('agentscope_project_id', '')
        if agentscope_project_id:
            try:
                from api.models import Project
                # Try to find a Django Project with matching ID
                django_project = Project.objects.filter(id=agentscope_project_id).first()
            except Exception:
                # If lookup fails, continue without project reference
                pass

        # Create usage record
        # Convert cost_usd to Decimal with proper rounding for DecimalField
        cost_usd_decimal = Decimal(str(data['cost_usd'])).quantize(
            Decimal('0.000001'), rounding=ROUND_HALF_UP
        )
        # Clamp to max value (max_digits=10, decimal_places=6 => max 9999.999999)
        if cost_usd_decimal > Decimal('9999.999999'):
            cost_usd_decimal = Decimal('9999.999999')

        usage = UsageRecord.objects.create(
            tenant=tenant,
            project=django_project,  # Link to Django Project if found
            timestamp=data['timestamp'],
            agentscope_project_id=data['agentscope_project_id'],
            agentscope_agent_id=data['agentscope_agent_id'],
            agent_name=data['agent_name'],
            model_name=data['model_name'],
            input_tokens=data['input_tokens'],
            output_tokens=data['output_tokens'],
            total_tokens=data['total_tokens'],
            cost_usd=cost_usd_decimal,
            duration_ms=data['duration_ms'],
            span_id=data.get('span_id', ''),
        )

        # Deduct from wallet (cost is already in CNY from pricing)
        if cost_usd_decimal > 0:
            try:
                from tenants.wallet import deduct_for_usage
                deduct_for_usage(
                    tenant=tenant,
                    amount=cost_usd_decimal,
                    usage_record=usage,
                    description=f"LLM: {data['model_name']} ({data['total_tokens']} tokens)",
                )
            except Exception as e:
                logger.warning(f"[IngestUsage] Wallet deduction failed: {e}")

        # Publish SSE event with progress to execution channel
        self._publish_sse(request, tenant, usage)

        return Response({'status': 'ok', 'id': str(usage.id)}, status=status.HTTP_201_CREATED)

    def _publish_sse(self, request, tenant, usage):
        """Publish progress event with updated stats to execution SSE channel.
        
        This is called after each LLM call to update token/cost stats in real-time.
        """
        try:
            import redis
            redis_url = getattr(settings, 'REDIS_URL', None)
            if not redis_url:
                return
            
            r = redis.from_url(redis_url)
            
            # 1. 发布原始 usage 事件到 sse channel（保持兼容）
            from observability.centrifugo import make_channel
            r.publish(make_channel("sse", str(tenant.id)), json.dumps({
                'type': 'usage',
                'data': {
                    'id': str(usage.id),
                    'agent_name': usage.agent_name,
                    'total_tokens': usage.total_tokens,
                    'cost_usd': float(usage.cost_usd),
                }
            }))
            
            # 2. 如果有 execution_round_id，发布 progress 事件到 execution:{id}
            execution_round_id = request.headers.get('X-Execution-Round', '')
            if execution_round_id:
                project_id = usage.agentscope_project_id
                if project_id:
                    # 获取该项目的累计统计
                    stats = UsageRecord.objects.filter(
                        agentscope_project_id=project_id
                    ).aggregate(
                        total_tokens=Sum('total_tokens'),
                        total_cost=Sum('cost_usd'),
                        total_calls=Count('id'),
                    )
                    
                    total_tokens = stats['total_tokens'] or 0
                    total_cost = float(stats['total_cost'] or 0)
                    total_calls = stats['total_calls'] or 0

                    # 发布 progress 事件（使用 'type' 而非 'event' 以匹配 _redis_stream 期望的格式）
                    channel = make_channel("execution", execution_round_id)
                    progress_data = {
                        'type': 'execution_progress',
                        'data': {
                            'execution_round_id': execution_round_id,
                            'status': 'running',
                            'phase': 'executing',
                            'total_tokens': total_tokens,
                            'total_cost_usd': total_cost,
                            'total_llm_calls': total_calls,
                            'message': f'LLM call: +{usage.total_tokens} tokens',
                        }
                    }
                    r.publish(channel, json.dumps(progress_data))
                    logger.info(f"[IngestUsage] Published progress to {channel}: tokens={total_tokens}, cost={total_cost}")
        except Exception as e:
            logger.warning(f"[IngestUsage] Failed to publish SSE: {e}")
            pass


@extend_schema(
    tags=["可观测性 - 数据上报"],
    summary="上报执行记录",
    description="AgentScope 上报 Agent 执行状态记录（创建或更新）。需通过 X-API-Key 请求头传入租户 API 密钥。",
)
class IngestExecutionView(APIView):
    """Ingest agent execution data from agentscope.

    POST /api/v1/observability/ingest/execution/
    """

    permission_classes = [AllowAny]

    def post(self, request):
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            return Response(
                {'error': 'Invalid or missing API key'},
                status=status.HTTP_401_UNAUTHORIZED
            )

        serializer = ExecutionRecordIngestSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        data = serializer.validated_data
        execution_id = data['execution_id']

        # Map agentscope_project_id to Django Project (if it's a valid ID)
        django_project = None
        agentscope_project_id = data.get('agentscope_project_id', '')
        if agentscope_project_id:
            try:
                from api.models import Project
                # Try to find a Django Project with matching ID
                django_project = Project.objects.filter(id=agentscope_project_id).first()
            except Exception:
                # If lookup fails, continue without project reference
                pass

        # Update or create execution record
        # Convert total_cost_usd to Decimal with proper rounding for DecimalField
        total_cost_decimal = Decimal(str(data.get('total_cost_usd', 0))).quantize(
            Decimal('0.000001'), rounding=ROUND_HALF_UP
        )
        if total_cost_decimal > Decimal('9999.999999'):
            total_cost_decimal = Decimal('9999.999999')

        execution, created = ExecutionRecord.objects.update_or_create(
            execution_id=execution_id,
            defaults={
                'tenant': tenant,
                'project': django_project,  # Link to Django Project if found
                'agentscope_project_id': data['agentscope_project_id'],
                'agentscope_agent_id': data['agentscope_agent_id'],
                'agent_name': data['agent_name'],
                'node_id': data.get('node_id', ''),
                'round_index': data.get('round_index', 0),
                'start_time': data['start_time'],
                'end_time': data.get('end_time'),
                'duration_ms': data.get('duration_ms'),
                'status': data.get('status', 'running'),
                'content': data.get('content', ''),
                'error_message': data.get('error_message', ''),
                'llm_calls': data.get('llm_calls', 0),
                'total_tokens': data.get('total_tokens', 0),
                'total_cost_usd': total_cost_decimal,
            }
        )

        # Publish SSE event
        self._publish_sse(tenant, 'execution', {
            'execution_id': execution_id,
            'agent_name': execution.agent_name,
            'status': execution.status,
            'round_index': execution.round_index,
        })

        return Response(
            {'status': 'ok', 'id': str(execution.id), 'created': created},
            status=status.HTTP_201_CREATED
        )

    def _publish_sse(self, tenant, event_type, data):
        try:
            import redis
            redis_url = getattr(settings, 'REDIS_URL', None)
            if redis_url:
                r = redis.from_url(redis_url)
                from observability.centrifugo import make_channel
                r.publish(make_channel("sse", str(tenant.id)), json.dumps({
                    'type': event_type,
                    'data': data
                }))
        except Exception:
            pass


@extend_schema(
    tags=["可观测性 - 数据上报"],
    summary="上报时间线事件",
    description="AgentScope 上报执行过程中的时间线事件，消息将自动提取用户友好文本。需通过 X-API-Key 请求头传入租户 API 密钥。",
)
class IngestTimelineView(APIView):
    """Ingest timeline event from agentscope.

    POST /api/v1/observability/ingest/timeline/
    """

    permission_classes = [AllowAny]

    def post(self, request):
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            return Response(
                {'error': 'Invalid or missing API key'},
                status=status.HTTP_401_UNAUTHORIZED
            )

        serializer = TimelineEventIngestSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        data = serializer.validated_data

        # 从 Requirement 字符串中提取用户友好的消息
        raw_message = data.get('message', '')
        friendly_message = _extract_user_friendly_message(raw_message) if raw_message else ''

        event = TimelineEvent.objects.create(
            tenant=tenant,
            event_type=data['event_type'],
            agentscope_project_id=data.get('project_id', ''),
            agentscope_agent_id=data.get('agent_id', ''),
            node_id=data.get('node_id', ''),
            message=friendly_message,
            metadata=data.get('metadata', {}),
        )

        # Dual-write: snapshot tables (AgentThinking / AgentCollaboration /
        # AgentTaskItem) so the RoundTable REST view doesn't have to read
        # raw TimelineEvent. This is the SAME write that
        # `_ingest_observability_jsonl` does at round-end, but here it
        # runs per-event so live state stays current during the round.
        try:
            self._dual_write_snapshot(
                event_type=event.event_type,
                project_id_str=data.get('project_id', ''),
                agent_id=data.get('agent_id', ''),
                message=friendly_message or raw_message,
                metadata=data.get('metadata', {}),
            )
        except Exception as exc:
            logger.debug(
                "[IngestTimeline] snapshot dual-write failed: %s", exc,
            )

        # Publish SSE event(s).
        #
        # Historical behavior collapsed every ingested timeline event into a
        # single ``type=timeline`` SSE on the tenant-only channel. That meant
        # the frontend's ``execution:{round_id}`` subscription (where
        # useRoundTableData listens) never saw ``task_board_updated`` or
        # ``topology_update`` events even though the ECI orchestrator dual-
        # writes them through this endpoint on every task lifecycle step. The
        # WorkSpace task board sat at 0/0/0 the entire round because the only
        # SSE that could trigger ``setTaskItems`` refetch was being dropped on
        # the floor. See ``feedback_eci_bundle_deploy`` for the broader
        # ECS-vs-ECI runtime split.
        execution_round_id = (
            data.get('execution_round_id')
            or (data.get('metadata') or {}).get('execution_round_id')
            or ''
        )
        project_id = data.get('project_id') or ''
        sse_payload = {
            **(data.get('metadata') or {}),
            'agent_id': event.agentscope_agent_id,
            'node_id': event.node_id,
            'message': event.message,
        }
        try:
            from observability.pubsub import publish_event
            # Forward as the actual event_type so the frontend handlers
            # (task_board_updated / topology_update / decision / ...) fire on
            # the execution-scoped channel they already listen to.
            publish_event(
                tenant_id=str(tenant.id),
                event_type=event.event_type,
                data=sse_payload,
                project_id=project_id or None,
                execution_round_id=execution_round_id or None,
            )
        except Exception as exc:
            logger.debug(
                "[IngestTimeline] failed to forward as %s event: %s",
                event.event_type, exc,
            )

        # Keep the legacy generic ``timeline`` SSE for any consumer that
        # was depending on the catch-all stream. New code should subscribe
        # to the specific event_type emitted above.
        self._publish_sse(tenant, 'timeline', {
            'event_type': event.event_type,
            'agent_id': event.agentscope_agent_id,
            'message': event.message,
        })

        return Response({'status': 'ok', 'id': str(event.id)}, status=status.HTTP_201_CREATED)

    def _dual_write_snapshot(
        self,
        event_type: str,
        project_id_str: str,
        agent_id: str,
        message: str,
        metadata: dict,
    ) -> None:
        """Route TimelineEvent into AgentThinking / AgentCollaboration /
        AgentTaskItem based on event_type.

        ``agent_id`` may legitimately be empty for collaboration-style events
        (the sender ID lives in ``metadata.sender_agent_id`` instead) — the
        per-branch logic handles that. Only ``project_id_str`` is mandatory.
        """
        if not project_id_str:
            return
        try:
            project_id = int(project_id_str)
        except (TypeError, ValueError):
            return

        from observability.pubsub import (
            _save_agent_thinking,
            _save_agent_collaboration,
            _save_agent_task_item,
            _save_project_decision,
            _save_topology_snapshot,
            _apply_topology_update,
            _save_execution_phase,
        )

        if event_type in ("agent_thinking", "thinking"):
            agent_name = agent_id or metadata.get("agent_name") or ""
            if not agent_name:
                return
            content = (
                metadata.get("thinking_content")
                or metadata.get("content")
                or message
            )
            _save_agent_thinking(
                project_id=project_id,
                agent_name=agent_name,
                content=content or "",
                event_type=metadata.get("thinking_type", "reasoning"),
            )
        elif event_type in ("collaboration_message", "artifact_shared"):
            sender = metadata.get("sender_agent_id") or agent_id
            if not sender:
                return
            content = metadata.get("content") or message or ""
            _save_agent_collaboration(
                project_id=project_id,
                agent_name=sender,
                content=content,
                event_type=metadata.get("msg_type", "broadcast"),
                inner_round_number=int(
                    metadata.get("inner_round_number") or 1
                ),
                tag=metadata.get("tag", "discussion"),
                phase=metadata.get("phase", ""),
            )
        elif event_type in ("task_board", "task_board_updated"):
            tasks = metadata.get("tasks") or []
            agent_name = agent_id or metadata.get("agent_name") or ""
            if not agent_name:
                return
            inner_round = int(metadata.get("inner_round_number") or 1)
            for t in tasks:
                if not isinstance(t, dict):
                    continue
                raw_status = (t.get("status") or "pending").lower()
                progress = t.get("progress")
                if progress is None:
                    progress = (
                        100 if raw_status == "completed"
                        else 50 if raw_status in ("in_progress", "running") else 0
                    )
                _save_agent_task_item(
                    project_id=project_id,
                    agent_name=agent_name,
                    task_content=t.get("description", ""),
                    phase=raw_status,
                    progress_percent=int(progress),
                    duration_minutes=t.get("duration_minutes"),
                    started_at=t.get("started_at"),
                    completed_at=t.get("completed_at"),
                    task_uid=t.get("task_uid"),
                    inner_round_number=inner_round,
                )
        elif event_type in ("agent_start", "agent_started"):
            # Treat the agent-start "task" as a thinking-style first message
            # so the agent card has at least one entry before real thoughts arrive.
            agent_name = agent_id or metadata.get("agent_name") or ""
            if not agent_name:
                return
            task = metadata.get("task") or message
            if task:
                _save_agent_thinking(
                    project_id=project_id,
                    agent_name=agent_name,
                    content=str(task)[:2000],
                    event_type="task_received",
                )
        elif event_type == "decision":
            # R2/R3 圆桌共识产出的决策。metadata 形状:
            #   {category, key, value, description?, round_index?,
            #    execution_round_id?, made_by_agent_name?}
            _save_project_decision(
                project_id=project_id,
                category=metadata.get("category", ""),
                key=metadata.get("key", ""),
                value=metadata.get("value", "") or message or "",
                description=metadata.get("description", ""),
                made_by_agent_name=(
                    metadata.get("made_by_agent_name") or agent_id
                ),
                round_index=int(metadata.get("round_index", 0) or 0),
                execution_round_id=metadata.get("execution_round_id"),
            )
        elif event_type == "topology_init":
            # ContainerOrchestrator pushes its built topology snapshot
            # (pipeline + requirements + edges + progress) here so the
            # REST endpoint can serve it without rebuilding from the
            # legacy ``task_graph_state`` field (which the new orchestrator
            # never populates). Stored under
            # ``ExecutionProgress.topology_state['snapshot']``;
            # ``ExecutionTopologyView`` prefers this when present.
            _save_topology_snapshot(
                execution_round_id=metadata.get("execution_round_id"),
                snapshot=metadata.get("snapshot") or {},
            )
        elif event_type == "topology_update":
            # Incremental node state update — apply to the cached snapshot
            # in-place so subsequent REST reads reflect the latest status
            # without waiting for a full re-init.
            _apply_topology_update(
                execution_round_id=metadata.get("execution_round_id"),
                update=metadata.get("update") or {},
                progress=metadata.get("progress"),
            )
        elif event_type == "execution_progress":
            # ContainerOrchestrator emits on_progress(phase=...) at every
            # round-table phase transition (consensus_r1...r5) and execution
            # phase change (executing / merging / uploading / acceptance).
            # Persist the latest phase so the V2 RoundTable page can show
            # the right stage without depending on the transient SSE buffer.
            _save_execution_phase(
                execution_round_id=metadata.get("execution_round_id"),
                phase=metadata.get("phase") or "",
                current_agent=metadata.get("current_agent") or "",
                current_task=metadata.get("current_task") or "",
                progress_percent=metadata.get("progress_percent"),
                inner_round_number=metadata.get("inner_round_number"),
            )

    def _publish_sse(self, tenant, event_type, data):
        try:
            import redis
            redis_url = getattr(settings, 'REDIS_URL', None)
            if redis_url:
                r = redis.from_url(redis_url)
                from observability.centrifugo import make_channel
                r.publish(make_channel("sse", str(tenant.id)), json.dumps({
                    'type': event_type,
                    'data': data
                }))
        except Exception:
            pass


@extend_schema(
    tags=["可观测性 - 数据上报"],
    summary="上报决策记录",
    description=(
        "AgentScope 上报项目技术决策，包括技术栈、架构、API 设计等类别。"
        "若同一 category+key 已存在活跃决策，将自动将其标记为被覆盖。"
        "需通过 X-API-Key 请求头传入租户 API 密钥。"
    ),
)
class IngestDecisionView(APIView):
    """Ingest project decision from agentscope.

    POST /api/v1/observability/ingest/decision/

    Headers:
        X-API-Key: hc_xxxxx

    Body:
        {
            "project_id": 1,
            "execution_round_id": "uuid-string",  // optional
            "category": "tech_stack",
            "key": "frontend_framework",
            "value": "Vue 3",
            "description": "Using Vue 3 with Composition API",
            "made_by_agent_name": "scaffold-agent",
            "round_index": 0
        }

    Categories: tech_stack, architecture, file_structure, api_design,
                component, constraint, dependency, tooling
    """

    permission_classes = [AllowAny]

    def post(self, request):
        from api.models import Project, Agent, ProjectDecision

        tenant = getattr(request, 'tenant', None)
        if not tenant:
            return Response(
                {'error': 'Invalid or missing API key'},
                status=status.HTTP_401_UNAUTHORIZED
            )

        # Validate required fields
        required = ['project_id', 'category', 'key', 'value']
        for field in required:
            if field not in request.data:
                return Response(
                    {'error': f'Missing required field: {field}'},
                    status=status.HTTP_400_BAD_REQUEST
                )

        data = request.data

        # Get project
        try:
            project = Project.objects.get(id=data['project_id'])
        except Project.DoesNotExist:
            return Response(
                {'error': f'Project {data["project_id"]} not found'},
                status=status.HTTP_404_NOT_FOUND
            )

        # Get execution round if provided
        execution_round = None
        if data.get('execution_round_id'):
            from execution.models import ExecutionRound
            try:
                execution_round = ExecutionRound.objects.get(id=data['execution_round_id'])
            except ExecutionRound.DoesNotExist:
                pass

        # Get agent if name provided
        agent = None
        agent_name = data.get('made_by_agent_name', '')
        if agent_name:
            agent = Agent.objects.filter(name=agent_name).first()

        # Check for existing active decision with same category+key
        existing = ProjectDecision.objects.filter(
            project=project,
            category=data['category'],
            key=data['key'],
            is_active=True,
        ).first()

        # Create new decision
        decision = ProjectDecision.objects.create(
            project=project,
            execution_round=execution_round,
            category=data['category'],
            key=data['key'],
            value=data['value'],
            description=data.get('description', ''),
            made_by_agent=agent,
            made_by_agent_name=agent_name,
            round_index=data.get('round_index', 0),
        )

        # Supersede old decision if exists
        if existing:
            existing.supersede(decision)

        # Publish SSE event
        self._publish_sse(tenant, 'decision', {
            'project_id': project.id,
            'category': decision.category,
            'key': decision.key,
            'value': decision.value,
            'made_by': agent_name,
        })

        return Response({
            'status': 'ok',
            'id': decision.id,
            'superseded': existing.id if existing else None,
        }, status=status.HTTP_201_CREATED)

    def _publish_sse(self, tenant, event_type, data):
        try:
            import redis
            redis_url = getattr(settings, 'REDIS_URL', None)
            if redis_url:
                r = redis.from_url(redis_url)
                from observability.centrifugo import make_channel
                r.publish(make_channel("sse", str(tenant.id)), json.dumps({
                    'type': event_type,
                    'data': data
                }))
        except Exception:
            pass


@extend_schema(
    tags=["可观测性 - 数据上报"],
    summary="上报文件注册表",
    description=(
        "AgentScope 上报项目文件注册信息，记录由哪个 Agent 创建了哪些文件。"
        "同一项目同一路径的条目将被更新。需通过 X-API-Key 请求头传入租户 API 密钥。"
    ),
)
class IngestFileRegistryView(APIView):
    """Ingest file registry entry from agentscope.

    POST /api/v1/observability/ingest/file-registry/

    Headers:
        X-API-Key: hc_xxxxx

    Body:
        {
            "project_id": 1,
            "execution_round_id": "uuid-string",  // optional
            "file_path": "src/components/Header.vue",
            "description": "Main header component with navigation",
            "created_by_agent_name": "frontend-agent"
        }
    """

    permission_classes = [AllowAny]

    def post(self, request):
        from api.models import Project, Agent, ProjectFileRegistry

        tenant = getattr(request, 'tenant', None)
        if not tenant:
            return Response(
                {'error': 'Invalid or missing API key'},
                status=status.HTTP_401_UNAUTHORIZED
            )

        # Validate required fields
        required = ['project_id', 'file_path', 'description']
        for field in required:
            if field not in request.data:
                return Response(
                    {'error': f'Missing required field: {field}'},
                    status=status.HTTP_400_BAD_REQUEST
                )

        data = request.data

        # Get project
        try:
            project = Project.objects.get(id=data['project_id'])
        except Project.DoesNotExist:
            return Response(
                {'error': f'Project {data["project_id"]} not found'},
                status=status.HTTP_404_NOT_FOUND
            )

        # Get execution round if provided
        execution_round = None
        if data.get('execution_round_id'):
            from execution.models import ExecutionRound
            try:
                execution_round = ExecutionRound.objects.get(id=data['execution_round_id'])
            except ExecutionRound.DoesNotExist:
                pass

        # Get agent if name provided
        agent = None
        agent_name = data.get('created_by_agent_name', '')
        if agent_name:
            agent = Agent.objects.filter(name=agent_name).first()

        # Create or update file registry entry
        registry, created = ProjectFileRegistry.objects.update_or_create(
            project=project,
            file_path=data['file_path'],
            defaults={
                'execution_round': execution_round,
                'description': data['description'],
                'created_by_agent': agent,
            }
        )

        return Response({
            'status': 'ok',
            'id': registry.id,
            'created': created,
        }, status=status.HTTP_201_CREATED)


@extend_schema(
    tags=["可观测性 - 数据上报"],
    summary="上报 Agent 选择记录",
    description=(
        "AgentScope 上报 AA 系统的 Agent 候选评分与选择决策，对应 SelectionDecision。"
        "每次调用将完整替换该执行轮次的已有选择记录。需通过 X-API-Key 请求头传入租户 API 密钥。"
    ),
)
class IngestAgentSelectionView(APIView):
    """Ingest agent selection decision from agentscope.

    POST /api/v1/observability/ingest/agent-selection/

    Headers:
        X-API-Key: hc_xxxxx

    Body:
        {
            "execution_round_id": "uuid-string",
            "candidates": [
                {
                    "agent_id": "agent-123",  // optional, for DB lookup
                    "agent_name": "Strategy Agent",
                    "s_base_score": 0.75,
                    "requirement_fit_score": 0.8,
                    "total_score": 0.95,
                    "scoring_breakdown": {...},
                    "requirement_fit_matched": {"skills": ["python"], "domains": ["backend"]},
                    "requirement_fit_missing": {"skills": ["rust"]},
                    "requirement_fit_partial": {"skills": 0.8, "domains": 1.0},
                    "requirement_fit_rationales": ["skills: matched 4/5 requirements"],
                    "is_cold_start": false,
                    "cold_start_slot_reserved": false,
                    "risk_notes": [],
                    "is_selected": true,
                    "decision_source": "system",
                    "selection_order": 0,
                    "batch_index": 0
                },
                ...more candidates
            ]
        }

    This corresponds to AgentScope's SelectionDecision and CandidateRanking.
    """

    permission_classes = [AllowAny]

    def post(self, request):
        from api.models import Agent
        from execution.models import ExecutionRound, AgentSelectionDecision

        tenant = getattr(request, 'tenant', None)
        if not tenant:
            return Response(
                {'error': 'Invalid or missing API key'},
                status=status.HTTP_401_UNAUTHORIZED
            )

        # Validate required fields
        if 'execution_round_id' not in request.data:
            return Response(
                {'error': 'Missing required field: execution_round_id'},
                status=status.HTTP_400_BAD_REQUEST
            )

        if 'candidates' not in request.data or not request.data['candidates']:
            return Response(
                {'error': 'Missing required field: candidates (must be non-empty array)'},
                status=status.HTTP_400_BAD_REQUEST
            )

        data = request.data

        # Get execution round
        try:
            execution_round = ExecutionRound.objects.get(id=data['execution_round_id'])
        except ExecutionRound.DoesNotExist:
            return Response(
                {'error': f'ExecutionRound {data["execution_round_id"]} not found'},
                status=status.HTTP_404_NOT_FOUND
            )

        # Delete existing selections for this round (full replace)
        AgentSelectionDecision.objects.filter(execution_round=execution_round).delete()

        created_ids = []
        for idx, candidate in enumerate(data['candidates']):
            # Resolve agent if agent_id provided
            agent = None
            agent_id = candidate.get('agent_id')
            if agent_id:
                try:
                    agent = Agent.objects.get(pk=agent_id)
                except Agent.DoesNotExist:
                    pass

            # Convert set fields to lists for JSON storage
            def to_list(val):
                if isinstance(val, set):
                    return list(val)
                if isinstance(val, dict):
                    return {k: list(v) if isinstance(v, set) else v for k, v in val.items()}
                return val

            selection = AgentSelectionDecision.objects.create(
                tenant=tenant,
                execution_round=execution_round,
                agent=agent,
                agent_name=candidate.get('agent_name', ''),
                s_base_score=candidate.get('s_base_score', 0),
                requirement_fit_score=candidate.get('requirement_fit_score', 0),
                total_score=candidate.get('total_score', 0),
                scoring_breakdown=candidate.get('scoring_breakdown', {}),
                requirement_fit_matched=to_list(candidate.get('requirement_fit_matched', {})),
                requirement_fit_missing=to_list(candidate.get('requirement_fit_missing', {})),
                requirement_fit_partial=candidate.get('requirement_fit_partial', {}),
                requirement_fit_rationales=candidate.get('requirement_fit_rationales', []),
                is_cold_start=candidate.get('is_cold_start', False),
                cold_start_slot_reserved=candidate.get('cold_start_slot_reserved', False),
                risk_notes=candidate.get('risk_notes', []),
                is_selected=candidate.get('is_selected', False),
                decision_source=candidate.get('decision_source', 'system'),
                selection_order=candidate.get('selection_order', idx),
                batch_index=candidate.get('batch_index', 0),
            )
            created_ids.append(str(selection.id))

        # Publish SSE event
        selected = next((c for c in data['candidates'] if c.get('is_selected')), None)
        self._publish_sse(tenant, 'agent_selection', {
            'execution_round_id': str(execution_round.id),
            'selected_agent': selected.get('agent_name') if selected else None,
            'candidate_count': len(data['candidates']),
        })

        return Response({
            'status': 'ok',
            'created': len(created_ids),
            'ids': created_ids,
        }, status=status.HTTP_201_CREATED)

    def _publish_sse(self, tenant, event_type, data):
        try:
            import redis
            redis_url = getattr(settings, 'REDIS_URL', None)
            if redis_url:
                r = redis.from_url(redis_url)
                from observability.centrifugo import make_channel
                r.publish(make_channel("sse", str(tenant.id)), json.dumps({
                    'type': event_type,
                    'data': data
                }))
        except Exception:
            pass


@extend_schema(
    tags=["可观测性 - 数据上报"],
    summary="上报日志",
    description=(
        "AgentScope 上报执行日志，支持单条和批量（body 含 `logs` 数组）两种模式。"
        "warning/error 级别日志会通过 SSE 实时推送给前端。需通过 X-API-Key 请求头传入租户 API 密钥。"
    ),
)
class IngestExecutionLogView(APIView):
    """Ingest execution log from agentscope.

    POST /api/v1/observability/ingest/log/

    Headers:
        X-API-Key: hc_xxxxx

    Body:
        {
            "execution_round_id": "uuid-string",
            "level": "info",  // debug, info, warning, error
            "message": "Agent started processing requirement",
            "metadata": {"key": "value"},  // optional
            "agent_name": "Strategy Agent",  // optional
            "source": "agentscope.ones.aa_agent",  // optional
            "timestamp": "2024-01-01T00:00:00Z"  // optional, defaults to now
        }

    Also supports batch ingestion:
        {
            "execution_round_id": "uuid-string",
            "logs": [
                {"level": "info", "message": "...", ...},
                {"level": "debug", "message": "...", ...}
            ]
        }
    """

    permission_classes = [AllowAny]

    def post(self, request):
        from api.models import Agent
        from execution.models import ExecutionRound, ExecutionLog

        tenant = getattr(request, 'tenant', None)
        if not tenant:
            return Response(
                {'error': 'Invalid or missing API key'},
                status=status.HTTP_401_UNAUTHORIZED
            )

        data = request.data

        # Handle batch ingestion
        if 'logs' in data:
            return self._handle_batch(request, tenant, data)

        # Single log ingestion
        serializer = ExecutionLogIngestSerializer(data=data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        validated = serializer.validated_data

        # Get execution round
        try:
            execution_round = ExecutionRound.objects.get(id=validated['execution_round_id'])
        except ExecutionRound.DoesNotExist:
            return Response(
                {'error': f'ExecutionRound {validated["execution_round_id"]} not found'},
                status=status.HTTP_404_NOT_FOUND
            )

        # Resolve agent if name provided
        agent = None
        agent_name = validated.get('agent_name', '')
        if agent_name:
            agent = Agent.objects.filter(name=agent_name).first()

        # Create log entry
        log = ExecutionLog.objects.create(
            tenant=tenant,
            execution_round=execution_round,
            level=validated['level'],
            message=validated['message'],
            metadata=validated.get('metadata', {}),
            agent=agent,
            source=validated.get('source', ''),
            timestamp=validated.get('timestamp') or timezone.now(),
        )

        # Publish SSE event for warnings and errors
        if validated['level'] in ('warning', 'error'):
            self._publish_sse(tenant, 'log', {
                'execution_round_id': str(execution_round.id),
                'level': log.level,
                'message': log.message[:200],  # Truncate for SSE
                'agent_name': agent_name,
            })

        return Response({'status': 'ok', 'id': str(log.id)}, status=status.HTTP_201_CREATED)

    def _handle_batch(self, request, tenant, data):
        """Handle batch log ingestion."""
        from api.models import Agent
        from execution.models import ExecutionRound, ExecutionLog

        execution_round_id = data.get('execution_round_id')
        logs = data.get('logs', [])

        if not execution_round_id:
            return Response(
                {'error': 'Missing required field: execution_round_id'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Get execution round
        try:
            execution_round = ExecutionRound.objects.get(id=execution_round_id)
        except ExecutionRound.DoesNotExist:
            return Response(
                {'error': f'ExecutionRound {execution_round_id} not found'},
                status=status.HTTP_404_NOT_FOUND
            )

        # Cache agent lookups
        agent_cache = {}
        created_ids = []

        for log_data in logs:
            # Resolve agent
            agent = None
            agent_name = log_data.get('agent_name', '')
            if agent_name:
                if agent_name not in agent_cache:
                    agent_cache[agent_name] = Agent.objects.filter(name=agent_name).first()
                agent = agent_cache[agent_name]

            log = ExecutionLog.objects.create(
                tenant=tenant,
                execution_round=execution_round,
                level=log_data.get('level', 'info'),
                message=log_data.get('message', ''),
                metadata=log_data.get('metadata', {}),
                agent=agent,
                source=log_data.get('source', ''),
                timestamp=log_data.get('timestamp') or timezone.now(),
            )
            created_ids.append(str(log.id))

        return Response({
            'status': 'ok',
            'created': len(created_ids),
            'ids': created_ids,
        }, status=status.HTTP_201_CREATED)

    def _publish_sse(self, tenant, event_type, data):
        try:
            import redis
            redis_url = getattr(settings, 'REDIS_URL', None)
            if redis_url:
                r = redis.from_url(redis_url)
                from observability.centrifugo import make_channel
                r.publish(make_channel("sse", str(tenant.id)), json.dumps({
                    'type': event_type,
                    'data': data
                }))
        except Exception:
            pass


# =============================================================================
# Query APIs (for frontend)
# =============================================================================

@extend_schema_view(
    list=extend_schema(
        tags=["可观测性 - 用量"],
        summary="用量记录列表",
        description="查询当前租户的 LLM Token 用量记录，支持按项目、Agent 名称、模型名称过滤。",
        parameters=[
            OpenApiParameter("agentscope_project_id", str, description="按 AgentScope 项目 ID 过滤"),
            OpenApiParameter("agent_name", str, description="按 Agent 名称过滤"),
            OpenApiParameter("model_name", str, description="按模型名称过滤"),
        ],
    ),
    retrieve=extend_schema(
        tags=["可观测性 - 用量"],
        summary="用量记录详情",
        description="查询指定用量记录的详情。",
    ),
)
class UsageViewSet(TenantQuerySetMixin, viewsets.ReadOnlyModelViewSet):
    """Query token usage records."""

    queryset = UsageRecord.objects.all()
    serializer_class = UsageRecordSerializer
    permission_classes = [IsAuthenticatedOrAPIKey]
    filterset_fields = ['agentscope_project_id', 'agent_name', 'model_name']

    @extend_schema(
        tags=["可观测性 - 用量"],
        summary="用量汇总",
        description="按时间范围和项目汇总 Token 用量，返回总量、按 Agent 分组及按模型分组统计。",
        parameters=[
            OpenApiParameter("project", str, description="AgentScope 项目 ID，不传则汇总全部项目"),
            OpenApiParameter("days", int, description="统计最近 N 天，默认 30"),
        ],
    )
    @action(detail=False, methods=['get'])
    def summary(self, request):
        """Get usage summary.

        GET /api/v1/observability/usage/summary/?project=xxx&days=30
        """
        project_id = request.GET.get('project')
        days = int(request.GET.get('days', 30))

        qs = self.get_queryset().filter(
            timestamp__gte=timezone.now() - timedelta(days=days)
        )

        if project_id:
            qs = qs.filter(agentscope_project_id=project_id)

        stats = qs.aggregate(
            total_tokens=Sum('total_tokens'),
            total_cost=Sum('cost_usd'),
            total_calls=Count('id'),
            avg_duration=Avg('duration_ms'),
        )

        # By agent
        by_agent = list(qs.values('agent_name').annotate(
            tokens=Sum('total_tokens'),
            cost=Sum('cost_usd'),
            calls=Count('id'),
        ).order_by('-tokens')[:10])

        # By model
        by_model = list(qs.values('model_name').annotate(
            tokens=Sum('total_tokens'),
            cost=Sum('cost_usd'),
            calls=Count('id'),
        ).order_by('-tokens'))

        return Response({
            'summary': {
                'total_tokens': stats['total_tokens'] or 0,
                'total_cost_usd': float(stats['total_cost'] or 0),
                'total_calls': stats['total_calls'] or 0,
                'avg_duration_ms': float(stats['avg_duration'] or 0),
            },
            'by_agent': by_agent,
            'by_model': by_model,
        })

    @extend_schema(
        tags=["可观测性 - 用量"],
        summary="用量趋势",
        description="按小时或天统计 Token 用量趋势，hour 模式返回最近 24 小时，day 模式返回最近 30 天。",
        parameters=[
            OpenApiParameter("project", str, description="AgentScope 项目 ID，不传则统计全部项目"),
            OpenApiParameter("interval", str, description="时间粒度：hour（默认）或 day"),
        ],
    )
    @action(detail=False, methods=['get'])
    def trend(self, request):
        """Get usage trend over time.

        GET /api/v1/observability/usage/trend/?project=xxx&interval=hour
        """
        project_id = request.GET.get('project')
        interval = request.GET.get('interval', 'hour')

        qs = self.get_queryset()
        if project_id:
            qs = qs.filter(agentscope_project_id=project_id)

        if interval == 'hour':
            qs = qs.filter(timestamp__gte=timezone.now() - timedelta(hours=24))
            truncate_fn = TruncHour('timestamp')
        else:
            qs = qs.filter(timestamp__gte=timezone.now() - timedelta(days=30))
            truncate_fn = TruncDay('timestamp')

        trend = list(qs.annotate(
            period=truncate_fn
        ).values('period').annotate(
            tokens=Sum('total_tokens'),
            cost=Sum('cost_usd'),
            calls=Count('id'),
        ).order_by('period'))

        # Convert datetime to string
        for item in trend:
            item['period'] = item['period'].isoformat() if item['period'] else None
            item['cost'] = float(item['cost']) if item['cost'] else 0

        return Response(trend)


@extend_schema_view(
    list=extend_schema(
        tags=["可观测性 - 执行"],
        summary="执行记录列表",
        description="查询当前租户的 Agent 执行记录，支持按状态、项目 ID、Agent 名称过滤。",
        parameters=[
            OpenApiParameter("status", str, description="执行状态：running / completed / failed"),
            OpenApiParameter("agentscope_project_id", str, description="按 AgentScope 项目 ID 过滤"),
            OpenApiParameter("agent_name", str, description="按 Agent 名称过滤"),
        ],
    ),
    retrieve=extend_schema(
        tags=["可观测性 - 执行"],
        summary="执行记录详情",
        description="查询指定执行记录的详情。",
    ),
)
class ExecutionViewSet(TenantQuerySetMixin, viewsets.ReadOnlyModelViewSet):
    """Query execution records."""

    queryset = ExecutionRecord.objects.all()
    serializer_class = ExecutionRecordSerializer
    permission_classes = [IsAuthenticatedOrAPIKey]
    filterset_fields = ['status', 'agentscope_project_id', 'agent_name']

    @extend_schema(
        tags=["可观测性 - 执行"],
        summary="活跃执行记录",
        description="查询当前状态为 running 的所有执行记录。",
    )
    @action(detail=False, methods=['get'])
    def active(self, request):
        """Get currently running executions.

        GET /api/v1/observability/executions/active/
        """
        qs = self.get_queryset().filter(status='running')
        serializer = self.get_serializer(qs, many=True)
        return Response(serializer.data)


class _TimelinePagination(LimitOffsetPagination):
    default_limit = 200
    max_limit = 5000


@extend_schema_view(
    list=extend_schema(
        tags=["可观测性 - 时间线"],
        summary="时间线事件列表",
        description="查询当前租户的时间线事件，支持按事件类型、项目 ID、Agent ID 过滤。默认分页 200 条，最大 5000 条。",
        parameters=[
            OpenApiParameter("event_type", str, description="按事件类型过滤"),
            OpenApiParameter("agentscope_project_id", str, description="按 AgentScope 项目 ID 过滤"),
            OpenApiParameter("agentscope_agent_id", str, description="按 AgentScope Agent ID 过滤"),
        ],
    ),
    retrieve=extend_schema(
        tags=["可观测性 - 时间线"],
        summary="时间线事件详情",
        description="查询指定时间线事件的详情。",
    ),
)
class TimelineViewSet(TenantQuerySetMixin, viewsets.ReadOnlyModelViewSet):
    """Query timeline events."""

    queryset = TimelineEvent.objects.all()
    serializer_class = TimelineEventSerializer
    permission_classes = [IsAuthenticatedOrAPIKey]
    filterset_fields = ['event_type', 'agentscope_project_id', 'agentscope_agent_id']
    pagination_class = _TimelinePagination


@extend_schema(
    tags=["可观测性 - 统计"],
    summary="项目监控统计",
    description=(
        "获取指定项目的可观测性统计汇总，包括：LLM 用量（Token 总量、费用、调用次数）、"
        "执行记录统计（总数、成功率、平均耗时）以及当前活跃 Agent 列表。"
    ),
    parameters=[
        OpenApiParameter("project_id", str, location=OpenApiParameter.PATH, description="AgentScope 项目 ID"),
    ],
)
class ProjectStatsView(APIView):
    """Get observability stats for a project.

    GET /api/v1/observability/project/{project_id}/stats/
    """

    permission_classes = [IsAuthenticatedOrAPIKey]

    def get(self, request, project_id):
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            raise BusinessError(4990006)

        # Usage stats
        usage_stats = UsageRecord.objects.filter(
            tenant=tenant,
            agentscope_project_id=project_id
        ).aggregate(
            total_tokens=Sum('total_tokens'),
            total_cost=Sum('cost_usd'),
            llm_calls=Count('id'),
        )

        # Execution stats
        exec_stats = ExecutionRecord.objects.filter(
            tenant=tenant,
            agentscope_project_id=project_id
        ).aggregate(
            total_executions=Count('id'),
            completed=Count('id', filter=Q(status='completed')),
            failed=Count('id', filter=Q(status='failed')),
            avg_duration=Avg('duration_ms'),
        )

        total_exec = exec_stats['total_executions'] or 0
        completed = exec_stats['completed'] or 0

        # Active agents
        active_agents = list(ExecutionRecord.objects.filter(
            tenant=tenant,
            agentscope_project_id=project_id,
            status='running'
        ).values('agent_name', 'start_time', 'round_index'))

        return Response({
            'project_id': project_id,
            'usage': {
                'total_tokens': usage_stats['total_tokens'] or 0,
                'total_cost_usd': float(usage_stats['total_cost'] or 0),
                'llm_calls': usage_stats['llm_calls'] or 0,
            },
            'executions': {
                'total': total_exec,
                'completed': completed,
                'failed': exec_stats['failed'] or 0,
                'success_rate': round(completed / total_exec * 100, 2) if total_exec else 0,
                'avg_duration_ms': float(exec_stats['avg_duration'] or 0),
            },
            'active_agents': active_agents,
        })


@extend_schema(
    tags=["实时通信"],
    summary="获取 Centrifugo SSE 令牌",
    description=(
        "为已登录用户生成 Centrifugo WebSocket/SSE 连接令牌，同时返回 WebSocket 地址和频道前缀。"
        "前端建立实时连接前需先调用此接口获取 token。需要 JWT 认证。"
    ),
)
class CentrifugoTokenView(APIView):
    """Generate Centrifugo connection token for authenticated users."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        """Return a Centrifugo connection token and WebSocket URL.

        Returns:
            `Response`:
                JSON with token and ws_url fields.
        """
        from observability.centrifugo import get_centrifugo_client

        client = get_centrifugo_client()
        if not client:
            return Response(
                {'error': 'Centrifugo not configured'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        tenant = getattr(request, 'tenant', None)
        tenant_id = str(tenant.id) if tenant else ''

        token = client.generate_connection_token(
            user_id=str(request.user.id),
            tenant_id=tenant_id,
        )

        ws_url = getattr(settings, 'CENTRIFUGO_WS_URL', '')
        channel_prefix = getattr(settings, 'CENTRIFUGO_CHANNEL_PREFIX', '')

        return Response({
            'token': token,
            'ws_url': ws_url,
            'channel_prefix': channel_prefix,
        })
