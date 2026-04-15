"""URL routes for the ``core`` app."""

from django.urls import path

from core._error_code_views import error_code_detail, error_code_list

urlpatterns = [
    path("error-codes/", error_code_list, name="error-code-list"),
    path("error-codes/<int:code>/", error_code_detail, name="error-code-detail"),
]
