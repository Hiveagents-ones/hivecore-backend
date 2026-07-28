# -*- coding: utf-8 -*-
"""Views for execution app."""
import hashlib
import logging
from decimal import Decimal

from django.conf import settings
from django.shortcuts import get_object_or_404
from django.db import models, transaction

from core._exceptions import BusinessError

logger = logging.getLogger(__name__)
from django.db.models import Sum, Avg
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework import viewsets, status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.decorators import action
from rest_framework.pagination import PageNumberPagination


class LargeListPagination(PageNumberPagination):
    """Pagination allowing larger page sizes via ``?page_size=``.

    The DRF default ``PageNumberPagination`` ignores ``?page_size=`` unless
    ``page_size_query_param`` is set, silently truncating to the global
    PAGE_SIZE (20). A single execution round can produce 60+ artifacts, so
    the delivery page's file tree / source tab would only ever show the
    first 20 files. This class lets the client raise the page size.
    """

    page_size = 100
    page_size_query_param = "page_size"
    max_page_size = 500

from tenants.mixins import TenantQuerySetMixin
from observability.views import IsAuthenticatedOrAPIKey
from observability.models import UsageRecord

from .models import (
    ExecutionRound,
    AgentSelectionDecision,
    ExecutionArtifact,
    ExecutionLog,
    ExecutionProgress,
    ScheduledRound,
)
from .serializers import (
    ExecutionRoundListSerializer,
    ExecutionRoundDetailSerializer,
    ExecutionStartSerializer,
    AgentSelectionDecisionSerializer,
    AgentSelectionDecisionListSerializer,
    ExecutionArtifactListSerializer,
    ExecutionArtifactDetailSerializer,
    ExecutionLogSerializer,
    ExecutionProgressSerializer,
    ScheduledRoundSerializer,
    round_usage_records,
)


def _normalize_user_gate_answer(answer) -> str:
    """Normalize confirmation answers for the gate state machine."""
    text = str(answer).strip()
    if text.lower() in {
        'yes', 'true', 'y', '1', 'confirm', 'approve', 'approved', 'ok',
        '同意', '是', '确认', '好',
    }:
        return 'yes'
    if text.lower() in {
        'no', 'false', 'n', '0', 'reject', 'rejected', 'deny', 'cancel',
        '拒绝', '否', '取消', '不',
    }:
        return 'no'
    return text or 'no'


def _read_patch_text(oss_key: str) -> str:
    """Read the raw patch text for ``oss_key`` from OSS.

    Split out as a module-level function (rather than inlined in the
    view) so tests can mock the network call via
    ``patch.object(views, "_read_patch_text")``.

    Args:
        oss_key (`str`):
            The OSS object key pointing at the patch file (as stored in
            ``ExecutionRound.ecs_context["patch_s3_key"]``).

    Returns:
        `str`:
            The decoded UTF-8 patch text.
    """
    from orchestration._oss_signing import _get_oss_bucket

    bucket = _get_oss_bucket()
    return bucket.get_object(oss_key).read().decode("utf-8")


@extend_schema_view(
    list=extend_schema(tags=["执行"], summary="执行轮次列表"),
    retrieve=extend_schema(tags=["执行"], summary="执行轮次详情"),
)
class ExecutionRoundViewSet(TenantQuerySetMixin, viewsets.ReadOnlyModelViewSet):
    """ViewSet for execution rounds.

    list: GET /api/v1/execution/rounds/
    retrieve: GET /api/v1/execution/rounds/{id}/
    """

    queryset = ExecutionRound.objects.all()
    permission_classes = [IsAuthenticatedOrAPIKey]

    def get_serializer_class(self):
        if self.action == 'list':
            return ExecutionRoundListSerializer
        return ExecutionRoundDetailSerializer

    @extend_schema(tags=["执行"], summary="按 Agent 聚合的成本用量")
    @action(detail=True, methods=['get'], url_path='agent-usage')
    def agent_usage(self, request, pk=None):
        """Aggregate per-agent token usage and cost for an execution round.

        Groups ``UsageRecord`` rows by ``agent_name``, preferring records
        whose ``span_id`` is scoped to this round (prefix
        ``round_{round_id}_``, covering both the per-agent
        ``_agent_`` records from A5 and the pre-existing chunk-billing
        ``_chunk_`` records). Unscoped legacy records are excluded because
        they cannot be assigned safely when project rounds overlap. Records
        with ``agent_name ==
        "ClaudeCode (chunk)"`` (no per-agent attribution) are folded into
        a synthetic ``"团队共用"`` bucket.

        Args:
            request (`Request`):
                The incoming DRF request.
            pk (`str`, optional):
                The ``ExecutionRound`` primary key from the URL.

        Returns:
            `Response`:
                JSON body ``{"agents": [{"agent_name", "total_tokens",
                "cost"}], "round_total_cost"}``, where ``cost`` and
                ``round_total_cost`` are denominated in CNY (¥), matching
                ``UsageRecord.cost_usd`` / ``ExecutionRound.total_cost_usd``.
                A non-zero stored round total is authoritative; otherwise the
                total falls back to the scoped records above.
        """
        er = self.get_object()

        records = round_usage_records(er)

        agg = {}
        for r in records:
            name = "团队共用" if r.agent_name == "ClaudeCode (chunk)" else r.agent_name
            entry = agg.setdefault(name, {"agent_name": name, "total_tokens": 0, "cost": 0.0})
            entry["total_tokens"] += r.total_tokens
            entry["cost"] += float(r.cost_usd)

        agents = [
            {
                "agent_name": v["agent_name"],
                "total_tokens": v["total_tokens"],
                "cost": round(v["cost"], 2),
            }
            for v in agg.values()
        ]

        round_total_cost = er.total_cost_usd
        if not round_total_cost:
            round_total_cost = records.aggregate(
                total_cost=Sum("cost_usd"),
            )["total_cost"] or 0

        return Response({
            "agents": agents,
            "round_total_cost": float(round_total_cost),
        })

    def get_queryset(self):
        qs = super().get_queryset()
        # Filter by project if specified
        project_id = self.request.query_params.get('project')
        if project_id:
            qs = qs.filter(project_id=project_id)
        # Filter by status if specified
        status_filter = self.request.query_params.get('status')
        if status_filter:
            qs = qs.filter(status=status_filter)
        return qs.select_related('project').order_by('-created_at')

    @extend_schema(tags=["执行"], summary="执行状态")
    @action(detail=True, methods=['get'])
    def status(self, request, pk=None):
        """Get execution status with usage stats.

        GET /api/v1/execution/rounds/{id}/status/
        """
        round_obj = self.get_object()

        # Only explicit round spans are safe when rounds overlap. Legacy
        # unscoped rows cannot be attributed by timestamp without leaking
        # concurrent usage, so an empty queryset intentionally aggregates to
        # zero.
        usage_stats = round_usage_records(round_obj).aggregate(
            total_tokens=Sum('total_tokens'),
            total_cost=Sum('cost_usd'),
        )

        # Get progress if exists
        progress_data = None
        try:
            progress = round_obj.progress
            progress_data = ExecutionProgressSerializer(progress).data
        except ExecutionProgress.DoesNotExist:
            pass

        return Response({
            'id': str(round_obj.id),
            'status': round_obj.status,
            'round_number': round_obj.round_number,
            'started_at': round_obj.started_at.isoformat() if round_obj.started_at else None,
            'completed_at': round_obj.completed_at.isoformat() if round_obj.completed_at else None,
            'duration_seconds': round_obj.duration_seconds,
            'summary': round_obj.summary,
            'error_message': round_obj.error_message,
            'usage': {
                'total_tokens': round_obj.total_tokens or usage_stats.get('total_tokens') or 0,
                'total_cost_usd': float(round_obj.total_cost_usd or usage_stats.get('total_cost') or 0),
                'total_llm_calls': round_obj.total_llm_calls,
            },
            'progress': progress_data,
        })

    @extend_schema(tags=["执行"], summary="取消执行")
    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        """Cancel a running execution.

        POST /api/v1/execution/rounds/{id}/cancel/
        """
        round_obj = self.get_object()

        if round_obj.status not in ['pending', 'running', 'waiting_user']:
            raise BusinessError(4070003, params={"current_status": round_obj.status})

        if not round_obj.cancel():
            raise BusinessError(
                4070003,
                params={"current_status": round_obj.status},
            )

        # Cancel Celery task if running
        if round_obj.celery_task_id:
            try:
                from .tasks import app as celery_app
                celery_app.control.revoke(round_obj.celery_task_id, terminate=True)
            except Exception:
                pass  # Best effort cancellation

        # Converge the DB polling fallback and Redis/Centrifugo stream to the
        # same terminal state. Otherwise the execution page can keep showing
        # stale retry agents as running after the ECI has been deleted.
        try:
            from .models import ExecutionProgress
            from .tasks import _publish_progress, _publish_status_change

            progress, _ = ExecutionProgress.objects.get_or_create(
                execution_round=round_obj,
            )
            progress.current_phase = 'cancelled'
            progress.current_agent = ''
            progress.current_task = ''
            progress.last_event = 'execution_cancelled'
            progress.last_event_data = {'status': 'cancelled'}
            progress.save(update_fields=[
                'current_phase', 'current_agent', 'current_task',
                'last_event', 'last_event_data', 'updated_at',
            ])
            _publish_progress(
                round_obj, 'cancelled', 'Execution cancelled',
                progress.progress_percent,
            )
            _publish_status_change(
                round_obj, 'cancelled', 'Execution cancelled',
            )
        except Exception as exc:
            logger.warning(
                "Failed to publish converged cancellation state for %s: %s",
                round_obj.id,
                exc,
            )

        # Stop ECS container to avoid resource leak
        ecs_context = round_obj.ecs_context
        if ecs_context and ecs_context.get('task_arn'):
            try:
                from execution.preview_service import stop_ecs_container
                from asgiref.sync import async_to_sync
                async_to_sync(stop_ecs_container)(
                    ecs_context['task_arn'],
                    reason="Execution cancelled by user",
                )
            except Exception as e:
                import logging
                logging.getLogger(__name__).warning(
                    f"Failed to stop ECS container on cancel: {e}"
                )

        return Response({
            'id': str(round_obj.id),
            'status': 'cancelled',
            'message': 'Execution cancelled',
        })

    @extend_schema(tags=["执行"], summary="用户验收")
    @action(detail=True, methods=['post'], url_path='user-accept')
    def user_accept(self, request, pk=None):
        """Submit user acceptance for a completed delivery.

        POST /api/v1/execution/rounds/{id}/user-accept/
        {
            "accepted": true/false,
            "feedback": "optional feedback text"
        }
        """
        round_obj = self.get_object()
        if round_obj.status != 'completed':
            raise BusinessError(4070003, params={"current_status": "non-completed"})

        accepted = request.data.get('accepted')
        if accepted is None:
            raise BusinessError(4990004, params={"field": "accepted"})

        from django.utils import timezone as tz
        round_obj.user_acceptance = 'accepted' if accepted else 'rejected'
        round_obj.user_feedback = request.data.get('feedback', '')
        round_obj.user_accepted_at = tz.now()
        round_obj.save(update_fields=[
            'user_acceptance', 'user_feedback', 'user_accepted_at', 'updated_at',
        ])

        return Response({
            'id': str(round_obj.id),
            'user_acceptance': round_obj.user_acceptance,
            'user_feedback': round_obj.user_feedback,
            'user_accepted_at': round_obj.user_accepted_at.isoformat(),
        })

    @extend_schema(tags=["执行"], summary="用户介入回复")
    @action(detail=True, methods=['post'], url_path='user-gate-reply')
    def user_gate_reply(self, request, pk=None):
        """Answer an agent's ``request_confirmation`` user-gate (P3).

        POST /api/v1/execution/rounds/{id}/user-gate-reply/
        {
            "answer": "yes" | "no" | <free text>,
            "request_id": "<the gate request id>",   # required
            "agent_id": "<agent that asked>",         # optional
            "task_id": "<blocked task id>"            # optional
        }

        Publishes the answer to the round's execution channel (which the
        orchestrator's ``_user_gate_watcher`` consumes and forwards to the
        sidecar), then resumes the round from ``waiting_user`` to
        ``running``.
        """
        answer = request.data.get('answer')
        if answer is None:
            raise BusinessError(4990004, params={"field": "answer"})

        request_id = str(request.data.get('request_id', '')).strip()
        round_snapshot = self.get_object()
        if not request_id and round_snapshot.status != 'waiting_user':
            raise BusinessError(
                4070003,
                params={'current_status': round_snapshot.status},
            )
        if not request_id:
            return Response(
                {'error': 'request_id is required'},
                status=status.HTTP_409_CONFLICT,
            )
        answer_str = _normalize_user_gate_answer(answer)
        publish_data = None
        with transaction.atomic():
            # Source: execution/models.py:205 mark_waiting_user stores the
            # active slot; this lock makes the compare-and-set transition
            # atomic across concurrent replies and mark callbacks.
            round_obj = ExecutionRound.objects.select_for_update().get(
                id=round_snapshot.id,
            )
            ctx = dict(round_obj.ecs_context or {})
            gate = dict(ctx.get('user_gate') or {})
            history = list(ctx.get('user_gate_history') or [])
            prior = next(
                (
                    entry for entry in history
                    if entry.get('request_id') == request_id
                ),
                None,
            )
            if round_obj.status != 'waiting_user':
                if prior and prior.get('answer') == answer_str:
                    return Response({
                        'id': str(round_obj.id),
                        'status': round_obj.status,
                        'request_id': request_id,
                        'answer': answer_str,
                        'idempotent': True,
                    })
                raise BusinessError(
                    4070003, params={'current_status': round_obj.status},
                )
            if not gate or gate.get('state') != 'pending' or (
                gate.get('request_id') != request_id
            ):
                return Response(
                    {'error': 'request_id does not match active gate'},
                    status=status.HTTP_409_CONFLICT,
                )

            entry = round_obj.record_user_gate_reply(answer_str)
            publish_data = {
                'execution_round_id': str(round_obj.id),
                'agent_id': gate.get('agent_id', ''),
                'task_id': gate.get('task_id', ''),
                'request_id': request_id,
                'answer': answer_str,
                'question_digest': entry.get('question_digest', ''),
                'scope': entry.get('scope', 'task_runtime'),
            }
            # Runtime gates resume their board. A rejected deterministic
            # round gate is terminal, so no worker can start afterwards.
            if (
                gate.get('scope') == 'round_preflight'
                and answer_str != 'yes'
            ):
                round_obj.fail('用户拒绝了执行前确认')
                # The immutable rejected entry above is the evidence.  A
                # terminal round must not retain a contradictory active
                # ``pending`` slot that a later recovery could mistake for
                # an actionable confirmation.
                ctx = dict(round_obj.ecs_context or {})
                if ctx.pop('user_gate', None) is not None:
                    round_obj.ecs_context = ctx
                    round_obj.save(update_fields=['ecs_context', 'updated_at'])
            else:
                round_obj.resume_from_waiting()

        from observability.pubsub import publish_event
        publish_event(
            tenant_id=str(round_obj.tenant_id or ''),
            event_type='user_gate_reply',
            data=publish_data,
            execution_round_id=str(round_obj.id),
        )

        return Response({
            'id': str(round_obj.id),
            'status': round_obj.status,
            'request_id': request_id,
            'answer': answer_str,
        })

    @extend_schema(tags=["执行"], summary="轮次 Agent 选择记录")
    @action(detail=True, methods=['get'])
    def agents(self, request, pk=None):
        """Get agent selection decisions for this round.

        GET /api/v1/execution/rounds/{id}/agents/
        """
        round_obj = self.get_object()
        selections = round_obj.agent_selections.select_related('agent').all()
        serializer = AgentSelectionDecisionSerializer(selections, many=True)
        return Response(serializer.data)

    @extend_schema(tags=["执行"], summary="轮次交付物列表")
    @action(detail=True, methods=['get'])
    def artifacts(self, request, pk=None):
        """Get artifacts generated in this round.

        GET /api/v1/execution/rounds/{id}/artifacts/
        """
        round_obj = self.get_object()
        artifacts = round_obj.artifacts.all()

        # Filter by type if specified
        artifact_type = request.query_params.get('type')
        if artifact_type:
            artifacts = artifacts.filter(artifact_type=artifact_type)

        serializer = ExecutionArtifactListSerializer(artifacts, many=True)
        return Response(serializer.data)

    @extend_schema(tags=["执行"], summary="轮次 git patch")
    @action(detail=True, methods=['get'])
    def patch(self, request, pk=None):
        """Get the git patch (unified diff) generated for this round.

        GET /api/v1/execution/rounds/{id}/patch/

        Reads the patch text from OSS using the key stored in
        ``ExecutionRound.ecs_context["patch_s3_key"]``. While the round
        has no final patch yet (typically: still running), falls back to
        the in-round live snapshot the container overwrites at
        ``.../logs/round_patch_live.diff`` and marks the response with
        ``"live": true``. Live reads are cached for 15 seconds per round
        so concurrent viewers don't fan out into repeated OSS reads.
        Returns 404 when neither key yields a patch.
        """
        from django.core.cache import cache

        round_obj = self.get_object()
        ecs_context = round_obj.ecs_context or {}
        patch_s3_key = ecs_context.get("patch_s3_key")

        if patch_s3_key:
            try:
                patch_text = _read_patch_text(patch_s3_key)
            except Exception as exc:
                logger.warning(
                    "[ExecutionRoundViewSet.patch] failed to read patch for round=%s: %s",
                    round_obj.id, exc,
                )
                return Response({"detail": "no patch"}, status=status.HTTP_404_NOT_FOUND)
            return Response({"patch": patch_text, "live": False})

        # No final patch yet — try the live in-round snapshot (key layout
        # mirrors ContainerOrchestrator._live_patch_key).
        live_key = (
            f"deliveries/{round_obj.tenant_id}/{round_obj.project_id}/"
            f"{round_obj.id}/logs/round_patch_live.diff"
        )
        cache_key = f"round_patch_live:{round_obj.id}"
        patch_text = cache.get(cache_key)
        if patch_text is None:
            try:
                patch_text = _read_patch_text(live_key)
            except Exception:
                # Missing live object is the normal state before the first
                # snapshot; not worth a warning.
                return Response({"detail": "no patch"}, status=status.HTTP_404_NOT_FOUND)
            cache.set(cache_key, patch_text, 15)

        return Response({"patch": patch_text, "live": True})

    @extend_schema(tags=["执行"], summary="执行日志")
    @action(detail=True, methods=['get'])
    def logs(self, request, pk=None):
        """Get execution logs for this round.

        GET /api/v1/execution/rounds/{id}/logs/
        """
        round_obj = self.get_object()
        logs = round_obj.logs.select_related('agent').all()

        # Filter by level if specified
        level = request.query_params.get('level')
        if level:
            logs = logs.filter(level=level)

        # Limit results
        limit = int(request.query_params.get('limit', 100))
        logs = logs[:limit]

        serializer = ExecutionLogSerializer(logs, many=True)
        return Response(serializer.data)

    @extend_schema(tags=["执行"], summary="重新分析交付物")
    @action(detail=True, methods=['post'], url_path='reanalyze-delivery')
    def reanalyze_delivery(self, request, pk=None):
        """Re-trigger delivery manifest analysis.

        POST /api/v1/execution/rounds/{id}/reanalyze-delivery/

        Useful when the initial analysis failed or the user wants to
        regenerate the delivery view.
        """
        round_obj = self.get_object()

        if round_obj.status != 'completed':
            raise BusinessError(4070003, params={"current_status": "non-completed"})

        if not round_obj.artifacts.exists():
            raise BusinessError(4070004)

        # Mark as analyzing and dispatch
        round_obj.delivery_manifest = {"version": 1, "status": "analyzing"}
        round_obj.save(update_fields=["delivery_manifest"])

        from orchestration.tasks import analyze_delivery
        analyze_delivery.delay(str(round_obj.id))

        return Response({
            'status': 'analyzing',
            'message': 'Delivery analysis triggered',
        })


