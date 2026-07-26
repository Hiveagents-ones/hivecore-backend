# -*- coding: utf-8 -*-
"""URL configuration for execution app."""
from django.urls import path, include
from rest_framework.routers import DefaultRouter

from .views import (
    ExecutionRoundViewSet,
    ExecutionArtifactViewSet,
    ScheduledRoundViewSet,
    AgentSelectionDecisionViewSet,
    ProjectExecuteView,
    ActiveExecutionsView,
    ToolCallbackView,
    EcsReadyCallbackView,
    InitCallbackView,
    FinalizeCallbackView,
    InfoGatherCallbackView,
    OrchestratorCallbackView,
    ExecutionTopologyView,
    MarkWaitingUserView,
    SaveContinuationKeyView,
)
from .preview_views import (
    PreviewStatusView,
    PreviewStopView,
    PreviewExtendView,
    PreviewLogsView,
    PreviewListView,
    PreviewCallbackView,
    ContainerPreviewReadyView,
    PreviewCaddyConfigView,
)

router = DefaultRouter()
router.register(r'rounds', ExecutionRoundViewSet, basename='execution-round')
router.register(r'artifacts', ExecutionArtifactViewSet, basename='execution-artifact')
router.register(r'selections', AgentSelectionDecisionViewSet, basename='agent-selection')
router.register(r'scheduled-rounds', ScheduledRoundViewSet, basename='scheduled-round')

urlpatterns = [
    path('', include(router.urls)),
    path('active/', ActiveExecutionsView.as_view(), name='execution-active'),
    # Topology endpoint for monitoring flow diagram
    path('rounds/<uuid:pk>/topology/', ExecutionTopologyView.as_view(), name='execution-topology'),
    # Internal callback: orchestrator marks a round waiting for user input (P3)
    path('rounds/<uuid:pk>/mark-waiting-user/', MarkWaitingUserView.as_view(), name='mark-waiting-user'),
    path('rounds/<uuid:pk>/save-continuation/', SaveContinuationKeyView.as_view(), name='save-continuation'),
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
    # Internal callback for container orchestration completion (replaces polling)
    path('orchestrator-callback/', OrchestratorCallbackView.as_view(), name='orchestrator-callback'),
    # Preview endpoints
    path('rounds/<uuid:pk>/preview/', PreviewStatusView.as_view(), name='preview-status'),
    path('rounds/<uuid:pk>/preview/stop/', PreviewStopView.as_view(), name='preview-stop'),
    path('rounds/<uuid:pk>/preview/extend/', PreviewExtendView.as_view(), name='preview-extend'),
    path('rounds/<uuid:pk>/preview/logs/', PreviewLogsView.as_view(), name='preview-logs'),
    path('previews/', PreviewListView.as_view(), name='preview-list'),
    # Internal callback for async preview startup
    path('preview/callback/', PreviewCallbackView.as_view(), name='preview-callback'),
    # Internal callback from container when preview service is ready
    path('preview/container-ready/', ContainerPreviewReadyView.as_view(), name='preview-container-ready'),
    # Caddy config sync for ECS-side wildcard subdomain reverse proxy
    path('preview/caddy-config/', PreviewCaddyConfigView.as_view(), name='preview-caddy-config'),
]

# Note: ProjectExecuteView is mounted under /api/v1/projects/{id}/execute/
# in the main urls.py, not here
