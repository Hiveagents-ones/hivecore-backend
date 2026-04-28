import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings")

import django

django.setup()

import pytest
from unittest.mock import MagicMock
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from core._exception_handler import custom_exception_handler
from core._exceptions import BusinessError


def _make_request(lang="zh"):
    request = MagicMock()
    request.META = {"HTTP_ACCEPT_LANGUAGE": lang}
    request.headers = {"Accept-Language": lang}
    return request


class TestCustomExceptionHandler:
    def test_business_error_response(self):
        exc = BusinessError(4010001)
        context = {"request": _make_request(), "view": MagicMock()}
        response = custom_exception_handler(exc, context)
        assert response.status_code == 401
        assert response.data["code"] == 4010001
        assert "message" in response.data
        assert "params" in response.data

    def test_business_error_english(self):
        exc = BusinessError(4010001)
        context = {"request": _make_request("en"), "view": MagicMock()}
        response = custom_exception_handler(exc, context)
        assert response.status_code == 401
        msg = response.data["message"].lower()
        assert "expired" in msg or "log in" in msg

    def test_drf_not_found_wrapped(self):
        exc = NotFound("Resource not found")
        context = {"request": _make_request(), "view": MagicMock()}
        response = custom_exception_handler(exc, context)
        assert response.status_code == 404
        assert response.data["code"] == 4990003
        # Fallback now renders the canonical i18n message instead of the
        # upstream library detail.
        assert response.data["message"] == "资源不存在"

    def test_drf_not_found_wrapped_english(self):
        exc = NotFound("Resource not found")
        context = {"request": _make_request("en"), "view": MagicMock()}
        response = custom_exception_handler(exc, context)
        assert response.status_code == 404
        assert response.data["code"] == 4990003
        assert response.data["message"] == "Resource not found"

    def test_drf_validation_error_wrapped(self):
        exc = ValidationError({"name": ["This field is required."]})
        context = {"request": _make_request(), "view": MagicMock()}
        response = custom_exception_handler(exc, context)
        assert response.status_code == 400
        assert response.data["code"] == 4990001
        # Original detail should be replaced by the registry message.
        assert "This field is required" not in response.data["message"]

    def test_drf_permission_denied_wrapped(self):
        exc = PermissionDenied("Not allowed")
        context = {"request": _make_request(), "view": MagicMock()}
        response = custom_exception_handler(exc, context)
        assert response.status_code == 403
        assert response.data["code"] == 4030003
        assert response.data["message"] == "无权限执行该操作"

    def test_business_error_has_error_field(self):
        """Response should include 'error' field for frontend compatibility."""
        exc = BusinessError(4010001)
        context = {"request": _make_request(), "view": MagicMock()}
        response = custom_exception_handler(exc, context)
        assert "error" in response.data
        assert response.data["error"] == response.data["message"]

    def test_drf_exception_has_error_field(self):
        """DRF exceptions should also include 'error' field."""
        exc = NotFound("Resource not found")
        context = {"request": _make_request(), "view": MagicMock()}
        response = custom_exception_handler(exc, context)
        assert "error" in response.data
        assert response.data["error"] == response.data["message"]

    def test_non_drf_exception_returns_none(self):
        exc = RuntimeError("unexpected")
        context = {"request": _make_request(), "view": MagicMock()}
        response = custom_exception_handler(exc, context)
        assert response is None
