# -*- coding: utf-8 -*-
"""Views for preview functionality.

Provides REST API endpoints for:
- Getting preview status
- Stopping preview services
- Extending preview expiry
"""
import logging

from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.decorators import action

from tenants.mixins import TenantQuerySetMixin
from observability.views import IsAuthenticatedOrAPIKey

from .models import ExecutionRound, PreviewSession
from .preview_tasks import stop_preview_task, extend_preview_task

logger = logging.getLogger(__name__)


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
        }

        if session.status == "running":
            response_data.update({
                "preview_url": session.preview_url,
                "container_ip": session.container_ip,
                "port": session.exposed_port,
                "started_at": session.started_at.isoformat() if session.started_at else None,
                "expires_at": session.expires_at.isoformat(),
                "is_expired": session.is_expired,
            })

        if session.status in ("building", "error"):
            response_data["build_logs"] = session.build_logs[-5000:] if session.build_logs else None

        if session.status == "error":
            response_data["error_message"] = session.status_message

        return Response(response_data)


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

        try:
            session = execution_round.preview_session
        except PreviewSession.DoesNotExist:
            return Response(
                {"status": "not_found", "message": "No preview for this execution"},
                status=status.HTTP_404_NOT_FOUND,
            )

        if session.status not in ("running", "building"):
            return Response({
                "status": "not_running",
                "message": f"Preview is not running (status: {session.status})",
            })

        # Trigger async stop task
        stop_preview_task.delay(str(session.id))

        return Response({
            "status": "stopping",
            "preview_hash": session.preview_hash,
            "message": "Preview stop initiated",
        })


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

        try:
            session = execution_round.preview_session
        except PreviewSession.DoesNotExist:
            return Response(
                {"status": "not_found", "message": "No preview for this execution"},
                status=status.HTTP_404_NOT_FOUND,
            )

        if session.status != "running":
            return Response({
                "status": "not_running",
                "message": f"Preview is not running (status: {session.status})",
            })

        # Get hours from request body (default 24)
        hours = request.data.get("hours", 24)
        try:
            hours = int(hours)
            hours = max(1, min(hours, 168))  # Limit to 1-168 hours (1 week)
        except (TypeError, ValueError):
            hours = 24

        # Extend expiry
        session.extend_expiry(hours)

        return Response({
            "status": "extended",
            "preview_hash": session.preview_hash,
            "expires_at": session.expires_at.isoformat(),
            "extended_by_hours": hours,
        })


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
