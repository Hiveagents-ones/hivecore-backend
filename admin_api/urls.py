"""
Admin API URL configuration.

All endpoints are prefixed with /api/admin/ in the main urls.py.
"""

from django.urls import path, include
from rest_framework.routers import DefaultRouter

from . import views
from .views_llm_config import LLMConfigViewSet
from .views_llm_profile import LLMProfileViewSet

router = DefaultRouter()

# Users & Auth
router.register(r'users', views.UserViewSet, basename='admin-users')
router.register(r'tenants', views.TenantViewSet, basename='admin-tenants')
router.register(r'invitation-codes', views.InvitationCodeViewSet, basename='admin-invitation-codes')
router.register(r'social-accounts', views.SocialAccountViewSet, basename='admin-social-accounts')

# Project Center
router.register(r'projects', views.ProjectViewSet, basename='admin-projects')
router.register(r'conversations', views.ConversationViewSet, basename='admin-conversations')
router.register(r'messages', views.MessageViewSet, basename='admin-messages')
router.register(r'requirements', views.RequirementViewSet, basename='admin-requirements')
router.register(r'files', views.FileViewSet, basename='admin-files')
router.register(r'folders', views.FolderViewSet, basename='admin-folders')
router.register(r'design-sessions', views.DesignSessionViewSet, basename='admin-design-sessions')
router.register(r'tickets', views.TicketViewSet, basename='admin-tickets')
router.register(r'notifications', views.NotificationViewSet, basename='admin-notifications')

# Agent Center
router.register(r'agents', views.AgentViewSet, basename='admin-agents')
router.register(r'team-members', views.TeamMemberViewSet, basename='admin-team-members')
router.register(r'tasks', views.TaskViewSet, basename='admin-tasks')
router.register(r'agent-selections', views.AgentSelectionViewSet, basename='admin-agent-selections')

# Execution Engine
router.register(r'executions', views.ExecutionRoundViewSet, basename='admin-executions')
router.register(r'execution-artifacts', views.ExecutionArtifactViewSet, basename='admin-execution-artifacts')
router.register(r'execution-logs', views.ExecutionLogViewSet, basename='admin-execution-logs')
router.register(r'execution-progress', views.ExecutionProgressViewSet, basename='admin-execution-progress')
router.register(r'preview-sessions', views.PreviewSessionViewSet, basename='admin-preview-sessions')

# LLM Configuration
router.register(r'llm-profiles', LLMProfileViewSet, basename='admin-llm-profiles')
router.register(r'llm-configs', LLMConfigViewSet, basename='admin-llm-configs')

# Finance
router.register(r'wallets', views.WalletTransactionViewSet, basename='admin-wallets')
router.register(r'payment-orders', views.PaymentOrderViewSet, basename='admin-payment-orders')
router.register(r'usage-records', views.UsageRecordViewSet, basename='admin-usage-records')

# Observability
router.register(r'execution-records', views.ExecutionRecordViewSet, basename='admin-execution-records')
router.register(r'timeline-events', views.TimelineEventViewSet, basename='admin-timeline-events')

# AI Assistant
router.register(r'user-assistants', views.UserAssistantViewSet, basename='admin-user-assistants')
router.register(r'assistant-memories', views.AssistantMemoryViewSet, basename='admin-assistant-memories')

urlpatterns = [
    path('me/', views.AdminMeView.as_view(), name='admin-me'),
    path('change-password/', views.ChangePasswordView.as_view(), name='admin-change-password'),
    path('dashboard/', views.DashboardView.as_view(), name='admin-dashboard'),
    path('', include(router.urls)),
]
