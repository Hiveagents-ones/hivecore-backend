# -*- coding: utf-8 -*-
"""SSE (Server-Sent Events) views for execution progress streaming.

Provides real-time execution progress updates to the frontend via SSE.
"""
import json
import time
from django.http import StreamingHttpResponse
from django.utils import timezone
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status

from django.db.models import Sum, Count

from observability.views import IsAuthenticatedOrAPIKey
from observability.pubsub import subscribe_execution, _get_redis_client
from observability.models import UsageRecord
from authentication.backends import QueryParamJWTAuthentication, JWTAuthenticationWithTenant
from .models import ExecutionRound, ExecutionProgress


class EventStreamRenderer:
    """Renderer for text/event-stream content type."""
    media_type = 'text/event-stream'
    format = 'txt'
    charset = 'utf-8'

    def render(self, data, media_type=None, renderer_context=None):
        return data


class ExecutionSSEView(APIView):
    """SSE stream for execution progress.

    GET /api/v1/execution/rounds/{id}/stream/

    Streams real-time updates for a specific execution round including:
    - Progress updates (phase, percentage, current agent)
    - Agent lifecycle events (started, completed, error)
    - Artifact creation events
    - Status changes

    Falls back to polling if Redis is unavailable.

    Supports authentication via:
    - Authorization header (Bearer token)
    - Query parameter (?token=xxx) for EventSource compatibility
    """

    # Add QueryParamJWTAuthentication for SSE/EventSource support
    authentication_classes = [QueryParamJWTAuthentication, JWTAuthenticationWithTenant]
    permission_classes = [IsAuthenticatedOrAPIKey]
    renderer_classes = [EventStreamRenderer]

    def get(self, request, pk):
        """Start SSE stream for execution round."""
        tenant = getattr(request, 'tenant', None)

        # Verify execution round exists and belongs to tenant
        try:
            execution_round = ExecutionRound.objects.get(pk=pk)
            if tenant and execution_round.tenant and execution_round.tenant != tenant:
                return Response(
                    {'error': 'Access denied'},
                    status=status.HTTP_403_FORBIDDEN
                )
        except ExecutionRound.DoesNotExist:
            return Response(
                {'error': 'Execution round not found'},
                status=status.HTTP_404_NOT_FOUND
            )

        response = StreamingHttpResponse(
            self._event_stream(str(pk), execution_round),
            content_type='text/event-stream'
        )
        response['Cache-Control'] = 'no-cache'
        response['X-Accel-Buffering'] = 'no'
        response['Connection'] = 'keep-alive'
        return response

    def _event_stream(self, execution_round_id: str, execution_round: ExecutionRound):
        """Generate SSE event stream for execution round.

        Args:
            execution_round_id: The execution round UUID.
            execution_round: The ExecutionRound model instance.

        Yields:
            SSE formatted strings.
        """
        # Send initial state
        initial_data = self._get_current_state(execution_round)
        yield f"event: connected\ndata: {json.dumps(initial_data)}\n\n"

        # Send full topology snapshot (if available)
        try:
            from execution.tasks import _build_full_topology
            topology = _build_full_topology(execution_round)
            if topology:
                yield f"event: topology_init\ndata: {json.dumps(topology)}\n\n"
        except Exception:
            pass  # Non-critical

        # Replay streamed events from ECS containers (Redis LIST)
        # This allows frontends that reconnect mid-execution to catch up
        try:
            history_client = _get_redis_client()
            if history_client:
                history_key = f"stream_events:{execution_round_id}"
                history_events = history_client.lrange(history_key, 0, -1)
                if history_events:
                    for raw in history_events:
                        try:
                            event = json.loads(raw)
                            event_type = event.get('type', 'message')
                            event_data = event.get('data', {})
                            yield f"event: {event_type}\ndata: {json.dumps(event_data)}\n\n"
                        except (json.JSONDecodeError, TypeError):
                            continue
        except Exception:
            pass  # Non-critical

        # Check if execution is already completed
        if execution_round.status in ['completed', 'failed', 'cancelled']:
            yield f"event: {execution_round.status}\ndata: {json.dumps(initial_data)}\n\n"
            return

        # Try Redis pub/sub for real-time updates
        redis_client = _get_redis_client()
        if redis_client:
            yield from self._redis_stream(execution_round_id, execution_round)
        else:
            yield from self._polling_stream(execution_round_id, execution_round)

    def _redis_stream(self, execution_round_id: str, execution_round: ExecutionRound):
        """Stream events via Redis pub/sub with heartbeat.

        Args:
            execution_round_id: The execution round UUID.
            execution_round: The ExecutionRound model instance.

        Yields:
            SSE formatted strings.
        """
        try:
            # subscribe_execution now yields None on timeout (every 15s)
            for event in subscribe_execution(execution_round_id, timeout=15.0):
                if event is None:
                    # Timeout - send heartbeat to keep connection alive
                    yield f"event: heartbeat\ndata: {json.dumps({'time': timezone.now().isoformat()})}\n\n"

                    # Also check if execution has completed (in case we missed the event)
                    execution_round.refresh_from_db()
                    if execution_round.status in ['completed', 'failed', 'cancelled']:
                        state = self._get_current_state(execution_round)
                        yield f"event: execution_{execution_round.status}\ndata: {json.dumps(state)}\n\n"
                        break
                    continue

                event_type = event.get('type', 'message')
                event_data = event.get('data', {})

                if event_type == 'execution_progress':
                    total_tasks = event_data.get('total_tasks') or 0
                    if total_tasks == 0:
                        try:
                            progress = execution_round.progress
                        except ExecutionProgress.DoesNotExist:
                            progress = None
                        if progress and progress.total_requirements:
                            completed_tasks = progress.completed_requirements
                            total_tasks = progress.total_requirements
                            if completed_tasks == 0 and progress.progress_percent >= 100:
                                completed_tasks = total_tasks

                            event_data = {
                                **event_data,
                                'completed_tasks': completed_tasks,
                                'total_tasks': total_tasks,
                            }

                yield f"event: {event_type}\ndata: {json.dumps(event_data)}\n\n"

                # Stop streaming if execution completed.
                # For successful completions, keep the stream open
                # until delivery_ready is sent (artifacts persisted
                # in DB), so the frontend can navigate safely.
                if event_type in ['execution_failed', 'execution_cancelled']:
                    break
                if event_type == 'delivery_ready':
                    break

        except GeneratorExit:
            # Client disconnected
            pass
        except Exception as e:
            yield f"event: error\ndata: {json.dumps({'error': str(e)})}\n\n"

    def _polling_stream(self, execution_round_id: str, execution_round: ExecutionRound):
        """Fallback polling stream when Redis is unavailable.

        Polls the database every 2 seconds for updates.

        Args:
            execution_round_id: The execution round UUID.
            execution_round: The ExecutionRound model instance.

        Yields:
            SSE formatted strings.
        """
        last_status = execution_round.status
        last_progress = None
        poll_interval = 2  # seconds
        max_polls = 1800  # 1 hour max

        for _ in range(max_polls):
            try:
                # Refresh from database
                execution_round.refresh_from_db()

                # Check for status change
                if execution_round.status != last_status:
                    last_status = execution_round.status
                    state = self._get_current_state(execution_round)

                    if execution_round.status == 'completed':
                        yield f"event: execution_completed\ndata: {json.dumps(state)}\n\n"
                        break
                    elif execution_round.status == 'failed':
                        yield f"event: execution_failed\ndata: {json.dumps(state)}\n\n"
                        break
                    elif execution_round.status == 'cancelled':
                        yield f"event: execution_cancelled\ndata: {json.dumps(state)}\n\n"
                        break
                    else:
                        yield f"event: status_change\ndata: {json.dumps(state)}\n\n"

                # Check for progress change
                try:
                    progress = execution_round.progress
                    completed_tasks = progress.completed_tasks
                    total_tasks = progress.total_tasks
                    if total_tasks == 0 and progress.total_requirements:
                        total_tasks = progress.total_requirements
                        completed_tasks = progress.completed_requirements

                    if completed_tasks == 0 and total_tasks and progress.progress_percent >= 100:
                        completed_tasks = total_tasks

                    progress_data = {
                        'phase': progress.current_phase,
                        'agent': progress.current_agent,
                        'task': progress.current_task,
                        'progress_percent': progress.progress_percent,
                        'completed_tasks': completed_tasks,
                        'total_tasks': total_tasks,
                    }

                    if progress_data != last_progress:
                        last_progress = progress_data
                        yield f"event: execution_progress\ndata: {json.dumps(progress_data)}\n\n"

                except ExecutionProgress.DoesNotExist:
                    pass

                # Send heartbeat
                yield f"event: heartbeat\ndata: {json.dumps({'time': timezone.now().isoformat()})}\n\n"

                time.sleep(poll_interval)

            except GeneratorExit:
                break
            except Exception as e:
                yield f"event: error\ndata: {json.dumps({'error': str(e)})}\n\n"
                break

    def _get_current_state(self, execution_round: ExecutionRound) -> dict:
        """Get current execution state.

        Args:
            execution_round: The ExecutionRound model instance.

        Returns:
            dict: Current state including status, progress, and summary.
        """
        # Get usage stats from UsageRecord as fallback (similar to status endpoint)
        # 来源: execution/views.py:71-78
        usage_stats = {}
        if execution_round.project_id:
            try:
                usage_stats = UsageRecord.objects.filter(
                    project_id=str(execution_round.project_id),
                ).aggregate(
                    total_tokens=Sum('total_tokens'),
                    total_cost=Sum('cost_usd'),
                    total_calls=Count('id'),
                )
            except Exception:
                pass  # Fallback to model fields if query fails

        # Get total rounds for this project
        total_rounds = 1
        if execution_round.project_id:
            total_rounds = ExecutionRound.objects.filter(
                project_id=execution_round.project_id
            ).count()

        state = {
            'execution_round_id': str(execution_round.id),
            'status': execution_round.status,
            'round_number': execution_round.round_number,
            'total_rounds': total_rounds,
            'started_at': execution_round.started_at.isoformat() if execution_round.started_at else None,
            'completed_at': execution_round.completed_at.isoformat() if execution_round.completed_at else None,
            # Use UsageRecord stats as fallback when model fields are 0
            'total_tokens': execution_round.total_tokens or usage_stats.get('total_tokens') or 0,
            'total_cost_usd': float(execution_round.total_cost_usd or usage_stats.get('total_cost') or 0),
            'total_llm_calls': execution_round.total_llm_calls or usage_stats.get('total_calls') or 0,
        }

        # Add progress if available
        try:
            progress = execution_round.progress
            completed_tasks = progress.completed_tasks
            total_tasks = progress.total_tasks
            if total_tasks == 0 and progress.total_requirements:
                total_tasks = progress.total_requirements
                completed_tasks = progress.completed_requirements

            if completed_tasks == 0 and total_tasks and progress.progress_percent >= 100:
                completed_tasks = total_tasks

            state['progress'] = {
                'phase': progress.current_phase,
                'current_phase': progress.current_phase,
                'agent': progress.current_agent,
                'current_agent': progress.current_agent,
                'task': progress.current_task,
                'current_task': progress.current_task,
                'progress_percent': progress.progress_percent,
                'completed_tasks': completed_tasks,
                'total_tasks': total_tasks,
                'completed_requirements': progress.completed_requirements,
                'total_requirements': progress.total_requirements,
            }
        except ExecutionProgress.DoesNotExist:
            state['progress'] = None

        # Add node statuses (for fine-grained requirement status display)
        tgs = execution_round.task_graph_state
        if tgs:
            from execution.tasks import _build_node_statuses
            state['node_statuses'] = _build_node_statuses(tgs)

        # Add acceptance results (for monitoring panel)
        # Note: acceptance_map is not included here to reduce SSE payload size.
        # Frontend should fetch it via GET /execution/rounds/{id}/ when needed.
        state['total_requirements'] = execution_round.total_requirements
        state['passed_requirements'] = execution_round.passed_requirements
        state['failed_requirements'] = execution_round.failed_requirements

        # Add summary/error for completed executions
        if execution_round.status in ['completed', 'failed']:
            state['summary'] = execution_round.summary
            state['error_message'] = execution_round.error_message

        return state


