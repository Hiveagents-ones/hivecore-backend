# -*- coding: utf-8 -*-
"""Views for preview functionality.

Provides REST API endpoints for:
- Getting preview status
- Stopping preview services
- Extending preview expiry
"""
import logging

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.decorators import action

from tenants.mixins import TenantQuerySetMixin
from observability.views import IsAuthenticatedOrAPIKey

from .models import ExecutionRound, PreviewSession
from .preview_tasks import stop_preview_task, extend_preview_task

logger = logging.getLogger(__name__)


@extend_schema(tags=["预览"], summary="预览状态", methods=["GET"])
class PreviewStatusView(TenantQuerySetMixin, APIView):
    """Get preview status for an execution round.

    GET /api/v1/execution/rounds/{pk}/preview/

    Returns preview status including URL, type, expiry, and build logs.
    """

    permission_classes = [IsAuthenticatedOrAPIKey]

    def get(self, request, pk=None):
        """Get preview status for an execution round.

        Args:
            pk: ExecutionRound UUID

        Returns:
            Response with preview status or 'not_available' if no preview
        """
        # Get execution round with tenant filtering
        execution_round = get_object_or_404(
            ExecutionRound.objects.filter(tenant=request.tenant),
            pk=pk,
        )

        try:
            session = execution_round.preview_session
        except PreviewSession.DoesNotExist:
            return Response({
                "status": "not_available",
                "reason": "No preview for this execution",
            })

        # Build response
        response_data = {
            "status": session.status,
            "preview_type": session.preview_type,
            "preview_hash": session.preview_hash,
            "created_at": session.created_at.isoformat(),
            # Stable lifecycle fields: callers must be able to distinguish
            # an expired/stopped preview from one that has not been deployed.
            "preview_url": session.preview_url,
            "expires_at": session.expires_at.isoformat(),
            "is_expired": session.is_expired,
            "entry_files": (session.preview_config or {}).get('entry_files', []),
        }

        if session.status == "running":
            response_data.update({
                "container_ip": session.container_ip,
                "port": session.exposed_port,
                "started_at": session.started_at.isoformat() if session.started_at else None,
                "services": session.service_entries,
            })

        if session.status in ("building", "error"):
            response_data["build_logs"] = session.build_logs[-5000:] if session.build_logs else None

        if session.status == "error":
            response_data["error_message"] = session.status_message

        return Response(response_data)