@extend_schema_view(
    list=extend_schema(tags=["Agent 选择"], summary="Agent 选择记录列表"),
    retrieve=extend_schema(tags=["Agent 选择"], summary="Agent 选择记录详情"),
)
class AgentSelectionDecisionViewSet(TenantQuerySetMixin, viewsets.ReadOnlyModelViewSet):
    """ViewSet for agent selection decisions.

    list: GET /api/v1/execution/selections/
    retrieve: GET /api/v1/execution/selections/{id}/
    """

    queryset = AgentSelectionDecision.objects.all()
    permission_classes = [IsAuthenticatedOrAPIKey]

    def get_serializer_class(self):
        if self.action == 'list':
            return AgentSelectionDecisionListSerializer
        return AgentSelectionDecisionSerializer

    def get_queryset(self):
        qs = super().get_queryset()

        # Filter by execution round
        round_id = self.request.query_params.get('round')
        if round_id:
            qs = qs.filter(execution_round_id=round_id)

        # Filter by agent
        agent_id = self.request.query_params.get('agent')
        if agent_id:
            qs = qs.filter(agent_id=agent_id)

        # Filter by is_selected
        is_selected = self.request.query_params.get('is_selected')
        if is_selected is not None:
            qs = qs.filter(is_selected=is_selected.lower() == 'true')

        # Filter by decision_source
        decision_source = self.request.query_params.get('decision_source')
        if decision_source:
            qs = qs.filter(decision_source=decision_source)

        return qs.select_related('agent', 'execution_round')

    @extend_schema(tags=["Agent 选择"], summary="按轮次查询选择记录")
    @action(detail=False, methods=['get'])
    def by_round(self, request):
        """Get selections grouped by execution round.

        GET /api/v1/execution/selections/by_round/?project={id}
        """
        project_id = request.query_params.get('project')
        if not project_id:
            raise BusinessError(4990004, params={"field": "project"})

        rounds = ExecutionRound.objects.filter(project_id=project_id).order_by('-created_at')[:10]
        result = []

        for round_obj in rounds:
            selections = self.get_queryset().filter(execution_round=round_obj)
            serializer = AgentSelectionDecisionListSerializer(selections, many=True)
            result.append({
                'round_id': str(round_obj.id),
                'round_number': round_obj.round_number,
                'status': round_obj.status,
                'created_at': round_obj.created_at.isoformat(),
                'selections': serializer.data,
            })

        return Response(result)

    @extend_schema(tags=["Agent 选择"], summary="Agent 选择历史")
    @action(detail=False, methods=['get'])
    def agent_history(self, request):
        """Get selection history for an agent.

        GET /api/v1/execution/selections/agent_history/?agent={id}
        """
        agent_id = request.query_params.get('agent')
        if not agent_id:
            raise BusinessError(4990004, params={"field": "agent"})

        selections = self.get_queryset().filter(agent_id=agent_id).order_by('-created_at')[:50]
        serializer = AgentSelectionDecisionSerializer(selections, many=True)

        # Compute stats
        total = selections.count()
        selected_count = selections.filter(is_selected=True).count()
        avg_score = selections.aggregate(avg=models.Avg('total_score'))['avg'] or 0

        return Response({
            'agent_id': agent_id,
            'total_selections': total,
            'times_selected': selected_count,
            'selection_rate': selected_count / total if total > 0 else 0,
            'average_score': avg_score,
            'history': serializer.data,
        })


@extend_schema_view(
    list=extend_schema(tags=["交付物"], summary="交付物列表"),
    retrieve=extend_schema(tags=["交付物"], summary="交付物详情"),
)
class ExecutionArtifactViewSet(TenantQuerySetMixin, viewsets.ReadOnlyModelViewSet):
    """ViewSet for execution artifacts.

    list: GET /api/v1/execution/artifacts/
    retrieve: GET /api/v1/execution/artifacts/{id}/
    """

    queryset = ExecutionArtifact.objects.all()
    permission_classes = [IsAuthenticatedOrAPIKey]
    # Default DRF pagination truncates to 20; a round can have 60+ artifacts.
    # This lets the delivery page request all of them via ?page_size=.
    pagination_class = LargeListPagination

    def get_serializer_class(self):
        if self.action == 'list':
            return ExecutionArtifactListSerializer
        return ExecutionArtifactDetailSerializer

    def get_queryset(self):
        qs = super().get_queryset()
        # Filter by execution round if specified
        round_id = self.request.query_params.get('round')
        if round_id:
            qs = qs.filter(execution_round_id=round_id)
        # Filter by file_path prefix — used by the Desk page so it can
        # pick up acceptance reports without paging through every
        # artifact in the round (a 7-agent round has 60+ deliverables).
        file_path_prefix = self.request.query_params.get('file_path_prefix')
        if file_path_prefix:
            qs = qs.filter(file_path__startswith=file_path_prefix)
        return qs

    @extend_schema(tags=["交付物"], summary="交付物内容")
    @action(detail=True, methods=['get'])
    def content(self, request, pk=None):
        """Get artifact content.

        GET /api/v1/execution/artifacts/{id}/content/

        Returns the artifact content from DB or S3.
        For large S3-stored artifacts, use the download_url instead.
        """
        from .storage import get_artifact_content, MAX_DIRECT_DOWNLOAD_BYTES

        artifact = self.get_object()

        # Check size limit for direct download
        if artifact.size_bytes > MAX_DIRECT_DOWNLOAD_BYTES:
            raise BusinessError(4070005)

        content = get_artifact_content(artifact)

        if content is None:
            raise BusinessError(4070004)

        return Response({
            'id': str(artifact.id),
            'file_path': artifact.file_path,
            'content': content,
            'content_hash': artifact.content_hash,
            'size_bytes': artifact.size_bytes,
            'change_type': artifact.change_type,
            'additions': artifact.additions,
            'deletions': artifact.deletions,
            'author_agent_name': artifact.author_agent_name,
        })

    @extend_schema(tags=["交付物"], summary="交付物下载链接")
    @action(detail=True, methods=['get'])
    def download_url(self, request, pk=None):
        """Get download URL for artifact.

        GET /api/v1/execution/artifacts/{id}/download_url/

        Returns CloudFront URL for S3-stored artifacts,
        or direct content for DB-stored artifacts.
        """
        from .storage import get_artifact_url, get_presigned_url

        artifact = self.get_object()

        # Get URL expiration from query params (default 1 hour)
        expires_in = int(request.query_params.get('expires_in', 3600))
        expires_in = min(max(expires_in, 60), 86400)  # Clamp between 1 min and 24 hours

        if artifact.s3_key:
            # Get presigned URL for S3-stored artifact
            url = get_presigned_url(artifact.s3_key, expires_in=expires_in)
            if url:
                return Response({
                    'id': str(artifact.id),
                    'file_path': artifact.file_path,
                    'download_url': url,
                    'expires_in': expires_in,
                    'storage_type': 's3',
                })
            else:
                raise BusinessError(5070002)
        else:
            # Content stored in DB, no URL needed
            return Response({
                'id': str(artifact.id),
                'file_path': artifact.file_path,
                'download_url': None,
                'storage_type': 'database',
                'message': 'Content available directly via /content/ endpoint',
            })