class ActiveExecutionsSSEView(APIView):
    """SSE stream for all active executions of a tenant.

    GET /api/v1/execution/stream/

    Streams updates for all currently running executions.
    Useful for monitoring dashboards.

    Supports authentication via:
    - Authorization header (Bearer token)
    - Query parameter (?token=xxx) for EventSource compatibility
    """

    # Add QueryParamJWTAuthentication for SSE/EventSource support
    authentication_classes = [QueryParamJWTAuthentication, JWTAuthenticationWithTenant]
    permission_classes = [IsAuthenticatedOrAPIKey]
    renderer_classes = [EventStreamRenderer]

    def get(self, request):
        """Start SSE stream for all active executions."""
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            return Response(
                {'error': 'Authentication required'},
                status=status.HTTP_401_UNAUTHORIZED
            )

        # Optional project filter
        project_id = request.query_params.get('project')

        response = StreamingHttpResponse(
            self._event_stream(tenant, project_id),
            content_type='text/event-stream'
        )
        response['Cache-Control'] = 'no-cache'
        response['X-Accel-Buffering'] = 'no'
        response['Connection'] = 'keep-alive'
        return response

    def _event_stream(self, tenant, project_id=None):
        """Generate SSE stream for tenant's active executions.

        Args:
            tenant: The tenant instance.
            project_id: Optional project ID filter.

        Yields:
            SSE formatted strings.
        """
        from observability.pubsub import subscribe_events

        # Send initial list of active executions
        qs = ExecutionRound.objects.filter(
            tenant=tenant,
            status__in=['pending', 'running']
        ).select_related('project')

        if project_id:
            qs = qs.filter(project_id=project_id)

        active_list = []
        for execution in qs:
            active_list.append({
                'execution_round_id': str(execution.id),
                'project_id': execution.project_id,
                'project_name': execution.project.name if execution.project else None,
                'status': execution.status,
                'round_number': execution.round_number,
                'started_at': execution.started_at.isoformat() if execution.started_at else None,
            })

        yield f"event: connected\ndata: {json.dumps({'active_executions': active_list})}\n\n"

        # Stream updates via Redis or fallback to polling
        redis_client = _get_redis_client()
        if redis_client:
            try:
                for event in subscribe_events(str(tenant.id)):
                    # Filter by project if specified
                    if project_id:
                        event_project = event.get('project_id')
                        if event_project and str(event_project) != str(project_id):
                            continue

                    event_type = event.get('type', 'message')
                    event_data = event.get('data', {})

                    yield f"event: {event_type}\ndata: {json.dumps(event_data)}\n\n"

            except GeneratorExit:
                pass
        else:
            # Polling fallback
            while True:
                yield f"event: heartbeat\ndata: {json.dumps({'time': timezone.now().isoformat()})}\n\n"
                time.sleep(5)