@extend_schema(tags=["预览"], summary="停止预览", methods=["POST"])
class PreviewStopView(TenantQuerySetMixin, APIView):
    """Stop a preview service.

    POST /api/v1/execution/rounds/{pk}/preview/stop/

    Stops the preview service and cleans up resources.
    """

    permission_classes = [IsAuthenticatedOrAPIKey]

    def post(self, request, pk=None):
        """Stop preview service for an execution round.

        Args:
            pk: ExecutionRound UUID

        Returns:
            Response with stop status
        """
        # Get execution round with tenant filtering
        execution_round = get_object_or_404(
            ExecutionRound.objects.filter(tenant=request.tenant),
            pk=pk,
        )

        # Persist the stop claim before publishing the Celery message. This
        # closes the queue-delay window where an extension could otherwise
        # report success after the stop API had already returned.
        with transaction.atomic():
            try:
                session = PreviewSession.objects.select_for_update().get(
                    execution_round=execution_round,
                )
            except PreviewSession.DoesNotExist:
                return Response(
                    {
                        "status": "not_found",
                        "message": "No preview for this execution",
                    },
                    status=status.HTTP_404_NOT_FOUND,
                )

            if session.status not in ("running", "building", "stopping"):
                return Response({
                    "status": "not_running",
                    "message": (
                        "Preview is not running "
                        f"(status: {session.status})"
                    ),
                })

            if session.status != "stopping":
                session.status = "stopping"
                session.save(update_fields=["status"])

        # Enqueue only after the stopping claim has committed. If the broker
        # is unavailable, the periodic preview cleanup also owns stopping
        # sessions and will complete the operation on its next run.
        try:
            stop_preview_task.delay(str(session.id))
        except Exception as exc:
            logger.error(
                "[StopPreview] Failed to enqueue stop for %s: %s",
                session.id,
                exc,
            )
            return Response(
                {
                    "status": "queue_error",
                    "preview_hash": session.preview_hash,
                    "message": (
                        "Preview stop was recorded and will be retried"
                    ),
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        return Response({
            "status": "stopping",
            "preview_hash": session.preview_hash,
            "message": "Preview stop initiated",
        })


@extend_schema(tags=["预览"], summary="延长预览时间", methods=["POST"])
class PreviewExtendView(TenantQuerySetMixin, APIView):
    """Extend preview expiry time.

    POST /api/v1/execution/rounds/{pk}/preview/extend/

    Extends the preview expiry by 24 hours.
    """

    permission_classes = [IsAuthenticatedOrAPIKey]

    def post(self, request, pk=None):
        """Extend preview expiry for an execution round.

        Args:
            pk: ExecutionRound UUID

        Returns:
            Response with new expiry time
        """
        # Get execution round with tenant filtering
        execution_round = get_object_or_404(
            ExecutionRound.objects.filter(tenant=request.tenant),
            pk=pk,
        )

        # Get hours from request body (default 24)
        hours = request.data.get("hours", 24)
        try:
            hours = int(hours)
            hours = max(1, min(hours, 168))  # Limit to 1-168 hours (1 week)
        except (TypeError, ValueError):
            hours = 24

        # Serialize extension against expiry cleanup. Without the row lock,
        # cleanup can decide the session is expired while this request is
        # concurrently moving its deadline into the future.
        with transaction.atomic():
            try:
                session = PreviewSession.objects.select_for_update().get(
                    execution_round=execution_round,
                )
            except PreviewSession.DoesNotExist:
                return Response(
                    {
                        "status": "not_found",
                        "message": "No preview for this execution",
                    },
                    status=status.HTTP_404_NOT_FOUND,
                )

            if session.status == "stopping":
                return Response(
                    {
                        "status": "stopping",
                        "message": (
                            "Preview is stopping and cannot be extended"
                        ),
                    },
                    status=status.HTTP_409_CONFLICT,
                )

            if session.status != "running":
                return Response({
                    "status": "not_running",
                    "message": (
                        "Preview is not running "
                        f"(status: {session.status})"
                    ),
                })

            session.extend_expiry(hours)

        expires_at = session.expires_at.isoformat()

        return Response({
            "status": "extended",
            "preview_hash": session.preview_hash,
            # ``expires_at`` is the original backend contract;
            # ``new_expires_at`` matches the existing frontend API type.
            "expires_at": expires_at,
            "new_expires_at": expires_at,
            "extended_by_hours": hours,
        })


@extend_schema(tags=["预览"], summary="预览构建日志", methods=["GET"])
class PreviewLogsView(TenantQuerySetMixin, APIView):
    """Get preview build logs.

    GET /api/v1/execution/rounds/{pk}/preview/logs/

    Returns the build/startup logs for the preview service.
    """

    permission_classes = [IsAuthenticatedOrAPIKey]

    def get(self, request, pk=None):
        """Get preview build logs for an execution round.

        Args:
            pk: ExecutionRound UUID

        Returns:
            Response with build logs
        """
        # Get execution round with tenant filtering
        execution_round = get_object_or_404(
            ExecutionRound.objects.filter(tenant=request.tenant),
            pk=pk,
        )

        try:
            session = execution_round.preview_session
        except PreviewSession.DoesNotExist:
            return Response(
                {"status": "not_found", "message": "No preview for this execution"},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Get limit from query params
        limit = request.query_params.get("limit", 10000)
        try:
            limit = int(limit)
            limit = max(100, min(limit, 50000))  # 100 to 50000 chars
        except (TypeError, ValueError):
            limit = 10000

        return Response({
            "status": session.status,
            "preview_hash": session.preview_hash,
            "build_logs": session.build_logs[-limit:] if session.build_logs else "",
            "log_length": len(session.build_logs) if session.build_logs else 0,
        })


@extend_schema(tags=["预览"], summary="预览会话列表", methods=["GET"])
class PreviewListView(TenantQuerySetMixin, APIView):
    """List all preview sessions.

    GET /api/v1/execution/previews/

    Lists all preview sessions for the tenant, optionally filtered by status.
    """

    permission_classes = [IsAuthenticatedOrAPIKey]

    def get(self, request):
        """List preview sessions.

        Query params:
            status: Filter by status (running, stopped, error, etc.)
            project: Filter by project ID
            limit: Max results (default 50)

        Returns:
            Response with list of preview sessions
        """
        queryset = PreviewSession.objects.filter(tenant=request.tenant)

        # Filter by status
        status_filter = request.query_params.get("status")
        if status_filter:
            queryset = queryset.filter(status=status_filter)

        # Filter by project
        project_id = request.query_params.get("project")
        if project_id:
            queryset = queryset.filter(execution_round__project_id=project_id)

        # Limit results
        limit = request.query_params.get("limit", 50)
        try:
            limit = int(limit)
            limit = max(1, min(limit, 200))
        except (TypeError, ValueError):
            limit = 50

        queryset = queryset.select_related("execution_round__project").order_by("-created_at")[:limit]

        # Build response
        results = []
        for session in queryset:
            results.append({
                "id": str(session.id),
                "preview_hash": session.preview_hash,
                "status": session.status,
                "preview_type": session.preview_type,
                "preview_url": session.preview_url if session.status == "running" else None,
                "execution_round_id": str(session.execution_round_id),
                "project_id": session.execution_round.project_id,
                "project_name": session.execution_round.project.name if session.execution_round.project else None,
                "created_at": session.created_at.isoformat(),
                "expires_at": session.expires_at.isoformat(),
                "is_expired": session.is_expired,
            })

        return Response({
            "count": len(results),
            "results": results,
        })


@extend_schema(tags=["执行回调"], summary="预览启动回调", methods=["POST"])
class PreviewCallbackView(APIView):
    """Handle callback from ClaudeCode preview startup task.

    POST /api/v1/preview/callback/

    This is an internal API called by the Task Agent in ECS container
    after ClaudeCode completes the preview startup task.
    """

    # Internal callback, no user authentication required
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        """Process preview startup completion callback.

        Expected payload:
        {
            "task_id": "uuid",
            "session_id": "uuid",
            "success": true/false,
            "result": {...},  # ClaudeCode output
            "error": "error message if failed",
            "duration_ms": 12345
        }
        """
        import json
        import re

        data = request.data
        task_id = data.get('task_id')
        session_id = data.get('session_id') or data.get('checkpoint_id')
        success = data.get('success', False)
        result = data.get('result')
        error = data.get('error')
        duration_ms = data.get('duration_ms', 0)

        logger.info(
            f"[PreviewCallback] Received: task_id={task_id}, "
            f"session_id={session_id}, success={success}"
        )

        if not session_id:
            return Response(
                {'error': 'Missing session_id'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            session = PreviewSession.objects.get(id=session_id)
        except PreviewSession.DoesNotExist:
            logger.error(f"[PreviewCallback] Session not found: {session_id}")
            return Response(
                {'error': 'Session not found'},
                status=status.HTTP_404_NOT_FOUND
            )

        if success:
            # Parse ClaudeCode output to extract preview info
            preview_result = self._parse_preview_result(result)

            if preview_result.get('success'):
                # Update session with preview URL
                session.status = 'running'
                session.started_at = timezone.now()
                session.exposed_port = preview_result.get('service_port', 8081)

                # Update preview_type from ClaudeCode's analysis
                cc_preview_type = preview_result.get('preview_type')
                if cc_preview_type and cc_preview_type != 'none':
                    session.preview_type = cc_preview_type

                # Store entry_files discovered by ClaudeCode
                config = session.preview_config or {}
                entry_files = preview_result.get('entry_files', [])
                if entry_files:
                    config['entry_files'] = entry_files
                session.preview_config = config

                session.append_log(
                    f"[Preview] Started successfully on port {session.exposed_port}"
                )

                # preview_url is a computed property based on container_ip and exposed_port
                # No need to set it explicitly
                session.save()
                logger.info(
                    f"[PreviewCallback] Preview started: {session.preview_url}"
                )
            elif preview_result.get('preview_type') == 'none':
                # ClaudeCode determined no preview needed (e.g. pure docs)
                session.status = 'stopped'
                session.preview_type = 'none'
                session.status_message = preview_result.get('error', 'No preview needed')
                session.append_log(f"[Preview] Not needed: {session.status_message}")
                session.save()
                logger.info(
                    f"[PreviewCallback] No preview needed: {session.status_message}"
                )
            else:
                # ClaudeCode reported failure
                session.status = 'error'
                session.status_message = preview_result.get('error', 'Unknown error')
                session.append_log(f"[Preview] Failed: {session.status_message}")
                session.save()
                logger.error(
                    f"[PreviewCallback] Preview failed: {session.status_message}"
                )
        else:
            # Task execution failed
            session.status = 'error'
            session.status_message = error or 'Task execution failed'
            session.append_log(f"[Preview] Error: {session.status_message}")
            session.save()
            logger.error(f"[PreviewCallback] Task failed: {error}")

        return Response({'status': 'ok'})

    def _parse_preview_result(self, result) -> dict:
        """Parse ClaudeCode output to extract preview result JSON.

        Args:
            result: ClaudeCode output (could be dict or string)

        Returns:
            dict: Parsed preview result
        """
        import json
        import re

        if not result:
            return {'success': False, 'error': 'No result'}

        # If result is already a dict with 'result' key, extract it
        if isinstance(result, dict):
            inner = result.get('result', result)
            if isinstance(inner, str):
                result_text = inner
            elif isinstance(inner, dict):
                # Check if it already has the expected structure
                if 'success' in inner:
                    return inner
                result_text = str(inner)
            else:
                result_text = str(result)
        else:
            result_text = str(result)

        # Try to find JSON block in the output
        json_match = re.search(r'```json\s*(\{[\s\S]*?\})\s*```', result_text)
        if json_match:
            try:
                return json.loads(json_match.group(1))
            except json.JSONDecodeError:
                pass

        # Try to find raw JSON
        json_match = re.search(r'\{[^{}]*"success"\s*:\s*(true|false)[^{}]*\}', result_text)
        if json_match:
            try:
                return json.loads(json_match.group(0))
            except json.JSONDecodeError:
                pass

        # Fallback: check if output indicates success
        if 'success' in result_text.lower() and 'error' not in result_text.lower():
            return {'success': True, 'caddy_port': 8080}

        return {'success': False, 'error': 'Could not parse result'}


@extend_schema(tags=["执行回调"], summary="容器预览就绪回调", methods=["POST"])
class ContainerPreviewReadyView(APIView):
    """Handle notification from container that preview service is ready.

    POST /api/v1/execution/preview/container-ready/

    Called by container_orchestrator when self-test has started a
    non-static service and the container enters keepalive mode.
    """

    authentication_classes = []
    permission_classes = []

    def post(self, request):
        """Create PreviewSession + PreviewService rows from container.

        Expected payload::

            {
                "execution_round_id": "uuid",
                "service_port": 8081,              # legacy single port
                "services": [                      # new N:1 array
                    {
                        "name": "user-app",
                        "type": "frontend",
                        "slug": "user",
                        "label": "用户端",
                        "port": 3000,
                        "is_primary": true,
                        "metadata": {"credentials": [...], "description": ""}
                    },
                    ...
                ],
                "project_type": "fullstack",
                "service_url": "http://localhost:8081"
            }

        Backward compatible: older bundles may send
        ``frontend_port`` / ``backend_port`` instead of ``services``.
        """
        data = request.data
        execution_round_id = data.get("execution_round_id")
        service_port = data.get("service_port", 8081)
        services_payload = data.get("services") or []
        # Legacy fields (older orchestrator bundles)
        legacy_fp = data.get("frontend_port")
        legacy_bp = data.get("backend_port")
        project_type = data.get("project_type", "frontend")

        # project_type must be one of the values defined on PreviewSession.
        # Earlier orchestrator bundles invented strings like "documentation"
        # which then leaked into the DB and confused the UI.
        _ALLOWED_PROJECT_TYPES = {"static", "frontend", "backend", "fullstack"}
        if project_type not in _ALLOWED_PROJECT_TYPES:
            logger.warning(
                "[ContainerPreviewReady] Rejecting invalid project_type=%r "
                "for round %s (allowed: %s)",
                project_type, execution_round_id, _ALLOWED_PROJECT_TYPES,
            )
            return Response(
                {
                    "error": (
                        f"Invalid project_type={project_type!r}. "
                        f"Must be one of {sorted(_ALLOWED_PROJECT_TYPES)}."
                    ),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not execution_round_id:
            return Response(
                {"error": "Missing execution_round_id"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            execution_round = ExecutionRound.objects.select_related(
                "project",
            ).get(id=execution_round_id)
        except ExecutionRound.DoesNotExist:
            return Response(
                {"error": "ExecutionRound not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Guard: pure-document / static-script projects must not get a
        # web preview route.  We stop the ECI and return 200 OK without
        # creating a session — the orchestrator only checks status<400.
        from execution._preview_guard import project_needs_web_preview
        project = getattr(execution_round, "project", None)
        if not project_needs_web_preview(project):
            logger.info(
                "[ContainerPreviewReady] Skipping preview for round %s "
                "(project=%s artifact_type=%r topology=%r)",
                execution_round_id,
                getattr(project, "id", None),
                getattr(project, "artifact_type", ""),
                getattr(project, "deployment_topology", ""),
            )
            task_arn = (execution_round.ecs_context or {}).get("task_arn")
            if task_arn:
                from execution.preview_tasks import stop_ecs_container_task
                stop_ecs_container_task.delay(
                    task_arn, "Project does not need web preview",
                )
                execution_round.ecs_context = None
                execution_round.save(update_fields=["ecs_context", "updated_at"])
            return Response({
                "status": "skipped",
                "reason": "project does not need web preview",
            })

        container_ip = self._get_eci_public_ip(execution_round)
        if not container_ip:
            logger.warning(
                "[ContainerPreviewReady] No public IP for round %s",
                execution_round_id,
            )
            return Response(
                {"error": "Could not determine container IP"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        # Legacy fallback: synthesize a services list
        if not services_payload:
            services_payload = []
            if legacy_fp:
                services_payload.append({
                    "name": "frontend",
                    "type": "frontend",
                    "slug": "user",
                    "label": "前端",
                    "port": int(legacy_fp),
                    "is_primary": True,
                    "metadata": {},
                })
            if legacy_bp:
                services_payload.append({
                    "name": "backend",
                    "type": "backend",
                    "slug": "api",
                    "label": "后端 API",
                    "port": int(legacy_bp),
                    "is_primary": False,
                    "metadata": {},
                })

        # exposed_port is the aggregate preview-proxy port reported by
        # the container — all frontend + /api/* routing is already
        # handled there, so the host-level Caddy should proxy to this
        # one port rather than the agent's dev port (which can race
        # with orphan dev processes on the same number).
        session, _ = PreviewSession.objects.update_or_create(
            execution_round=execution_round,
            defaults={
                "status": "running",
                "preview_type": project_type,
                "container_ip": container_ip,
                "exposed_port": service_port,
                "started_at": timezone.now(),
                "tenant": execution_round.tenant,
            },
        )

        # Replace existing services atomically
        from .models import PreviewService

        session.services.all().delete()
        for s in services_payload:
            slug = (s.get("slug") or "").strip().lower()
            svc_type = (s.get("type") or "").strip().lower()
            port = s.get("port")
            if not (slug and svc_type and port):
                logger.warning(
                    "[ContainerPreviewReady] skipping invalid service %r",
                    s,
                )
                continue
            PreviewService.objects.create(
                session=session,
                name=s.get("name") or slug,
                service_type=svc_type,
                slug=slug,
                label=s.get("label") or slug,
                port=int(port),
                is_primary=bool(s.get("is_primary", False)),
                metadata=s.get("metadata") or {},
            )
        created = False  # update_or_create variant

        session.append_log(
            f"[Preview] Container-side preview ready at "
            f"http://{container_ip}:{service_port}/"
        )
        session.save()

        logger.info(
            "[ContainerPreviewReady] PreviewSession %s: "
            "ip=%s, port=%s, type=%s, url=%s",
            "created" if created else "updated",
            container_ip,
            service_port,
            project_type,
            session.preview_url,
        )

        return Response({
            "status": "ok",
            "preview_url": session.preview_url,
            "session_id": str(session.id),
        })

    @staticmethod
    def _get_eci_public_ip(execution_round) -> str | None:
        """Get the ECI container's public IP via Aliyun API.

        Args:
            execution_round: ExecutionRound with ecs_context.

        Returns:
            `str | None`: Public IP address, or None.
        """
        ecs_context = execution_round.ecs_context or {}
        container_group_id = ecs_context.get("task_arn") or ecs_context.get(
            "container_group_id", ""
        )
        if not container_group_id:
            logger.warning("[ContainerPreviewReady] No container_group_id")
            return None

        try:
            from orchestration.eci_launcher import ECIAgentLauncher
            from alibabacloud_eci20180808.models import (
                DescribeContainerGroupsRequest,
            )

            launcher = ECIAgentLauncher()
            request = DescribeContainerGroupsRequest(
                region_id=launcher.region,
                container_group_ids=__import__("json").dumps(
                    [container_group_id]
                ),
            )
            desc = launcher.eci.describe_container_groups(request)
            groups = desc.body.container_groups or []
            if not groups:
                return None

            group = groups[0]
            ip = getattr(group, "internet_ip", "") or ""
            if not ip:
                ip = getattr(group, "intranet_ip", "") or ""
            return ip or None

        except Exception as exc:
            logger.error(
                "[ContainerPreviewReady] Failed to get ECI IP: %s", exc
            )
            return None


@extend_schema(
    tags=["预览"], summary="Caddy 反代配置（内部）", methods=["GET"],
)
class PreviewCaddyConfigView(APIView):
    """Return a Caddyfile fragment listing all active preview sessions.

    This endpoint is consumed by the ECS-side ``reload_caddy_task``
    celery worker on the backend server.  It emits one handle block
    per running preview, keyed by its ``round_prefix`` subdomain.

    Authentication: internal API key only (no user auth).
    URL: ``GET /api/v1/execution/preview/caddy-config/``
    """

    authentication_classes = []
    permission_classes = [IsAuthenticatedOrAPIKey]

    def get(self, request):
        """Generate Caddyfile fragment from active PreviewSessions.

        Output format (one ``handle`` block per session inside a single
        site block)::

            *.ones.yisuitec.com {
                @p338d4216 host p338d4216.ones.yisuitec.com
                handle @p338d4216 {
                    handle /api/* {
                        reverse_proxy 172.16.106.199:8080
                    }
                    handle {
                        reverse_proxy 172.16.106.199:3000
                    }
                }
                # ... more sessions ...
                handle {
                    respond "Preview not found or expired" 404
                }
            }
        """
        from django.http import HttpResponse

        # Delegate generation to the celery task's helper so the
        # two code paths never drift.  The task writes to disk and
        # reloads; here we just return the generated body.
        from .preview_tasks import _build_caddyfile_body

        body = _build_caddyfile_body()
        return HttpResponse(body, content_type="text/plain; charset=utf-8")
