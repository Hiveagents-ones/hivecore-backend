# -*- coding: utf-8 -*-
"""SSE (Server-Sent Events) views for design session streaming.

Provides real-time design updates to the frontend via SSE.
Reference implementation: execution/sse.py
"""

import json
import time

from django.http import StreamingHttpResponse
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from api.models import DesignSession
from authentication.backends import (
    JWTAuthenticationWithTenant,
    QueryParamJWTAuthentication,
)
from observability.pubsub import _get_redis_client, subscribe_design_session
from observability.views import IsAuthenticatedOrAPIKey


class EventStreamRenderer:
    """Renderer for text/event-stream content type."""

    media_type = "text/event-stream"
    format = "txt"
    charset = "utf-8"

    def render(self, data, media_type=None, renderer_context=None):
        """Render data as-is for SSE.

        Args:
            data: Data to render.
            media_type: Media type (unused).
            renderer_context: Renderer context (unused).

        Returns:
            The data unchanged.
        """
        return data


class DesignSSEView(APIView):
    """SSE stream for design session updates.

    GET /api/v1/design/sessions/{id}/stream/

    Streams real-time updates for a specific design session including:
    - Design operations (element add/update/delete)
    - Page lifecycle events
    - Completion status
    - Heartbeat for connection keep-alive

    Falls back to polling if Redis is unavailable.

    Supports authentication via:
    - Authorization header (Bearer token)
    - Query parameter (?token=xxx) for EventSource compatibility
    """

    authentication_classes = [QueryParamJWTAuthentication, JWTAuthenticationWithTenant]
    permission_classes = [IsAuthenticatedOrAPIKey]
    renderer_classes = [EventStreamRenderer]

    def get(self, request, pk):
        """Start SSE stream for design session.

        Args:
            request: HTTP request.
            pk: Design session UUID.

        Returns:
            StreamingHttpResponse for SSE or error Response.
        """
        tenant = getattr(request, "tenant", None)

        # Verify design session exists and belongs to tenant
        try:
            design_session = DesignSession.objects.get(pk=pk)
            if tenant and design_session.tenant and design_session.tenant != tenant:
                return Response(
                    {"error": "Access denied"}, status=status.HTTP_403_FORBIDDEN
                )
        except DesignSession.DoesNotExist:
            return Response(
                {"error": "Design session not found"}, status=status.HTTP_404_NOT_FOUND
            )

        response = StreamingHttpResponse(
            self._event_stream(str(pk), design_session),
            content_type="text/event-stream",
        )
        response["Cache-Control"] = "no-cache"
        response["X-Accel-Buffering"] = "no"
        response["Connection"] = "keep-alive"
        return response

    def _event_stream(self, design_session_id: str, design_session: DesignSession):
        """Generate SSE event stream for design session.

        Args:
            design_session_id: The design session UUID.
            design_session: The DesignSession model instance.

        Yields:
            SSE formatted strings.
        """
        # Send initial state
        initial_data = self._get_current_state(design_session)
        yield f"event: design_connected\ndata: {json.dumps(initial_data)}\n\n"

        # Check if design is already completed
        if design_session.status == "completed":
            yield f"event: design_completed\ndata: {json.dumps(initial_data)}\n\n"
            return

        # Try Redis pub/sub for real-time updates
        redis_client = _get_redis_client()
        if redis_client:
            yield from self._redis_stream(design_session_id, design_session)
        else:
            yield from self._polling_stream(design_session_id, design_session)

    def _redis_stream(self, design_session_id: str, design_session: DesignSession):
        """Stream events via Redis pub/sub with heartbeat.

        Args:
            design_session_id: The design session UUID.
            design_session: The DesignSession model instance.

        Yields:
            SSE formatted strings.
        """
        try:
            for event in subscribe_design_session(design_session_id, timeout=15.0):
                if event is None:
                    # Timeout - send heartbeat to keep connection alive
                    yield f"event: heartbeat\ndata: {json.dumps({'time': timezone.now().isoformat()})}\n\n"

                    # Check if session has completed
                    design_session.refresh_from_db()
                    if design_session.status == "completed":
                        state = self._get_current_state(design_session)
                        yield f"event: design_completed\ndata: {json.dumps(state)}\n\n"
                        break
                    continue

                event_type = event.get("type", "design_operation")
                event_data = event.get("data", {})

                yield f"event: {event_type}\ndata: {json.dumps(event_data)}\n\n"

                # Stop streaming if design completed
                if event_type == "design_completed":
                    break

        except GeneratorExit:
            # Client disconnected
            pass
        except Exception as e:
            yield f"event: design_error\ndata: {json.dumps({'error': str(e)})}\n\n"

    def _polling_stream(self, design_session_id: str, design_session: DesignSession):
        """Fallback polling stream when Redis is unavailable.

        Polls the database every 2 seconds for updates.

        Args:
            design_session_id: The design session UUID.
            design_session: The DesignSession model instance.

        Yields:
            SSE formatted strings.
        """
        last_version = design_session.version
        last_status = design_session.status
        poll_interval = 2  # seconds
        max_polls = 1800  # 1 hour max

        for _ in range(max_polls):
            try:
                # Refresh from database
                design_session.refresh_from_db()

                # Check for status change
                if design_session.status != last_status:
                    last_status = design_session.status
                    state = self._get_current_state(design_session)

                    if design_session.status == "completed":
                        yield f"event: design_completed\ndata: {json.dumps(state)}\n\n"
                        break
                    else:
                        yield f"event: design_status_change\ndata: {json.dumps(state)}\n\n"

                # Check for version change (state update)
                if design_session.version != last_version:
                    last_version = design_session.version
                    state = self._get_current_state(design_session)
                    yield f"event: design_state_update\ndata: {json.dumps(state)}\n\n"

                # Send heartbeat
                yield f"event: heartbeat\ndata: {json.dumps({'time': timezone.now().isoformat()})}\n\n"

                time.sleep(poll_interval)

            except GeneratorExit:
                break
            except Exception as e:
                yield f"event: design_error\ndata: {json.dumps({'error': str(e)})}\n\n"
                break

    def _get_current_state(self, design_session: DesignSession) -> dict:
        """Get current design session state.

        Args:
            design_session: The DesignSession model instance.

        Returns:
            dict: Current state including status, version, and design data.
        """
        state = {
            "design_session_id": str(design_session.id),
            "status": design_session.status,
            "version": design_session.version,
            "is_streaming": design_session.is_streaming,
            "created_at": design_session.created_at.isoformat(),
            "updated_at": design_session.updated_at.isoformat(),
        }

        # Add design state summary
        current_state = design_session.current_state or {}
        pages = current_state.get("pages", [])
        elements = current_state.get("elements", {})

        state["state"] = {
            "pages": pages,
            "elements": elements,
            "page_count": len(pages),
            "element_count": len(elements),
        }

        # Add file URL if available
        if design_session.epgz_url:
            state["epgz_url"] = design_session.epgz_url

        return state