@extend_schema_view(
    list=extend_schema(tags=["周期执行"], summary="周期任务列表"),
    create=extend_schema(tags=["周期执行"], summary="创建周期任务"),
    retrieve=extend_schema(tags=["周期执行"], summary="周期任务详情"),
    partial_update=extend_schema(tags=["周期执行"], summary="更新周期任务"),
    destroy=extend_schema(tags=["周期执行"], summary="删除周期任务"),
)
class ScheduledRoundViewSet(TenantQuerySetMixin, viewsets.ModelViewSet):
    """CRUD + pause/resume for recurring execution schedules (P2).

    list:    GET    /api/v1/execution/scheduled-rounds/?project=<id>
    create:  POST   /api/v1/execution/scheduled-rounds/
    detail:  GET    /api/v1/execution/scheduled-rounds/{id}/
    update:  PATCH  /api/v1/execution/scheduled-rounds/{id}/
    delete:  DELETE /api/v1/execution/scheduled-rounds/{id}/
    pause:   POST   /api/v1/execution/scheduled-rounds/{id}/pause/
    resume:  POST   /api/v1/execution/scheduled-rounds/{id}/resume/

    Firing itself is owned by the Celery Beat dispatcher
    (``execution.scheduled_rounds.dispatch_scheduled_rounds``); this
    ViewSet only manages the schedule rows. PUT is disabled — partial
    updates keep dispatch bookkeeping fields intact.
    """

    queryset = ScheduledRound.objects.all()
    serializer_class = ScheduledRoundSerializer
    permission_classes = [IsAuthenticatedOrAPIKey]
    http_method_names = ['get', 'post', 'patch', 'delete']

    def get_queryset(self):
        qs = super().get_queryset()
        project_id = self.request.query_params.get('project')
        if project_id:
            qs = qs.filter(project_id=project_id)
        return qs

    @extend_schema(tags=["周期执行"], summary="暂停周期任务")
    @action(detail=True, methods=['post'])
    def pause(self, request, pk=None):
        """Disable the schedule; in-flight rounds are unaffected."""
        sched = self.get_object()
        sched.enabled = False
        sched.save(update_fields=['enabled', 'updated_at'])
        return Response(self.get_serializer(sched).data)

    @extend_schema(tags=["周期执行"], summary="恢复周期任务")
    @action(detail=True, methods=['post'])
    def resume(self, request, pk=None):
        """Re-enable the schedule and clear the failure streak.

        ``next_run_at`` is left untouched: a past timestamp simply
        means the next Beat tick (≤5 min) may fire immediately.
        """
        sched = self.get_object()
        sched.enabled = True
        sched.consecutive_failures = 0
        sched.save(update_fields=[
            'enabled', 'consecutive_failures', 'updated_at',
        ])
        return Response(self.get_serializer(sched).data)

    @extend_schema(tags=["周期执行"], summary="周期任务运营场景模板库")
    @action(detail=False, methods=['get'])
    def templates(self, request):
        """Return the curated operational-scenario schedule templates.

        A static, tenant-independent catalogue used by the "从模板创建"
        flow to prefill the create form. Returned verbatim (no pagination
        or serializer) — see ``execution.schedule_templates``.
        """
        from .schedule_templates import SCHEDULE_TEMPLATES
        return Response(SCHEDULE_TEMPLATES)


@extend_schema(tags=["执行"], summary="启动项目执行", methods=["POST"])
class ProjectExecuteView(APIView):
    """Start project execution.

    POST /api/v1/projects/{id}/execute/
    """

    permission_classes = [IsAuthenticatedOrAPIKey]

    @staticmethod
    def _structured_requirement_text(project, fallback: str) -> str:
        """Build execution scope from the rows the worker will activate.

        The browser conversation contains every historical iteration, often
        including mutually exclusive copy changes.  Once extraction has
        produced structured requirements, the rows selected by the shared
        first-round/continuation policy and their
        delivery standards are the authoritative scope.  The submitted text
        remains a fallback for conversations without extracted requirements.
        """
        if not project.main_conversation_id:
            return fallback

        from api.models import Requirement
        from execution.requirement_scope import requirements_for_round

        requirements = list(
            requirements_for_round(project, Requirement, ExecutionRound)
            .select_for_update()
            .prefetch_related("delivery_standards")
            .order_by("created_at", "id")
        )
        if not requirements:
            return fallback

        type_labels = {
            Requirement.RequirementType.CONSTRAINT: "约束",
            Requirement.RequirementType.PREFERENCE: "偏好",
            Requirement.RequirementType.DELIVERY_STANDARD: "交付标准",
        }
        lines = ["当前待执行的结构化需求："]
        for index, requirement in enumerate(requirements, start=1):
            type_label = type_labels.get(requirement.type)
            if type_label:
                lines.append(f"[{type_label}] {requirement.content}")
            else:
                lines.append(f"{index}. {requirement.content}")
            if requirement.role:
                lines.append(f"   负责人领域：{requirement.role}")
            standards = list(requirement.delivery_standards.all())
            if standards:
                lines.append("   验收标准：")
                lines.extend(
                    f"   - {standard.content}" for standard in standards
                )
        return "\n".join(lines)

    def post(self, request, project_id):
        from api.models import Project

        # Get project
        project = get_object_or_404(Project, pk=project_id)
        tenant = getattr(request, 'tenant', None)

        # Verify tenant access
        if tenant and project.tenant and project.tenant != tenant:
            return Response(
                {'error': 'Access denied'},
                status=status.HTTP_403_FORBIDDEN
            )

        # Tier-based quota checks
        if tenant:
            from tenants.guards import check_credits_balance, check_concurrent_tasks

            can, msg = check_credits_balance(tenant)
            if not can:
                # Surface the real on-record credits_balance so the modal
                # can display the actual deficit (negative values allowed
                # under overdraft semantics — see check_credits_balance).
                raise BusinessError(
                    4050003,
                    params={"balance": str(tenant.credits_balance)},
                )

            can, msg = check_concurrent_tasks(tenant)
            if not can:
                # Surface the real tier / running count / tier-cap so the
                # modal can render an actionable message instead of "N/A".
                # ExecutionRound 已在模块顶部 import (line 25);函数内
                # 再写 from .models import ExecutionRound 会让 Python 把
                # 整个 post() 里的 ExecutionRound 视为 local var,quota
                # check 走通分支时 line 547 (existing_active_round 查询)
                # UnboundLocalError. 661 实证: 2026-05-13 00:31/00:36
                # 两次 /api/v1/projects/661/execute/ 500.
                from tenants.tier_config import get_effective_limits

                running = ExecutionRound.objects.filter(
                    tenant=tenant,
                    status__in=("pending", "running"),
                ).count()
                limits = get_effective_limits(tenant)
                raise BusinessError(
                    4050002,
                    params={
                        "tier": tenant.effective_tier,
                        "current": str(running),
                        "max": str(limits.max_concurrent_tasks),
                    },
                )

        # Validate input
        serializer = ExecutionStartSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        data = serializer.validated_data

        # Check if there's already a running or pending execution round
        # This prevents duplicate execution rounds from being created
        existing_active_round = ExecutionRound.objects.filter(
            project=project,
            status__in=['pending', 'running']
        ).order_by('-created_at').first()

        if existing_active_round:
            logger.warning(
                f"[ExecutionStartView] Project {project_id} already has an active "
                f"execution round: {existing_active_round.id} (status: {existing_active_round.status})"
            )
            raise BusinessError(4070003, params={"current_status": existing_active_round.status})

        # Get next round number
        last_round = ExecutionRound.objects.filter(project=project).order_by('-round_number').first()
        next_round_number = (last_round.round_number + 1) if last_round else 1

        # Persist the round, its progress, and the lifecycle pointer as one
        # unit before any worker can observe or start the new execution.
        with transaction.atomic():
            requirement_text = self._structured_requirement_text(
                project,
                data['requirement'],
            )
            execution_round = ExecutionRound.objects.create(
                tenant=tenant,
                project=project,
                round_number=next_round_number,
                requirement_text=requirement_text,
                options={
                    'max_rounds': data['max_rounds'],
                    'parallel': data['parallel'],
                    'pr_mode': data['pr_mode'],
                    'skip_validation': data['skip_validation'],
                    'edit_mode': data['edit_mode'],
                    'submitted_requirement': data['requirement'],
                },
                status='pending',
            )

            ExecutionProgress.objects.create(
                execution_round=execution_round,
                current_phase='queued',
                total_requirements=1,  # Will be updated during execution
            )

            project.latest_execution_round_id = str(execution_round.id)
            project.save(update_fields=['latest_execution_round_id'])

            # Team initialization is part of launch preparation. If it fails,
            # roll back the pending round and pointer so a retry is not
            # blocked.
            self._ensure_team_members(project)

        # Try Celery first, fallback to thread execution
        task_id = None
        use_thread = False

        try:
            # Check if Redis/Celery is available with a short timeout
            from django.conf import settings
            import redis as redis_lib

            redis_url = getattr(settings, 'CELERY_BROKER_URL', 'redis://localhost:6379/0')
            r = redis_lib.from_url(redis_url, socket_connect_timeout=2)
            r.ping()  # Test connection

            # Redis is available, use Celery (A2A 架构)
            from orchestration.tasks import execute_project_a2a

            # Max-tier users get priority queue
            queue = None
            if tenant:
                from tenants.tier_config import get_effective_limits
                if get_effective_limits(tenant).has_priority_queue:
                    queue = getattr(settings, 'CELERY_PRIORITY_QUEUE', None)

            task = execute_project_a2a.apply_async(
                args=[str(execution_round.id)],
                queue=queue,
            )
            task_id = task.id
            execution_round.celery_task_id = task_id
            execution_round.save(update_fields=['celery_task_id'])
        except Exception as e:
            # Celery/Redis not available, use thread-based execution
            import threading
            logger.warning(f'Celery not available ({e}), using thread execution')
            use_thread = True

            def run_in_thread():
                """Run A2A execution in a background thread (no Celery)."""
                import asyncio
                try:
                    from orchestration.tasks import _execute_a2a_async

                    class _FakeCeleryTask:
                        class request:
                            id = f'thread-{execution_round.id}'

                    loop = asyncio.new_event_loop()
                    asyncio.set_event_loop(loop)
                    try:
                        loop.run_until_complete(
                            _execute_a2a_async(
                                str(execution_round.id), _FakeCeleryTask()
                            )
                        )
                    finally:
                        loop.close()

                    logger.info(f'Thread A2A execution completed: {execution_round.id}')
                except Exception as ex:
                    import traceback
                    error_msg = f'{type(ex).__name__}: {str(ex)}'
                    logger.error(f'Thread A2A execution failed: {error_msg}')
                    logger.error(traceback.format_exc())
                    try:
                        from execution.models import ExecutionRound as ER
                        er = ER.objects.get(id=execution_round.id)
                        er.fail(error_msg)
                    except Exception:
                        pass

            thread = threading.Thread(target=run_in_thread, daemon=True)
            thread.start()
            task_id = f'thread-{execution_round.id}'

        return Response(
            {
                'execution_round_id': str(execution_round.id),  # snake_case for backward compatibility
                'executionRoundId': str(execution_round.id),    # camelCase for frontend
                'task_id': task_id,
                'taskId': task_id,                              # camelCase for frontend
                'status': 'started',
                'round_number': next_round_number,
                'roundNumber': next_round_number,               # camelCase for frontend
                'execution_mode': 'thread' if use_thread else 'celery',
                'executionMode': 'thread' if use_thread else 'celery',  # camelCase for frontend
            },
            status=status.HTTP_202_ACCEPTED
        )

    def _ensure_team_members(self, project):
        """Ensure project has team members.

        If the project has no team members, create them from available agents.
        This ensures the frontend WorkPreview page has data to display.
        """
        from api.models import Agent, TeamMember

        # Check if project already has team members
        if project.team_members.exists():
            return

        # Get all available agents
        agents = Agent.objects.all()[:6]  # Limit to 6 team members

        # Create team members for each agent
        for agent in agents:
            TeamMember.objects.create(
                project=project,
                agent=agent,
                role=agent.duty or agent.name,
                status='Await',
                time_spent='0mins',
                cost=0,
                progress=0,
                progress_total=100,
            )

        # Update project member count
        project.member_count = project.team_members.count()
        project.save(update_fields=['member_count'])


