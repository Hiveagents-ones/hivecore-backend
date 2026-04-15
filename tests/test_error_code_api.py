import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings_test")

import django  # noqa: E402

django.setup()

from django.test import TestCase, override_settings  # noqa: E402
from rest_framework.test import APIClient  # noqa: E402

# Minimal URL conf that only includes core routes
TEST_URLCONF = "tests._error_code_urls"


@override_settings(ROOT_URLCONF=TEST_URLCONF)
class TestErrorCodeAPI(TestCase):
    def setUp(self):
        self.client = APIClient()

    def test_list_all_codes(self):
        response = self.client.get("/api/v1/error-codes/")
        assert response.status_code == 200
        data = response.json()
        assert isinstance(data, dict)
        assert len(data) > 0
        for code_str, defn in data.items():
            assert "module" in defn
            assert "i18n" in defn

    def test_list_filter_by_module(self):
        response = self.client.get("/api/v1/error-codes/?module=AUTH")
        assert response.status_code == 200
        data = response.json()
        assert len(data) > 0
        for code_str, defn in data.items():
            assert defn["module"] == "AUTH"

    def test_get_single_code(self):
        response = self.client.get("/api/v1/error-codes/4010001/")
        assert response.status_code == 200
        data = response.json()
        assert data["module"] == "AUTH"
        assert "i18n" in data

    def test_get_nonexistent_code(self):
        response = self.client.get("/api/v1/error-codes/9999999/")
        assert response.status_code == 404

    def test_cache_headers(self):
        response = self.client.get("/api/v1/error-codes/")
        assert "Cache-Control" in response
