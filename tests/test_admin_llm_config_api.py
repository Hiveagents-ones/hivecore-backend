"""Tests for /api/admin/llm-configs/ endpoints."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings_test")

import django  # noqa: E402

django.setup()

from django.contrib.auth import get_user_model  # noqa: E402
from django.test import TestCase  # noqa: E402
from rest_framework.test import APIClient  # noqa: E402

from api._llm_secrets import decrypt, encrypt  # noqa: E402
from api.models import LLMConfig  # noqa: E402


class AdminLLMConfigAPITest(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            "admin", "a@x.com", "pw",
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def test_list_returns_masked_api_key(self):
        LLMConfig.objects.create(
            purpose="chat",
            provider="dashscope",
            base_url="https://x.test",
            model_id="qwen",
            api_key_encrypted=encrypt("sk-secret-leak"),
        )
        resp = self.client.get("/api/admin/llm-configs/")
        self.assertEqual(resp.status_code, 200, resp.content)
        # Endpoint may or may not paginate; accept either shape.
        data = resp.data
        rows = (
            data["results"]
            if isinstance(data, dict) and "results" in data
            else list(data)
        )
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertTrue(row["api_key_set"])
        self.assertNotIn("sk-secret-leak", str(resp.data))

    def test_create_encrypts_api_key(self):
        resp = self.client.post(
            "/api/admin/llm-configs/",
            {
                "purpose": "chat",
                "provider": "dashscope",
                "base_url": "https://x.test",
                "model_id": "qwen",
                "api_key": "sk-new-key",
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        row = LLMConfig.objects.get(purpose="chat")
        self.assertEqual(decrypt(bytes(row.api_key_encrypted)), "sk-new-key")

    def test_update_keeps_existing_api_key_when_blank(self):
        cfg = LLMConfig.objects.create(
            purpose="chat",
            provider="dashscope",
            base_url="https://x.test",
            model_id="qwen",
            api_key_encrypted=encrypt("sk-original"),
        )
        resp = self.client.patch(
            f"/api/admin/llm-configs/{cfg.pk}/",
            {"model_id": "qwen-new"},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        cfg.refresh_from_db()
        self.assertEqual(decrypt(bytes(cfg.api_key_encrypted)), "sk-original")
        self.assertEqual(cfg.model_id, "qwen-new")

    def test_test_action_returns_status(self):
        cfg = LLMConfig.objects.create(
            purpose="chat",
            provider="dashscope",
            base_url="https://invalid.example.test/v1",
            model_id="qwen",
            api_key_encrypted=encrypt("sk"),
        )
        resp = self.client.post(f"/api/admin/llm-configs/{cfg.pk}/test/")
        # Accept any 2xx or 502; the body must include 'ok' key.
        self.assertIn(resp.status_code, (200, 502))
        self.assertIn("ok", resp.data)