@extend_schema(tags=["执行"], summary="活跃执行列表", methods=["GET"])
class ActiveExecutionsView(APIView):
    """Get currently running executions.

    GET /api/v1/execution/active/
    """

    permission_classes = [IsAuthenticatedOrAPIKey]

    def get(self, request):
        tenant = getattr(request, 'tenant', None)

        qs = ExecutionRound.objects.filter(status__in=['pending', 'running'])
        if tenant:
            qs = qs.filter(tenant=tenant)

        # Optional project filter
        project_id = request.query_params.get('project')
        if project_id:
            qs = qs.filter(project_id=project_id)

        serializer = ExecutionRoundListSerializer(qs, many=True)
        return Response(serializer.data)


@extend_schema(tags=["Agent 管理"], summary="批量生成 Agent 头像", methods=["POST"])
class GenerateAvatarsView(APIView):
    """Generate avatars for agents using MiniMax image-01.

    POST /api/v1/agents/generate-avatars/
    """

    permission_classes = [IsAuthenticatedOrAPIKey]

    def post(self, request):
        from .serializers import (
            AvatarGenerationRequestSerializer,
            AvatarGenerationResponseSerializer,
        )
        from .image_generation import generate_avatars_batch

        # Validate input
        serializer = AvatarGenerationRequestSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        agents = serializer.validated_data['agents']
        style = serializer.validated_data.get('style', 'professional')

        # Generate avatars
        try:
            results = generate_avatars_batch(agents, style=style)
        except Exception as e:
            raise BusinessError(5070002) from e

        # Update Agent model avatar field for successful generations
        from api.models import Agent

        for r in results:
            if r.get('avatar_url') and r.get('agent_id'):
                try:
                    Agent.objects.filter(id=int(r['agent_id'])).update(
                        avatar=r['avatar_url'],
                    )
                except (ValueError, TypeError):
                    # agent_id might not be a valid int (e.g. temp Metaso ID)
                    pass

        # Count successes and failures
        success_count = sum(1 for r in results if r.get('avatar_url'))
        error_count = len(results) - success_count

        response_data = {
            'results': results,
            'success_count': success_count,
            'error_count': error_count,
        }

        # Serialize response
        response_serializer = AvatarGenerationResponseSerializer(data=response_data)
        if not response_serializer.is_valid():
            raise BusinessError(5070002)

        return Response(response_serializer.validated_data, status=status.HTTP_200_OK)

def _infer_template_from_name(name: str) -> str:
    """Infer an Agent.template from the agent's display name.

    Keeps consistency with migration 0045_populate_agent_template.py
    so newly created agents get the same template assignment the
    migration applied to legacy agents. Without this, Agent.objects
    .create(...) relies on the model field default (code-frontend),
    which silently mislabels backend/design/content agents and breaks
    _auto_partition_repos downstream (all agents → single frontend repo).

    Args:
        name: Agent display name (e.g. "后端开发工程师").

    Returns:
        Template id: code-backend | code-frontend | design | research.
    """
    name_lower = (name or "").lower()
    rules = [
        (["后端", "backend", "全栈"], "code-backend"),
        (["前端", "frontend", "fullstack"], "code-frontend"),
        (["ui", "设计", "design", "ux"], "design"),
        (
            ["分析", "策划", "调研", "research", "内容", "创作",
             "客服", "运营", "物流", "市场", "编辑", "文案",
             "产品", "法务"],
            "research",
        ),
    ]
    for keywords, template in rules:
        if any(kw.lower() in name_lower for kw in keywords):
            return template
    return "code-frontend"


def _build_manifest_json_from_spec(spec: dict) -> dict:
    """Build a manifest_json dict from an agent spec.

    Normalizes the spec into a standard manifest structure. If the spec
    is already a valid manifest dict (has 'id' and 'name'), returns as-is.

    Args:
        spec (`dict`):
            Agent specification from Metaso or custom agent creation.

    Returns:
        `dict`:
            Normalized manifest dict suitable for Agent.manifest_json.
    """
    try:
        from agentscope.ones.manifest import AgentManifest

        manifest = AgentManifest.from_dict(spec)
        return manifest.to_dict()
    except Exception:
        # Fallback: store raw spec if AgentManifest parsing fails
        return spec


def _trigger_agent_embedding(agent) -> None:
    """Trigger async embedding generation for an agent.

    Best-effort: logs warning on failure but never raises.

    Args:
        agent: Agent model instance.
    """
    try:
        from execution.services.agent_embedding import trigger_embed_agent

        trigger_embed_agent(agent)
    except Exception as e:
        logger.warning(f"[AgentEmbedding] Failed to trigger embedding for {agent.agent_no}: {e}")


@extend_schema(tags=["Agent 管理"], summary="创建搜索引擎 Agent", methods=["POST"])
class CreateMetasoAgentView(APIView):
    """Create a real agent from Metaso agent specification.

    POST /api/v1/agents/create-metaso/
    """

    permission_classes = [IsAuthenticatedOrAPIKey]

    def post(self, request):
        from api.models import Agent, Project
        from api.serializers import AgentSerializer
        from .serializers import CreateMetasoAgentRequestSerializer

        # Validate input
        serializer = CreateMetasoAgentRequestSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        spec = serializer.validated_data['spec']
        project_id = serializer.validated_data['project_id']

        # Verify project exists
        project = get_object_or_404(Project, pk=project_id)
        tenant = getattr(request, 'tenant', None)

        # Verify tenant access
        if tenant and project.tenant and project.tenant != tenant:
            return Response(
                {'error': 'Access denied'},
                status=status.HTTP_403_FORBIDDEN
            )

        # Generate a unique agent_no
        import uuid
        agent_no = f"metaso_{uuid.uuid4().hex[:8]}"

        # Build manifest_json from spec
        manifest_json = _build_manifest_json_from_spec(spec)

        # Create the agent with full spec data for matching
        agent = Agent.objects.create(
            name=spec['name'],
            agent_no=agent_no,
            duty=spec.get('domains', [''])[0] if spec.get('domains') else '',
            detail=spec['description'],
            preview='',
            avatar='',
            cost_per_min=0.0,
            # Store tags/domains for agent matching/reuse
            tags=spec.get('tags', spec.get('skills', [])),
            domains=spec.get('domains', []),
            profile_json=spec,
            manifest_json=manifest_json,
            source_type=Agent.SourceType.METASO,
            tenant=tenant,
            template=_infer_template_from_name(spec['name']),
        )

        # Trigger async embedding generation
        _trigger_agent_embedding(agent)

        # Return created agent
        agent_serializer = AgentSerializer(agent)
        return Response({
            'agent': agent_serializer.data,
        }, status=status.HTTP_201_CREATED)


@extend_schema(tags=["Agent 管理"], summary="批量创建搜索引擎 Agent", methods=["POST"])
class BatchCreateMetasoAgentView(APIView):
    """Batch create agents from Metaso agent specifications.

    POST /api/v1/agents/batch-create-metaso/

    Creates multiple agents in a single request for better performance.
    """

    permission_classes = [IsAuthenticatedOrAPIKey]

    def post(self, request):
        from api.models import Agent, Project
        from .serializers import (
            BatchCreateMetasoAgentRequestSerializer,
            BatchCreateMetasoAgentResponseSerializer,
        )
        import uuid

        # Validate input
        serializer = BatchCreateMetasoAgentRequestSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        project_id = serializer.validated_data['project_id']
        agents_data = serializer.validated_data['agents']

        # Verify project exists
        project = get_object_or_404(Project, pk=project_id)
        tenant = getattr(request, 'tenant', None)

        # Verify tenant access
        if tenant and project.tenant and project.tenant != tenant:
            return Response(
                {'error': 'Access denied'},
                status=status.HTTP_403_FORBIDDEN
            )

        results = []
        success_count = 0
        error_count = 0

        for item in agents_data:
            role = item['role']
            spec = item['spec']

            try:
                # Generate a unique agent_no
                agent_no = f"metaso_{uuid.uuid4().hex[:8]}"

                # Build manifest_json from spec
                manifest_json = _build_manifest_json_from_spec(spec)

                # Create the agent with full spec data for matching
                agent = Agent.objects.create(
                    name=spec['name'],
                    agent_no=agent_no,
                    duty=spec.get('domains', [''])[0] if spec.get('domains') else '',
                    detail=spec['description'],
                    preview='',
                    avatar='',
                    cost_per_min=0.0,
                    # Store tags/domains for agent matching/reuse
                    tags=spec.get('tags', spec.get('skills', [])),
                    domains=spec.get('domains', []),
                    profile_json=spec,
                    manifest_json=manifest_json,
                    source_type=Agent.SourceType.METASO,
                    tenant=tenant,
                    template=_infer_template_from_name(spec['name']),
                )

                # Trigger async embedding generation
                _trigger_agent_embedding(agent)

                results.append({
                    'role': role,
                    'agent_id': agent.id,
                    'success': True,
                    'error': None,
                })
                success_count += 1

            except Exception as e:
                results.append({
                    'role': role,
                    'agent_id': 0,
                    'success': False,
                    'error': str(e),
                })
                error_count += 1

        response_data = {
            'results': results,
            'success_count': success_count,
            'error_count': error_count,
        }

        response_serializer = BatchCreateMetasoAgentResponseSerializer(data=response_data)
        if response_serializer.is_valid():
            return Response(response_serializer.validated_data, status=status.HTTP_201_CREATED)
        return Response(response_data, status=status.HTTP_201_CREATED)


