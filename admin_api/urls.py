"""
Admin API URL configuration.

All endpoints are prefixed with /api/admin/ in the main urls.py.
"""

from django.urls import path, include
from rest_framework.routers import DefaultRouter

from . import views

router = DefaultRouter()
router.register(r'users', views.UserViewSet, basename='admin-users')
router.register(r'tenants', views.TenantViewSet, basename='admin-tenants')
router.register(r'projects', views.ProjectViewSet, basename='admin-projects')
router.register(r'agents', views.AgentViewSet, basename='admin-agents')
router.register(r'executions', views.ExecutionRoundViewSet, basename='admin-executions')
router.register(r'wallets', views.WalletTransactionViewSet, basename='admin-wallets')

urlpatterns = [
    path('me/', views.AdminMeView.as_view(), name='admin-me'),
    path('change-password/', views.ChangePasswordView.as_view(), name='admin-change-password'),
    path('dashboard/', views.DashboardView.as_view(), name='admin-dashboard'),
    path('', include(router.urls)),
]
