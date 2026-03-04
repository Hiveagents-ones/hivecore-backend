# -*- coding: utf-8 -*-
"""URL configuration for execution app."""
from django.urls import path, include
from rest_framework.routers import DefaultRouter

from .views import (
    ExecutionRoundViewSet,
    ExecutionArtifactViewSet,
    AgentSelectionDecisionViewSet,
    ProjectExecuteView,
    ActiveExecutionsView,
    ToolCallbackView,
    EcsReadyCallbackView,
    InitCallbackView,
    FinalizeCallbackView,
    InfoGatherCallbackView,
    ExecutionTopologyView,
)
from .sse import ExecutionSSEView, ActiveExecutionsSSEView
from .preview_views import (
    PreviewStatusView,
    PreviewStopView,
    PreviewExtendView,
    PreviewLogsView,
    PreviewListView,
    PreviewCallbackView,
)

router = DefaultRouter()
router.register(r'rounds', ExecutionRoundViewSet, basename='execution-round')
router.register(r'artifacts', ExecutionArtifactViewSet, basename='execution-artifact')
router.register(r'selections', AgentSelectionDecisionViewSet, basename='agent-selection')

urlpatterns = [
    path('', include(router.urls)),
    path('active/', ActiveExecutionsView.as_view(), name='execution-active'),
    # SSE endpoints for real-time updates
    path('stream/', ActiveExecutionsSSEView.as_view(), name='execution-stream'),
    path('rounds/<uuid:pk>/stream/', ExecutionSSEView.as_view(), name='execution-round-stream'),
    # Topology endpoint for monitoring flow diagram
    path('rounds/<uuid:pk>/topology/', ExecutionTopologyView.as_view(), name='execution-topology'),
    # Internal callback for async tool execution
    path('tool-callback/', ToolCallbackView.as_view(), name='tool-callback'),
    # Internal callback for ECS container ready notification
    path('ecs-ready-callback/', EcsReadyCallbackView.as_view(), name='ecs-ready-callback'),
    # Internal callback for container init completion
    path('init-callback/', InitCallbackView.as_view(), name='init-callback'),
    # Internal callback for container finalize completion (build + S3 upload)
    path('finalize-callback/', FinalizeCallbackView.as_view(), name='finalize-callback'),
    # Internal callback for ECS Claude Code info-gather completion
    path('info-gather-callback/', InfoGatherCallbackView.as_view(), name='info-gather-callback'),
    # Preview endpoints
    path('rounds/<uuid:pk>/preview/', PreviewStatusView.as_view(), name='preview-status'),
    path('rounds/<uuid:pk>/preview/stop/', PreviewStopView.as_view(), name='preview-stop'),
    path('rounds/<uuid:pk>/preview/extend/', PreviewExtendView.as_view(), name='preview-extend'),
    path('rounds/<uuid:pk>/preview/logs/', PreviewLogsView.as_view(), name='preview-logs'),
    path('previews/', PreviewListView.as_view(), name='preview-list'),
    # Internal callback for async preview startup
    path('preview/callback/', PreviewCallbackView.as_view(), name='preview-callback'),
]

# Note: ProjectExecuteView is mounted under /api/v1/projects/{id}/execute/
# in the main urls.py, not here
