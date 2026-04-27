"""
Tenant URL configuration.
"""

from django.urls import path
from . import views

app_name = 'tenants'

urlpatterns = [
    path('', views.TenantDetailView.as_view(), name='detail'),
    path('api-key/', views.APIKeyView.as_view(), name='api-key'),
    path('quota/', views.QuotaView.as_view(), name='quota'),
    path('supporter-stats/', views.SupporterStatsView.as_view(), name='supporter-stats'),
    path('files/', views.TenantFileListView.as_view(), name='files'),
    path('files/project-summary/', views.TenantFileProjectSummaryView.as_view(), name='file-project-summary'),
    path('storage/', views.TenantStorageView.as_view(), name='storage'),
]