@extend_schema(tags=["执行回调"], summary="工具执行回调", methods=["POST"])
class ToolCallbackView(APIView):
    """接收容器内 Task Agent 的工具执行结果回调。

    POST /api/v1/execution/tool-callback/

    这是内部 API，由 ECS 容器内的 Task Agent 调用。
    不需要用户认证，但应限制来源 IP（VPC 内部）。
    """

    # 内部回调，不需要用户认证
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        """处理工具执行完成回调"""
        import logging
        from .models import ExecutionRound, ExecutionCheckpoint
        from .tasks import agent_reasoning_task, acceptance_completion_task

        logger = logging.getLogger(__name__)

        data = request.data
        task_id = data.get('task_id')
        checkpoint_id = data.get('checkpoint_id')
        execution_round_id = data.get('execution_round_id')
        tool_call_id = data.get('tool_call_id')
        success = data.get('success', False)
        result = data.get('result')
        error = data.get('error')
        duration_ms = data.get('duration_ms', 0)
        usage = data.get('usage', {})

        logger.info(
            f"[ToolCallback] Received callback: task_id={task_id}, "
            f"checkpoint_id={checkpoint_id}, success={success}"
        )

        if not checkpoint_id or not execution_round_id:
            return Response(
                {'error': 'Missing checkpoint_id or execution_round_id'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            execution_round = ExecutionRound.objects.get(id=execution_round_id)
            checkpoint = ExecutionCheckpoint.objects.get(id=checkpoint_id)
        except ExecutionRound.DoesNotExist:
            logger.error(f"[ToolCallback] ExecutionRound not found: {execution_round_id}")
            return Response(
                {'error': 'ExecutionRound not found'},
                status=status.HTTP_404_NOT_FOUND
            )
        except ExecutionCheckpoint.DoesNotExist:
            logger.error(f"[ToolCallback] Checkpoint not found: {checkpoint_id}")
            return Response(
                {'error': 'Checkpoint not found'},
                status=status.HTTP_404_NOT_FOUND
            )

        # 入口守卫：如果 round 已终结（cancelled/failed/completed），
        # 忽略残留回调，防止僵尸 ECS 容器的迟到回调触发新的 celery 任务链
        if execution_round.status in ('cancelled', 'failed', 'completed'):
            logger.info(
                f"[ToolCallback] Ignoring callback for terminated round "
                f"{execution_round_id} (status={execution_round.status}), "
                f"checkpoint={checkpoint_id}"
            )
            return Response({'status': 'ignored', 'reason': 'round_terminated'})

        # 更新 checkpoint 的工具结果（原子操作，防止并发回调竞争）
        all_done = False
        if tool_call_id:
            from django.db import transaction

            with transaction.atomic():
                cp = ExecutionCheckpoint.objects.select_for_update().get(
                    id=checkpoint_id,
                )
                if success:
                    serialized_result = self._serialize_result(result)
                    cp.tool_results[tool_call_id] = serialized_result
                    logger.info(
                        f"[ToolCallback] Tool result added for {tool_call_id}"
                    )
                else:
                    cp.tool_results[tool_call_id] = {
                        'error': True,
                        'message': error or 'Unknown error',
                    }
                    logger.error(
                        f"[ToolCallback] Tool error for {tool_call_id}: {error}"
                    )
                all_done = len(cp.tool_results) >= len(cp.pending_tool_calls)
                cp.save(update_fields=['tool_results', 'updated_at'])

            # Refresh in-memory object so downstream code sees updated results
            checkpoint.refresh_from_db()

        # 更新 usage 统计 & 创建 UsageRecord
        if usage:
            try:
                input_tokens = usage.get('input_tokens', 0)
                output_tokens = usage.get('output_tokens', 0)
                total_tokens = usage.get('total_tokens', 0) or (input_tokens + output_tokens)

                if total_tokens:
                    execution_round.total_tokens = (execution_round.total_tokens or 0) + total_tokens
                    execution_round.save(update_fields=['total_tokens', 'updated_at'])

                # 创建 UsageRecord 以追踪 Claude Code 的 token 消耗
                if input_tokens > 0 or output_tokens > 0:
                    self._save_claude_code_usage_record(
                        execution_round=execution_round,
                        checkpoint=checkpoint,
                        tool_call_id=tool_call_id or '',
                        usage=usage,
                        duration_ms=duration_ms,
                    )
            except Exception as e:
                logger.warning(f"[ToolCallback] Failed to update usage: {e}")

        # 发布 SSE 事件
        try:
            from observability.pubsub import publish_tool_event, publish_execution_progress
            from .hivecore_runner import get_node_agent_name, get_node_agent_no

            # 获取 agent 友好名称和稳定 agent_no
            task_graph_state = execution_round.task_graph_state
            display_name = get_node_agent_name(task_graph_state, checkpoint.node_id) if task_graph_state else checkpoint.agent_id
            display_name = display_name or checkpoint.agent_id
            agent_no = get_node_agent_no(task_graph_state, checkpoint.node_id) if task_graph_state else checkpoint.agent_id
            agent_no = agent_no or checkpoint.agent_id

            publish_tool_event(
                execution_round_id=execution_round_id,
                tenant_id=str(execution_round.tenant_id) if execution_round.tenant_id else None,
                tool_name='claude_code_edit',
                agent_id=agent_no,
                agent_name=display_name,
                tool_input={},
                tool_output=str(result)[:500] if result else (error or ''),
                success=success,
                duration_ms=duration_ms,
                event_subtype='tool_result',
            )
            logger.info(f"[ToolCallback] Published tool_result SSE event")

            # 发布 execution_progress 事件（包含实时 usage 统计）
            if execution_round.tenant_id:
                try:
                    from observability.models import UsageRecord
                    from django.db.models import Sum, Count

                    project_id = str(execution_round.project_id)
                    stats = UsageRecord.objects.filter(project_id=project_id).aggregate(
                        total_tokens=Sum('total_tokens'),
                        total_cost=Sum('cost_usd'),
                        total_calls=Count('id'),
                    )
                    total_tokens = stats['total_tokens'] or 0
                    total_cost_usd = float(stats['total_cost'] or 0)
                    total_llm_calls = stats['total_calls'] or 0

                    publish_execution_progress(
                        execution_round_id=execution_round_id,
                        tenant_id=str(execution_round.tenant_id),
                        status=execution_round.status,
                        phase='executing',
                        current_agent=display_name,
                        message=f'Tool completed: {tool_call_id}',
                        total_tokens=total_tokens,
                        total_cost_usd=total_cost_usd,
                        total_llm_calls=total_llm_calls,
                    )
                    logger.info(f"[ToolCallback] Published execution_progress with usage: tokens={total_tokens}, cost=¥{total_cost_usd:.4f}")
                except Exception as usage_err:
                    logger.debug(f"[ToolCallback] Failed to publish usage progress: {usage_err}")

        except Exception as e:
            logger.warning(f"[ToolCallback] Failed to publish SSE event: {e}")

        # 同步文件树（从 ECS 容器提取生成的文件）
        if success and execution_round.ecs_context:
            try:
                from asgiref.sync import async_to_sync
                from src.agentscope.scripts._aws_runtime import AWSRuntimeWorkspace
                from .tasks import sync_filetree_incremental

                ecs_ctx = execution_round.ecs_context
                task_arn = ecs_ctx.get('task_arn')
                cluster = ecs_ctx.get('cluster', 'hivecore-cluster')
                region = ecs_ctx.get('region', 'ap-northeast-1')

                if task_arn:
                    # 创建 workspace 并 attach 到 ECS 任务
                    workspace = AWSRuntimeWorkspace(
                        execution_id=f"exec-{execution_round_id[:8]}",
                        tenant_id=str(execution_round.tenant_id) if execution_round.tenant_id else f"tenant-{execution_round.project_id}",
                        project_id=str(execution_round.project_id) if execution_round.project_id else None,
                        cluster_name=cluster,
                        region=region,
                    )
                    async_to_sync(workspace.attach)(task_arn)

                    # 同步文件
                    sync_filetree_incremental(
                        execution_round,
                        workspace,
                        agent_name=checkpoint.agent_id,
                        tool_name='claude_code_edit',
                    )
                    logger.info(f"[ToolCallback] Synced filetree for round {execution_round_id}")
            except Exception as sync_err:
                logger.warning(f"[ToolCallback] Failed to sync filetree: {sync_err}")

        # 检查是否所有工具都完成
        if all_done:
            # Atomically transition suspended → resuming so that only ONE
            # callback (in case of concurrent arrivals) triggers the next
            # reasoning task.
            if not checkpoint.try_mark_resuming():
                logger.info(
                    f"[ToolCallback] Checkpoint {checkpoint_id} already picked up, "
                    f"skipping duplicate trigger"
                )
                return Response({'status': 'ok', 'note': 'already_resuming'})

            # 刷新获取最新状态
            execution_round.refresh_from_db()

            # 如果已经进入 acceptance 或 completed 阶段，忽略非 acceptance 回调
            if execution_round.execution_phase in ('acceptance', 'finalizing', 'completed'):
                is_acceptance = request.data.get('is_acceptance', False)
                if not is_acceptance:
                    logger.info(
                        f"[ToolCallback] Ignoring late callback in {execution_round.execution_phase} phase, "
                        f"checkpoint={checkpoint_id}, agent={checkpoint.agent_id}"
                    )
                    return Response({'status': 'ignored', 'reason': 'late_callback'})

            # is_acceptance 从请求数据中获取
            is_acceptance = request.data.get('is_acceptance', False)

            if is_acceptance:
                # 检查是否为多步验收
                cp_agent_state = checkpoint.agent_state or {}
                if cp_agent_state.get('acceptance_steps'):
                    from .tasks import acceptance_step_handler
                    logger.info(
                        f"[ToolCallback] Multi-step acceptance, triggering step_handler "
                        f"(step {cp_agent_state.get('current_step_index', 0)})"
                    )
                    acceptance_step_handler.delay(execution_round_id, checkpoint_id)
                else:
                    logger.info(
                        f"[ToolCallback] Single-step acceptance, "
                        f"triggering acceptance_completion_task"
                    )
                    acceptance_completion_task.delay(execution_round_id, checkpoint_id)
            elif checkpoint.agent_id and checkpoint.agent_id.startswith('merge_agent_'):
                from .tasks import merge_completion_task
                logger.info(
                    f"[ToolCallback] Merge agent completed, triggering merge_completion_task "
                    f"(agent_id={checkpoint.agent_id})"
                )
                merge_completion_task.delay(execution_round_id, checkpoint_id)
            else:
                logger.info(f"[ToolCallback] All tools completed, triggering agent_reasoning_task")
                agent_reasoning_task.delay(
                    execution_round_id,
                    checkpoint.agent_id,
                    checkpoint.node_id,
                    checkpoint_id,
                )

        return Response({'status': 'ok'})

    def _serialize_result(self, result):
        """序列化工具结果，确保 JSON 兼容"""
        if result is None:
            return None

        if isinstance(result, dict):
            # 提取有用信息
            return {
                'type': result.get('type', 'result'),
                'result': result.get('result', result.get('output', str(result))),
            }

        return {'result': str(result)}

    def _save_claude_code_usage_record(
        self,
        execution_round,
        checkpoint,
        tool_call_id: str,
        usage: dict,
        duration_ms: float,
    ):
        """Save Claude Code token usage to UsageRecord and deduct from wallet.

        Args:
            execution_round: ExecutionRound instance.
            checkpoint: ExecutionCheckpoint instance.
            tool_call_id: Tool call identifier.
            usage: Usage dict from Task Agent callback containing
                   input_tokens, output_tokens, total_cost_usd, model, etc.
            duration_ms: Tool execution duration in milliseconds.
        """
        import logging
        from django.utils import timezone
        from observability.models import UsageRecord

        logger = logging.getLogger(__name__)

        input_tokens = usage.get('input_tokens', 0)
        output_tokens = usage.get('output_tokens', 0)
        total_tokens = usage.get('total_tokens', 0) or (input_tokens + output_tokens)
        model_name = usage.get('model', '') or 'MiniMax-M2.5'

        # 优先使用 Claude Code 自己计算的成本（最精确）
        total_cost_usd = usage.get('total_cost_usd')
        if total_cost_usd is None or total_cost_usd == 0:
            # 回退：使用定价表计算
            from src.agentscope.observability._pricing import calculate_cost
            total_cost_usd = calculate_cost(input_tokens, output_tokens, model_name)

        if total_cost_usd == 0 and total_tokens == 0:
            return

        try:
            usage_record = UsageRecord.objects.create(
                tenant=execution_round.tenant,
                project=execution_round.project,
                timestamp=timezone.now(),
                agentscope_project_id=str(execution_round.project_id),
                agentscope_agent_id=f"claude_code_{checkpoint.agent_id}",
                agent_name=f"ClaudeCode ({checkpoint.agent_id})",
                model_name=model_name,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=total_tokens,
                cost_usd=total_cost_usd,
                duration_ms=duration_ms or 0,
                span_id=tool_call_id,
            )

            logger.info(
                f"[ToolCallback] Saved ClaudeCode UsageRecord: "
                f"model={model_name}, input={input_tokens}, output={output_tokens}, "
                f"cost_usd=${total_cost_usd:.6f}"
            )

            # 从钱包扣除 (cost is already in CNY from pricing)
            if total_cost_usd > 0 and execution_round.tenant:
                try:
                    from decimal import Decimal
                    from tenants.wallet import deduct_for_usage
                    deduct_for_usage(
                        tenant=execution_round.tenant,
                        amount=Decimal(str(total_cost_usd)),
                        usage_record=usage_record,
                        execution_round=execution_round,
                        description=(
                            f"ClaudeCode ({checkpoint.agent_id}): "
                            f"{total_tokens} tokens, model={model_name}"
                        ),
                    )
                except Exception as wallet_err:
                    logger.warning(
                        f"[ToolCallback] Wallet deduction failed: {wallet_err}"
                    )

        except Exception as e:
            logger.warning(f"[ToolCallback] Failed to save UsageRecord: {e}")


@extend_schema(tags=["执行回调"], summary="ECS 就绪回调", methods=["POST"])
class EcsReadyCallbackView(APIView):
    """Receive ECS container ready notification from Task Agent.

    POST /api/v1/execution/ecs-ready-callback/

    Called by the container Task Agent immediately after startup.
    The container has already initialized directories and git repo
    in its entrypoint script.  This view pushes the pending init
    commands (MCP config, assets, skills) to the container via Redis,
    eliminating the need for Worker-side polling.

    If no matching ExecutionRound is found (e.g. container started
    before the backend saved ecs_context), the callback is silently
    accepted — the fallback ``ecs_init_task`` will handle it.
    """

    authentication_classes = []
    permission_classes = []

    def post(self, request):
        """Handle ECS-ready callback from container Task Agent."""
        from .models import ExecutionRound
        from .tasks import (
            _push_init_task_to_container,
            _trigger_next_phase,
            _publish_progress,
        )

        data = request.data
        project_id = data.get('project_id')
        task_arn_suffix = data.get('task_arn_suffix', '')

        logger.info(
            f"[EcsReadyCallback] Received: project_id={project_id}, "
            f"task_arn_suffix={task_arn_suffix}"
        )

        if not project_id:
            return Response(
                {'error': 'Missing project_id'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Find the ExecutionRound waiting for this container
        try:
            # Match by project_id and task_arn suffix in ecs_context
            candidates = ExecutionRound.objects.filter(
                project_id=project_id,
                status='running',
                execution_phase__in=('ecs_launching', 'ecs_waiting'),
            ).select_related('project', 'tenant').order_by('-created_at')

            execution_round = None
            for candidate in candidates[:5]:
                ecs_ctx = candidate.ecs_context or {}
                arn = ecs_ctx.get('task_arn', '')
                if task_arn_suffix and arn.endswith(task_arn_suffix):
                    execution_round = candidate
                    break

            if not execution_round:
                # No matching round — container may have started before
                # backend saved ecs_context.  Accept silently; the
                # fallback ecs_init_task polling will pick it up.
                logger.info(
                    f"[EcsReadyCallback] No matching ExecutionRound for "
                    f"project={project_id}, arn_suffix={task_arn_suffix}. "
                    f"Fallback polling will handle."
                )
                return Response({'status': 'accepted', 'matched': False})

        except Exception as e:
            logger.error(f"[EcsReadyCallback] DB query failed: {e}")
            return Response({'status': 'accepted', 'matched': False})

        execution_round_id = str(execution_round.id)
        ecs_context = execution_round.ecs_context or {}
        task_arn = ecs_context.get('task_arn', '')

        # Mark container as ready (prevents ecs_init_task from
        # doing duplicate work if it fires after this callback)
        if ecs_context.get('ecs_ready'):
            logger.info(
                f"[EcsReadyCallback] Container already marked ready "
                f"for {execution_round_id}, ignoring duplicate"
            )
            return Response({'status': 'ignored', 'reason': 'already_ready'})

        ecs_context['ecs_ready'] = True
        execution_round.execution_phase = 'ecs_started'

        # Pop pending init commands
        init_commands = ecs_context.pop('pending_init_commands', [])
        execution_round.ecs_context = ecs_context
        execution_round.save(
            update_fields=['ecs_context', 'execution_phase', 'updated_at'],
        )

        logger.info(
            f"[EcsReadyCallback] Container ready for {execution_round_id}, "
            f"init_commands={len(init_commands)}"
        )

        if init_commands:
            _publish_progress(
                execution_round, 'initializing',
                f'Initializing container ({len(init_commands)} steps)', 9,
            )

            init_task_id = _push_init_task_to_container(
                execution_round, init_commands, task_arn,
            )
            execution_round.ecs_context['init_task_id'] = init_task_id
            execution_round.save(update_fields=['ecs_context', 'updated_at'])

            logger.info(
                f"[EcsReadyCallback] Init task {init_task_id} pushed "
                f"for {execution_round_id}"
            )
        else:
            logger.info(
                f"[EcsReadyCallback] No init commands, "
                f"triggering next phase for {execution_round_id}"
            )
            _publish_progress(
                execution_round, 'executing', 'Starting execution', 10,
            )
            _trigger_next_phase(execution_round)

        return Response({
            'status': 'ok',
            'execution_round_id': execution_round_id,
            'init_commands_count': len(init_commands),
        })


@extend_schema(tags=["执行回调"], summary="容器初始化回调", methods=["POST"])
class InitCallbackView(APIView):
    """Receive container init completion callback from Task Agent.

    POST /api/v1/execution/init-callback/

    Internal VPC API called by the ECS container Task Agent after
    it finishes executing init commands (MCP config, assets, skills).
    Triggers the next execution phase regardless of init success/failure
    (all init steps are non-critical).
    """

    authentication_classes = []
    permission_classes = []

    def post(self, request):
        """Handle init completion callback."""
        from .models import ExecutionRound, ExecutionProgress
        from .tasks import _trigger_next_phase, _publish_progress

        data = request.data
        task_id = data.get('task_id')
        execution_round_id = data.get('execution_round_id')
        success = data.get('success', False)
        result = data.get('result')
        error = data.get('error')
        duration_ms = data.get('duration_ms', 0)

        logger.info(
            f"[InitCallback] Received: task_id={task_id}, "
            f"execution_round_id={execution_round_id}, "
            f"success={success}, duration={duration_ms:.0f}ms"
        )

        if not execution_round_id:
            return Response(
                {'error': 'Missing execution_round_id'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            execution_round = ExecutionRound.objects.select_related(
                'project', 'tenant',
            ).get(id=execution_round_id)
        except ExecutionRound.DoesNotExist:
            logger.error(f"[InitCallback] ExecutionRound not found: {execution_round_id}")
            return Response(
                {'error': 'ExecutionRound not found'},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Verify init_task_id matches (prevent duplicate callbacks)
        ecs_context = execution_round.ecs_context or {}
        expected_task_id = ecs_context.get('init_task_id')
        if expected_task_id and task_id != expected_task_id:
            logger.warning(
                f"[InitCallback] Task ID mismatch: expected={expected_task_id}, "
                f"got={task_id}. Ignoring duplicate callback."
            )
            return Response({'status': 'ignored', 'reason': 'task_id_mismatch'})

        # Check execution round is in a valid state for this callback
        if execution_round.status == 'cancelled':
            logger.info(f"[InitCallback] Execution {execution_round_id} is cancelled, ignoring")
            return Response({'status': 'ignored', 'reason': 'cancelled'})

        # Log init results
        if result and isinstance(result, dict):
            steps = result.get('steps', [])
            succeeded = result.get('succeeded', 0)
            total = result.get('total', 0)
            logger.info(
                f"[InitCallback] Init results: {succeeded}/{total} steps succeeded"
            )
            for step_result in steps:
                if not step_result.get('success') and not step_result.get('skipped'):
                    logger.warning(
                        f"[InitCallback] Step [{step_result.get('step')}] failed: "
                        f"{step_result.get('error', 'unknown')}"
                    )

        # Store init result in ecs_context for debugging
        ecs_context['init_completed'] = True
        ecs_context['init_success'] = success
        ecs_context['init_duration_ms'] = duration_ms
        execution_round.ecs_context = ecs_context
        execution_round.save(update_fields=['ecs_context', 'updated_at'])

        # Publish SSE progress
        try:
            _publish_progress(
                execution_round, 'executing',
                'Container initialized, starting execution', 10,
            )
        except Exception as e:
            logger.warning(f"[InitCallback] Failed to publish progress: {e}")

        # Update progress tracker
        try:
            progress = execution_round.progress
            progress.update_phase('executing', '', 'Triggering round orchestrator')
        except ExecutionProgress.DoesNotExist:
            pass

        # Trigger next phase (info_gather or round_orchestrator)
        # Always trigger regardless of init success — init steps are all non-critical
        _trigger_next_phase(execution_round)

        logger.info(f"[InitCallback] Next phase triggered for {execution_round_id}")
        return Response({'status': 'ok'})


@extend_schema(tags=["执行回调"], summary="标记等待用户介入", methods=["POST"])
class MarkWaitingUserView(APIView):
    """Mark a round as ``waiting_user`` (P3 user-gate).

    POST /api/v1/execution/rounds/{pk}/mark-waiting-user/

    Internal VPC API called by the ContainerOrchestrator when its
    user-gate scanner spots an agent task blocked on a
    ``request_confirmation`` prompt. Idempotent: already-waiting rounds
    return OK; terminal rounds are ignored so a late scan can't revive them.
    """

    authentication_classes = []
    permission_classes = []

    def post(self, request, pk):
        """Transition a running round to waiting_user."""
        from .models import ExecutionRound

        try:
            round_obj = ExecutionRound.objects.get(id=pk)
        except ExecutionRound.DoesNotExist:
            return Response(
                {'error': 'ExecutionRound not found'},
                status=status.HTTP_404_NOT_FOUND,
            )

        gate = {
            'question': request.data.get('question', ''),
            'agent_id': request.data.get('agent_id', ''),
            'task_id': request.data.get('task_id', ''),
            'request_id': request.data.get('request_id', ''),
            'scope': request.data.get('scope', 'task_runtime'),
            'question_digest': request.data.get('question_digest', ''),
        }
        if not gate['question_digest']:
            gate['question_digest'] = hashlib.sha256(
                str(gate['question']).encode('utf-8')
            ).hexdigest()
        request_id = str(gate['request_id']).strip()
        with transaction.atomic():
            round_obj = ExecutionRound.objects.select_for_update().get(id=pk)
            context = round_obj.ecs_context or {}
            active = dict(context.get('user_gate') or {})
            answered = None
            for entry in reversed(context.get('user_gate_history') or []):
                if not isinstance(entry, dict):
                    continue
                if (
                    entry.get('execution_round_id') == str(round_obj.id)
                    and entry.get('scope') == gate['scope']
                    and entry.get('question_digest')
                    == gate['question_digest']
                    and (
                        gate['scope'] == 'round_preflight'
                        or entry.get('request_id') == request_id
                    )
                    and (
                        str(entry.get('answer', '')).strip()
                        or entry.get('state') in ('approved', 'rejected')
                    )
                ):
                    answered = dict(entry)
                    break
            if answered is not None:
                return Response({
                    'status': round_obj.status,
                    'note': 'already_answered',
                    'gate': answered,
                })
            if not request_id:
                if round_obj.status == 'waiting_user':
                    return Response({
                        'status': 'waiting_user', 'note': 'already_waiting',
                        'gate': active,
                    })
                if round_obj.status not in ('running', 'pending'):
                    return Response(
                        {'status': 'ignored', 'reason': round_obj.status},
                    )
                return Response(
                    {'error': 'request_id is required'},
                    status=status.HTTP_409_CONFLICT,
                )
            if round_obj.status == 'waiting_user':
                same_identity = (
                    active.get('request_id') == request_id
                    and active.get('scope') == gate['scope']
                    and active.get('question_digest')
                    == gate['question_digest']
                    and active.get('execution_round_id') == str(round_obj.id)
                )
                if same_identity:
                    return Response({
                        'status': 'waiting_user', 'note': 'idempotent',
                        'gate': active,
                    })
                replaces_stale_preflight = (
                    active.get('scope') == 'round_preflight'
                    and gate['scope'] == 'round_preflight'
                    and active.get('execution_round_id') == str(round_obj.id)
                    and active.get('request_id') != request_id
                    and active.get('question_digest')
                    != gate['question_digest']
                )
                if not replaces_stale_preflight:
                    return Response(
                        {
                            'error': 'another user gate is already active',
                            'gate': active,
                        },
                        status=status.HTTP_409_CONFLICT,
                    )
                round_obj.mark_waiting_user(gate=gate)
                active = dict(
                    (round_obj.ecs_context or {}).get('user_gate') or {}
                )
                return Response({
                    'status': 'waiting_user',
                    'note': 'replaced_stale_preflight',
                    'gate': active,
                })

            if round_obj.status not in ('running', 'pending'):
                logger.info(
                    "[MarkWaitingUser] Ignoring round %s in terminal/invalid "
                    "state %s", pk, round_obj.status,
                )
                return Response(
                    {'status': 'ignored', 'reason': round_obj.status},
                )

            round_obj.mark_waiting_user(gate=gate)
            active = dict((round_obj.ecs_context or {}).get('user_gate') or {})
        logger.info(
            "[MarkWaitingUser] Round %s -> waiting_user (agent=%s, req=%s)",
            pk, request.data.get('agent_id', ''),
            request.data.get('request_id', ''),
        )
        return Response({'status': 'waiting_user', 'gate': active})


@extend_schema(tags=["执行回调"], summary="落库续接快照 key", methods=["POST"])
class SaveContinuationKeyView(APIView):
    """Persist a rescue-uploaded continuation tarball key (overdraft path).

    POST /api/v1/execution/rounds/{pk}/save-continuation/
    Body: {"continuation_s3_key": "deliveries/.../continuation/repos.tar.gz"}

    Internal VPC API called by the ContainerOrchestrator's user-gate
    watcher after a ``user_gate_abort`` rescue upload, so the overdraft
    sweeper can fail the round without losing its in-flight work and
    continuation can restore from it. Locked merge — must not clobber
    concurrent ecs_context writers (dwell-billing checkpoints).
    """

    authentication_classes = []
    permission_classes = []

    def post(self, request, pk):
        """Merge continuation_s3_key into the round's ecs_context."""
        from django.db import transaction

        from .models import ExecutionRound

        key = str(request.data.get('continuation_s3_key', '') or '')
        if not key:
            return Response(
                {'error': 'continuation_s3_key required'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        with transaction.atomic():
            round_obj = (
                ExecutionRound.objects
                .select_for_update()
                .filter(id=pk)
                .first()
            )
            if round_obj is None:
                return Response(
                    {'error': 'ExecutionRound not found'},
                    status=status.HTTP_404_NOT_FOUND,
                )
            ctx = dict(round_obj.ecs_context or {})
            ctx['continuation_s3_key'] = key
            ExecutionRound.objects.filter(id=pk).update(ecs_context=ctx)
        logger.info(
            "[SaveContinuation] Round %s continuation_s3_key=%s", pk, key,
        )
        return Response({'status': 'saved'})


@extend_schema(tags=["执行回调"], summary="容器构建完成回调", methods=["POST"])
class FinalizeCallbackView(APIView):
    """Receive finalize completion callback from ECS container Task Agent.

    POST /api/v1/execution/finalize-callback/

    Internal VPC API called by the ECS container Task Agent after
    it finishes build + S3 upload. Performs DB operations (create
    artifacts, update round status, trigger preview decision).
    """

    authentication_classes = []
    permission_classes = []

    def post(self, request):
        """Handle finalize completion callback."""
        from .models import ExecutionRound
        from .tasks import _finalize_db_operations

        data = request.data
        task_id = data.get('task_id')
        execution_round_id = data.get('execution_round_id')
        success = data.get('success', False)
        result = data.get('result') or {}
        error = data.get('error')
        duration_ms = data.get('duration_ms', 0)

        logger.info(
            f"[FinalizeCallback] Received: task_id={task_id}, "
            f"execution_round_id={execution_round_id}, "
            f"success={success}, duration={duration_ms:.0f}ms"
        )

        if not execution_round_id:
            return Response(
                {'error': 'Missing execution_round_id'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            execution_round = ExecutionRound.objects.select_related(
                'project', 'tenant',
            ).get(id=execution_round_id)
        except ExecutionRound.DoesNotExist:
            logger.error(f"[FinalizeCallback] ExecutionRound not found: {execution_round_id}")
            return Response(
                {'error': 'ExecutionRound not found'},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Verify finalize_task_id matches (prevent duplicate callbacks)
        ecs_context = execution_round.ecs_context or {}
        expected_task_id = ecs_context.get('finalize_task_id')
        if expected_task_id and task_id != expected_task_id:
            logger.warning(
                f"[FinalizeCallback] Task ID mismatch: expected={expected_task_id}, "
                f"got={task_id}. Ignoring duplicate callback."
            )
            return Response({'status': 'ignored', 'reason': 'task_id_mismatch'})

        # Check if already completed (idempotency)
        if ecs_context.get('finalize_completed'):
            logger.info(f"[FinalizeCallback] Already completed for {execution_round_id}")
            return Response({'status': 'ignored', 'reason': 'already_completed'})

        # Check execution round is in a valid state
        if execution_round.status in ('completed', 'failed', 'cancelled'):
            logger.info(
                f"[FinalizeCallback] Execution {execution_round_id} is "
                f"{execution_round.status}, ignoring"
            )
            return Response({'status': 'ignored', 'reason': execution_round.status})

        # Mark finalize as completed in ecs_context
        ecs_context['finalize_completed'] = True
        ecs_context['finalize_success'] = success
        ecs_context['finalize_duration_ms'] = duration_ms
        execution_round.ecs_context = ecs_context
        execution_round.save(update_fields=['ecs_context', 'updated_at'])

        # Extract result data
        build_success = result.get('build_success', False)
        files_uploaded = result.get('files_uploaded') or {}
        files_list = result.get('files_list') or []

        logger.info(
            f"[FinalizeCallback] Build={'OK' if build_success else 'SKIP/FAIL'}, "
            f"uploaded={len(files_uploaded)}/{len(files_list)} files"
        )

        # Determine failed status
        failed = not success
        error_message = error or ''

        # Perform DB operations
        try:
            db_result = _finalize_db_operations(
                execution_round,
                failed=failed,
                error_message=error_message,
                build_success=build_success,
                files_uploaded=files_uploaded,
                files_list=files_list,
            )
            logger.info(
                f"[FinalizeCallback] DB operations completed: {db_result}"
            )
        except Exception as e:
            logger.error(f"[FinalizeCallback] DB operations failed: {e}")
            raise BusinessError(5070002) from e

        return Response({'status': 'ok', 'result': db_result})


def _ingest_observability_jsonl(
    execution_round, tenant_id: str, project_id: str, execution_round_id: str,
) -> int:
    """Download observability.jsonl from cloud storage and bulk-create
    TimelineEvent records.

    Returns the number of records created, or 0 if the file is missing.
    """
    import os as _os
    import json as _json

    key = (
        f"deliveries/{tenant_id}/{project_id}/"
        f"{execution_round_id}/observability.jsonl"
    )
    provider = _os.environ.get("CLOUD_PROVIDER", "aws")

    # ── Download JSONL from OSS/S3 ──
    try:
        if provider == "aliyun":
            import oss2
            auth = oss2.Auth(
                _os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_ID", ""),
                _os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_SECRET", ""),
            )
            bucket = oss2.Bucket(
                auth,
                _os.environ.get("OSS_ENDPOINT", "https://oss-cn-hangzhou.aliyuncs.com"),
                _os.environ.get("OSS_BUCKET_NAME", "pro-hive"),
            )
            raw = bucket.get_object(key).read().decode("utf-8")
        else:
            import boto3
            s3 = boto3.client("s3")
            obj = s3.get_object(
                Bucket=_os.environ.get("S3_BUCKET", "hivecore-media-1766251565"),
                Key=key,
            )
            raw = obj["Body"].read().decode("utf-8")
    except Exception:
        # File doesn't exist (older execution or upload failed)
        return 0

    if not raw.strip():
        return 0

    # ── Parse and map events ──
    from datetime import datetime as _dt
    from observability.models import TimelineEvent

    # SSE event type → TimelineEvent.event_type mapping
    _TYPE_MAP = {
        "agent_started": "agent_start",
        "agent_completed": "agent_end",
        "agent_error": "agent_end",
        "agent_thinking": "agent_start",
        "tool_called": "llm_call",
        "execution_progress": "task_status",
        "round_completed": "acceptance_end",
        "agent_artifact": "artifact_shared",
        "collaboration_message": "collaboration_message",
    }

    records = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = _json.loads(line)
        except (ValueError, _json.JSONDecodeError):
            continue

        sse_type = event.get("type", "")
        timeline_type = _TYPE_MAP.get(sse_type)
        if not timeline_type:
            continue

        data = event.get("data", {})
        ts_str = event.get("timestamp")

        # Parse original timestamp
        ts = None
        if ts_str:
            try:
                ts = _dt.fromisoformat(ts_str)
            except (ValueError, TypeError):
                pass

        # Extract a human-readable message
        message = (
            data.get("task")
            or data.get("message")
            or data.get("output")
            or data.get("error")
            or data.get("thinking_content", "")[:500]
            or data.get("description", "")
            or ""
        )

        kwargs = {
            "tenant_id": execution_round.tenant_id,
            "event_type": timeline_type,
            "agentscope_project_id": str(project_id),
            "agentscope_agent_id": data.get("agent_name", ""),
            "node_id": data.get("node_id", ""),
            "message": str(message)[:500],
            "metadata": {
                "original_type": sse_type,
                "execution_round_id": execution_round_id,
                **{k: v for k, v in data.items()
                   if k not in ("execution_round_id",)
                   and isinstance(v, (str, int, float, bool, type(None)))},
            },
        }
        if ts:
            kwargs["timestamp"] = ts

        records.append(TimelineEvent(**kwargs))

        # Dual-write: ingest into REST snapshot tables so RoundTable history
        # views (after round completes) can replay the conversation/thinking
        # streams without relying on SSE-only Centrifugo retention.
        try:
            from observability.pubsub import (
                _save_agent_thinking,
                _save_agent_collaboration,
                _save_agent_task_item,
            )
            if sse_type == "agent_thinking":
                _save_agent_thinking(
                    project_id=int(project_id),
                    agent_name=data.get("agent_name", ""),
                    content=data.get("thinking_content", "") or message,
                    event_type=data.get("thinking_type", "reasoning"),
                )
            elif sse_type == "collaboration_message":
                _save_agent_collaboration(
                    project_id=int(project_id),
                    agent_name=data.get("sender_agent_id", "")
                    or data.get("agent_name", ""),
                    content=data.get("content", "") or message,
                    event_type=data.get("msg_type", "broadcast"),
                    tag=data.get("tag", "discussion"),
                    phase=data.get("phase", ""),
                )
            elif sse_type in ("task_board_updated", "task_board"):
                for t in (data.get("tasks") or []):
                    _save_agent_task_item(
                        project_id=int(project_id),
                        agent_name=data.get("agent_name", ""),
                        task_content=t.get("description", "")
                        if isinstance(t, dict) else str(t),
                        phase=(t.get("status") if isinstance(t, dict) else "pending"),
                        progress_percent=100 if (
                            isinstance(t, dict)
                            and t.get("status") == "completed"
                        ) else 0,
                    )
        except Exception:
            # Snapshot dual-write is best-effort; TimelineEvent is the
            # source of truth and already enqueued above.
            pass

    if not records:
        return 0

    TimelineEvent.objects.bulk_create(records, batch_size=1000)
    return len(records)


@extend_schema(tags=["执行回调"], summary="编排完成回调", methods=["POST"])
class OrchestratorCallbackView(APIView):
    """Receive orchestration completion callback from ECI/ECS container.

    POST /api/v1/execution/orchestrator-callback/

    Called by the container after it finishes execution and uploads
    final_result.json to cloud storage.  Replaces the previous
    polling-based ``_wait_for_eci_container`` approach, freeing the
    Celery worker immediately after container launch.

    The handler performs all post-processing that was previously done
    inside the Celery task after the poll loop:
    - Read result from cloud storage
    - Update ExecutionRound and Project status
    - Send SSE events (completed / delivery_ready)
    - Delete the container (unless in preview keepalive)
    """

    authentication_classes = []
    permission_classes = []

    def post(self, request):
        """Handle orchestration completion callback."""
        from django.utils import timezone

        from execution.models import ExecutionRound
        from orchestration.sse_bridge import SSEBridge
        from orchestration.tasks import (
            _read_container_result_cloud,
            _update_execution_round,
        )

        data = request.data
        execution_round_id = data.get("execution_round_id")
        tenant_id = data.get("tenant_id", "")
        project_id = data.get("project_id", "")
        success = data.get("success", False)
        exit_code = data.get("exit_code")
        preview_ready = data.get("preview_ready", False)

        logger.info(
            "[OrchestratorCallback] Received: execution_round_id=%s, "
            "success=%s, exit_code=%s, preview_ready=%s",
            execution_round_id, success, exit_code, preview_ready,
        )

        if not execution_round_id:
            return Response(
                {"error": "Missing execution_round_id"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Load execution round
        try:
            execution_round = ExecutionRound.objects.select_related(
                "project",
            ).get(id=execution_round_id)
        except ExecutionRound.DoesNotExist:
            logger.error(
                "[OrchestratorCallback] ExecutionRound not found: %s",
                execution_round_id,
            )
            return Response(
                {"error": "ExecutionRound not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Idempotency: terminal callbacks must not replay result processing,
        # billing settlement, or artifact creation.  A failed round can become
        # terminal before its container callback arrives (for example, when a
        # round-preflight gate is rejected), so cleanup still has to be retried
        # before returning.
        if execution_round.status in ("completed", "failed", "cancelled"):
            if execution_round.status == "failed" and not preview_ready:
                self._cleanup_failed_container(
                    execution_round.ecs_context or {},
                    force=self._is_round_preflight_rejected(execution_round),
                )
            logger.info(
                "[OrchestratorCallback] Already %s, ignoring: %s",
                execution_round.status, execution_round_id,
            )
            return Response({"status": "ignored", "reason": execution_round.status})

        # Prevent duplicate callbacks
        ecs_context = execution_round.ecs_context or {}
        if ecs_context.get("callback_received"):
            logger.info(
                "[OrchestratorCallback] Duplicate callback for %s",
                execution_round_id,
            )
            return Response({"status": "ignored", "reason": "duplicate"})

        # Mark callback received
        ecs_context["callback_received"] = True
        execution_round.ecs_context = ecs_context
        execution_round.save(update_fields=["ecs_context", "updated_at"])

        # Read result from cloud storage (final_result.json)
        result = _read_container_result_cloud(
            tenant_id, project_id, execution_round_id,
        )

        # Override with exit_code info if needed
        if exit_code is not None and exit_code != 0:
            result.setdefault("success", False)
            if not result.get("summary"):
                result["summary"] = (
                    f"Container exited with code {exit_code}"
                )

        # Post-processing: update DB, create artifacts, etc.
        try:
            update_applied = _update_execution_round(execution_round, result)
            if not update_applied:
                logger.info(
                    "[OrchestratorCallback] Terminal transition lost to %s: %s",
                    execution_round.status,
                    execution_round_id,
                )
                return Response({
                    "status": "ignored",
                    "reason": execution_round.status,
                })
        except Exception as exc:
            logger.exception(
                "[OrchestratorCallback] _update_execution_round failed: %s",
                exc,
            )
            if not execution_round.fail(str(exc)[:500]):
                return Response({
                    "status": "ignored",
                    "reason": execution_round.status,
                })

        # Ingest observability data from container JSONL (best-effort)
        try:
            count = _ingest_observability_jsonl(
                execution_round, tenant_id, project_id, execution_round_id,
            )
            if count:
                logger.info(
                    "[OrchestratorCallback] Ingested %d observability events",
                    count,
                )
        except Exception as exc:
            logger.warning(
                "[OrchestratorCallback] Observability ingestion failed: %s",
                exc,
            )

        # Send SSE events
        sse = SSEBridge(
            execution_round_id=execution_round_id,
            tenant_id=tenant_id,
            project_id=project_id,
        )
        sse.on_progress(
            phase="completed",
            progress_percent=100,
            message=execution_round.summary or "Execution completed",
        )
        if result.get("success"):
            sse.on_delivery_ready(
                execution_round_id=execution_round_id,
                project_id=project_id,
            )

        # Signal relay task to stop via Redis
        try:
            import redis as redis_lib

            import os
            redis_url = os.environ.get("REDIS_URL", "")
            if redis_url:
                r = redis_lib.from_url(redis_url)
                import json as _json

                from observability.centrifugo import make_channel
                r.publish(
                    make_channel("execution", execution_round_id),
                    _json.dumps({"type": "__relay_stop__"}),
                )
                r.close()
        except Exception:
            pass

        # Delete container (unless preview keepalive or preview decision pending)
        # When success=True and preview_ready=False, the async
        # preview_decision_task will decide whether to keep the container
        # for a live preview or stop it.  Deleting here races with that
        # task and destroys the container before preview can start.
        container_group_id = ecs_context.get(
            "container_group_id",
            ecs_context.get("task_arn", ""),
        )
        if container_group_id and not preview_ready and not result.get("success"):
            # Only delete on failure; on success, preview_decision_task
            # handles container lifecycle (keep for preview or stop).
            self._cleanup_failed_container(ecs_context)

        logger.info(
            "[OrchestratorCallback] Completed: %s success=%s",
            execution_round_id, result.get("success"),
        )
        return Response({"status": "ok"})

    @staticmethod
    def _is_round_preflight_rejected(execution_round) -> bool:
        """Return whether the round ended before any executable work began."""
        if execution_round.error_message == "用户拒绝了执行前确认":
            return True

        history = (execution_round.ecs_context or {}).get(
            "user_gate_history",
            [],
        )
        if not isinstance(history, list):
            return False
        for entry in reversed(history):
            if not isinstance(entry, dict):
                continue
            if entry.get("scope") != "round_preflight":
                continue
            return (
                entry.get("state") == "rejected"
                or str(entry.get("answer", "")).strip().lower()
                not in ("", "yes")
            )
        return False

    def _cleanup_failed_container(
        self,
        ecs_context: dict,
        *,
        force: bool = False,
    ) -> None:
        """Best-effort cleanup for a failed round's container.

        This operation is intentionally retryable: duplicate terminal
        callbacks may call it again so a transient cloud deletion failure
        does not permanently leak the container.
        """
        container_group_id = ecs_context.get(
            "container_group_id",
            ecs_context.get("task_arn", ""),
        )
        if not container_group_id:
            return

        # Skip delete if container is in standby (KEEP_ALIVE=1) — lets
        # POST /re-accept work on failed deliveries.  A rejected round-entry
        # preflight never produced a delivery, so its standby has nothing to
        # re-accept and must be removed.
        if not force and self._container_in_standby(ecs_context):
            logger.info(
                "[OrchestratorCallback] Container %s in standby, "
                "skipping delete (POST /shutdown to exit)",
                container_group_id,
            )
            return

        import os as _os
        try:
            keep_minutes = int(
                _os.environ.get("KEEP_FAILED_CONTAINER_MINUTES", "0")
            )
        except ValueError:
            keep_minutes = 0
        if keep_minutes > 0:
            from execution.tasks import delete_eci_container_delayed
            delete_eci_container_delayed.apply_async(
                args=[container_group_id],
                countdown=keep_minutes * 60,
            )
            logger.info(
                "[OrchestratorCallback] Scheduled delete of %s in %dm "
                "(KEEP_FAILED_CONTAINER_MINUTES)",
                container_group_id, keep_minutes,
            )
        else:
            self._delete_eci_container(container_group_id)

    @staticmethod
    def _container_in_standby(ecs_context: dict) -> bool:
        """Probe container's standby /status endpoint on port 9999.

        Returns True if the container responds with ``status=standby``,
        meaning KEEP_ALIVE=1 kept the orchestrator process alive and it
        is ready to accept POST /re-accept requests.
        """
        ip = (
            ecs_context.get("container_ip")
            or ecs_context.get("ip")
            or ecs_context.get("intranet_ip")
            or ""
        )
        if not ip:
            cg_id = ecs_context.get("container_group_id", "")
            if cg_id:
                try:
                    from orchestration.eci_launcher import ECIAgentLauncher
                    from alibabacloud_eci20180808.models import (
                        DescribeContainerGroupsRequest,
                    )
                    launcher = ECIAgentLauncher()
                    req = DescribeContainerGroupsRequest(
                        region_id=launcher.region,
                        container_group_ids=f'["{cg_id}"]',
                    )
                    resp = launcher.eci.describe_container_groups(req)
                    body = resp.body
                    if body and body.container_groups:
                        grp = body.container_groups[0]
                        ip = (
                            getattr(grp, "intranet_ip", "")
                            or getattr(grp, "internet_ip", "")
                        )
                except Exception:
                    return False
        if not ip:
            return False
        import requests
        try:
            resp = requests.get(f"http://{ip}:9999/status", timeout=3)
            if resp.ok and resp.json().get("status") == "standby":
                return True
        except Exception:
            pass
        return False

    @staticmethod
    def _delete_eci_container(container_group_id: str) -> None:
        """Best-effort delete an ECI container group."""
        import os
        cloud_provider = os.environ.get("CLOUD_PROVIDER", "aws")
        try:
            if cloud_provider == "aliyun":
                from orchestration.eci_launcher import ECIAgentLauncher
                from alibabacloud_eci20180808.models import (
                    DeleteContainerGroupRequest,
                )

                launcher = ECIAgentLauncher()
                del_req = DeleteContainerGroupRequest(
                    region_id=launcher.region,
                    container_group_id=container_group_id,
                )
                launcher.eci.delete_container_group(del_req)
                logger.info(
                    "[OrchestratorCallback] Deleted ECI container: %s",
                    container_group_id,
                )
            else:
                from orchestration.ecs_launcher import ECSAgentLauncher

                launcher = ECSAgentLauncher()
                launcher.stop_task(container_group_id)
                logger.info(
                    "[OrchestratorCallback] Stopped ECS task: %s",
                    container_group_id,
                )
        except Exception as exc:
            logger.warning(
                "[OrchestratorCallback] Failed to delete container %s: %s",
                container_group_id, exc,
            )


@extend_schema(tags=["执行回调"], summary="信息收集回调", methods=["POST"])
class InfoGatherCallbackView(APIView):
    """Receive info-gather completion callback from ECS Claude Code.

    POST /api/v1/execution/info-gather-callback/

    Internal VPC API called by the ECS container Task Agent after
    Claude Code finishes information gathering (WebSearch + WebFetch +
    Write to /workspace/assets/research_data.md).  Saves status and
    triggers ``round_orchestrator_task``.
    """

    authentication_classes = []
    permission_classes = []

    def post(self, request):
        """Handle info-gather completion callback."""
        from .models import ExecutionRound, ExecutionProgress
        from .tasks import round_orchestrator_task, _publish_progress

        data = request.data
        task_id = data.get('task_id')
        execution_round_id = data.get('execution_round_id')
        success = data.get('success', False)
        error = data.get('error')
        duration_ms = data.get('duration_ms', 0)
        usage = data.get('usage') or {}

        logger.info(
            f"[InfoGatherCallback] Received: task_id={task_id}, "
            f"execution_round_id={execution_round_id}, "
            f"success={success}, duration={duration_ms:.0f}ms"
        )

        if not execution_round_id:
            return Response(
                {'error': 'Missing execution_round_id'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            execution_round = ExecutionRound.objects.select_related(
                'project', 'tenant',
            ).get(id=execution_round_id)
        except ExecutionRound.DoesNotExist:
            logger.error(
                f"[InfoGatherCallback] ExecutionRound not found: "
                f"{execution_round_id}"
            )
            return Response(
                {'error': 'ExecutionRound not found'},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Prevent duplicate callbacks
        ecs_context = execution_round.ecs_context or {}
        expected_task_id = ecs_context.get('info_gather_task_id')
        if expected_task_id and task_id != expected_task_id:
            logger.warning(
                f"[InfoGatherCallback] Task ID mismatch: "
                f"expected={expected_task_id}, got={task_id}. Ignoring."
            )
            return Response({'status': 'ignored', 'reason': 'task_id_mismatch'})

        if execution_round.status == 'cancelled':
            logger.info(
                f"[InfoGatherCallback] Execution {execution_round_id} "
                f"is cancelled, ignoring"
            )
            return Response({'status': 'ignored', 'reason': 'cancelled'})

        # Save gathered_information status to DB
        if success:
            gathered_information = {
                'status': 'completed',
                'provider': 'claude_code',
                'summary': (
                    'Information gathered and written to '
                    '/workspace/assets/research_data.md'
                ),
                'file_path': '/workspace/assets/research_data.md',
                'duration_ms': duration_ms,
            }
        else:
            gathered_information = {
                'status': 'error',
                'provider': 'claude_code',
                'error': error or 'Unknown error',
                'duration_ms': duration_ms,
            }
            logger.warning(
                f"[InfoGatherCallback] Info gathering failed: {error}"
            )

        execution_round.gathered_information = gathered_information
        ecs_context['info_gather_completed'] = True
        ecs_context['info_gather_success'] = success
        execution_round.ecs_context = ecs_context
        execution_round.save(
            update_fields=['gathered_information', 'ecs_context', 'updated_at']
        )

        # Record usage
        if usage and (usage.get('input_tokens') or usage.get('output_tokens')):
            self._save_info_gather_usage(
                execution_round, usage, duration_ms,
            )

        # Publish SSE progress
        try:
            _publish_progress(
                execution_round, 'executing',
                'Information gathered, starting execution', 10,
            )
        except Exception as e:
            logger.warning(
                f"[InfoGatherCallback] Failed to publish progress: {e}"
            )

        # Update progress tracker
        try:
            progress = execution_round.progress
            progress.update_phase(
                'executing', '', 'Information gathered, starting execution',
            )
        except ExecutionProgress.DoesNotExist:
            pass

        # Trigger execution regardless of info-gather success/failure
        round_orchestrator_task.delay(
            str(execution_round.id), round_number=1,
        )

        logger.info(
            f"[InfoGatherCallback] round_orchestrator_task triggered "
            f"for {execution_round_id}"
        )
        return Response({'status': 'ok'})

    def _save_info_gather_usage(
        self,
        execution_round,
        usage: dict,
        duration_ms: float,
    ):
        """Save Claude Code info-gather token usage to UsageRecord.

        Args:
            execution_round: ExecutionRound instance.
            usage: Usage dict with input_tokens, output_tokens, etc.
            duration_ms: Execution duration in milliseconds.
        """
        from django.utils import timezone
        from observability.models import UsageRecord

        input_tokens = usage.get('input_tokens', 0)
        output_tokens = usage.get('output_tokens', 0)
        total_tokens = (
            usage.get('total_tokens', 0)
            or (input_tokens + output_tokens)
        )
        model_name = usage.get('model', '') or 'unknown'

        total_cost_usd = usage.get('total_cost_usd')
        if total_cost_usd is None or total_cost_usd == 0:
            from src.agentscope.observability._pricing import calculate_cost
            total_cost_usd = calculate_cost(
                input_tokens, output_tokens, model_name,
            )

        if total_cost_usd == 0 and total_tokens == 0:
            return

        try:
            usage_record = UsageRecord.objects.create(
                tenant=execution_round.tenant,
                project=execution_round.project,
                timestamp=timezone.now(),
                agentscope_project_id=str(execution_round.project_id),
                agentscope_agent_id='claude_code_info_gather',
                agent_name='ClaudeCode (info_gather)',
                model_name=model_name,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=total_tokens,
                cost_usd=total_cost_usd,
                duration_ms=duration_ms or 0,
                span_id=f'info_gather_{execution_round.id}',
            )

            logger.info(
                f"[InfoGatherCallback] Saved UsageRecord: "
                f"model={model_name}, in={input_tokens}, "
                f"out={output_tokens}, cost_usd=${total_cost_usd:.6f}"
            )

            if total_cost_usd > 0 and execution_round.tenant:
                try:
                    from decimal import Decimal
                    from tenants.wallet import deduct_for_usage
                    deduct_for_usage(
                        tenant=execution_round.tenant,
                        amount=Decimal(str(total_cost_usd)),
                        usage_record=usage_record,
                        execution_round=execution_round,
                        description=(
                            f"ClaudeCode (info_gather): "
                            f"{total_tokens} tokens, model={model_name}"
                        ),
                    )
                except Exception as wallet_err:
                    logger.warning(
                        f"[InfoGatherCallback] Wallet deduction failed: "
                        f"{wallet_err}"
                    )

        except Exception as e:
            logger.warning(
                f"[InfoGatherCallback] Failed to save UsageRecord: {e}"
            )


@extend_schema(tags=["执行"], summary="执行拓扑结构", methods=["GET"])
class ExecutionTopologyView(APIView):
    """GET /api/v1/execution/rounds/{id}/topology/

    Returns full topology structure with node states for the monitoring
    flow diagram.
    """

    permission_classes = [IsAuthenticatedOrAPIKey]

    def get(self, request, pk):
        """Return topology pipeline, edges, and progress."""
        try:
            er = ExecutionRound.objects.select_related('project', 'tenant').get(pk=pk)
        except ExecutionRound.DoesNotExist:
            return Response(
                {'error': 'Execution round not found'},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Tenant check
        tenant = getattr(request, 'tenant', None)
        if tenant and er.tenant and er.tenant != tenant:
            return Response(
                {'error': 'Access denied'},
                status=status.HTTP_403_FORBIDDEN,
            )

        from execution.tasks import (
            _build_pipeline, _build_all_edges, _calc_progress,
            _rebuild_topology_from_redis,
        )

        tgs = er.task_graph_state or {}
        try:
            progress_obj = er.progress
            topo_state = (progress_obj.topology_state or {}) if progress_obj else {}
        except ExecutionProgress.DoesNotExist:
            topo_state = {}

        # ContainerOrchestrator rounds write a complete topology snapshot
        # via IngestTimelineView (event_type=topology_init / topology_update).
        # When present, return it as-is — the snapshot is already in the
        # response shape consumers expect, and bypasses the legacy
        # ``task_graph_state`` derivation that ContainerOrchestrator never
        # populates.
        snapshot = topo_state.get('snapshot')
        if isinstance(snapshot, dict) and snapshot.get('pipeline'):
            response = dict(snapshot)
            # Override metadata fields with current DB state so a stale
            # snapshot doesn't misreport round-level status.
            response['execution_round_id'] = str(er.id)
            response['round_number'] = er.round_number
            response['max_rounds'] = (er.options or {}).get('max_rounds', 99)
            response['status'] = er.status
            return Response(response)

        node_states = topo_state.get('nodes', {})

        # If DB has no topology_state, try Redis history (container orchestrator path)
        if not node_states:
            rebuilt = _rebuild_topology_from_redis(str(er.id))
            if rebuilt:
                return Response(rebuilt)

        pipeline = _build_pipeline(tgs, node_states)
        edges = _build_all_edges(tgs)
        progress_info = _calc_progress(node_states)

        return Response({
            'execution_round_id': str(er.id),
            'round_number': er.round_number,
            'max_rounds': (er.options or {}).get('max_rounds', 99),
            'status': er.status,
            'pipeline': pipeline,
            'edges': edges,
            'retry_edge': {
                'from': 'accept.run',
                'to': 'plan.strategy',
                'label': '未通过(最多3轮)',
            },
            'progress': progress_info,
        })
