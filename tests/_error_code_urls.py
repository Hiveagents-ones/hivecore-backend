"""Minimal URL conf for error code API tests."""

from django.urls import include, path

urlpatterns = [
    path("api/v1/", include("core.urls")),
]
