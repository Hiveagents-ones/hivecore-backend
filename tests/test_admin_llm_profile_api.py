"""Tests for /api/admin/llm-profiles/ endpoints + LLMConfig profile FK."""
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
from api.models import LLMConfig, LLMProfile  # noqa: E402


class AdminLLMProfileAPITest(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            "admin", "a@x.com", "pw",
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def _list_rows(self, resp):
        data = resp.data
        return data["results"] if isinstance(data, dict) and "results" in data else list(data)

    def test_create_profile_encrypts_key(self):
        resp = self.client.post(
            "/api/admin/llm-profiles/",
            {
                "name": "dashscope-qwen",
                "provider": "dashscope",
                "base_url": "https://x.test",
                "default_model_id": "qwen3.5-plus",
                "api_key": "sk-secret",
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        prof = LLMProfile.objects.get(name="dashscope-qwen")
        self.assertEqual(decrypt(bytes(prof.api_key_encrypted)), "sk-secret")

    def test_list_masks_secret(self):
        LLMProfile.objects.create(
            name="x", provider="dashscope",
            base_url="https://x.test",
            api_key_encrypted=encrypt("sk-leak"),
        )
        resp = self.client.get("/api/admin/llm-profiles/")
        self.assertEqual(resp.status_code, 200)
        rows = self._list_rows(resp)
        self.assertTrue(rows[0]["api_key_set"])
        self.assertNotIn("sk-leak", str(resp.data))

    def test_partial_update_keeps_existing_key(self):
        prof = LLMProfile.objects.create(
            name="x", provider="dashscope", base_url="https://x.test",
            api_key_encrypted=encrypt("sk-original"),
        )
        resp = self.client.patch(
            f"/api/admin/llm-profiles/{prof.pk}/",
            {"default_model_id": "qwen-flash"},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        prof.refresh_from_db()
        self.assertEqual(decrypt(bytes(prof.api_key_encrypted)), "sk-original")
        self.assertEqual(prof.default_model_id, "qwen-flash")

    def test_config_count_field(self):
        prof = LLMProfile.objects.create(
            name="x", provider="dashscope", base_url="https://x.test",
            api_key_encrypted=encrypt("k"),
        )
        LLMConfig.objects.create(purpose="chat", profile=prof)
        LLMConfig.objects.create(purpose="suggest_agents", profile=prof)
        resp = self.client.get(f"/api/admin/llm-profiles/{prof.pk}/")
        self.assertEqual(resp.data["config_count"], 2)

    def test_protect_delete_blocks_when_bound(self):
        prof = LLMProfile.objects.create(
            name="x", provider="dashscope", base_url="https://x.test",
            api_key_encrypted=encrypt("k"),
        )
        LLMConfig.objects.create(purpose="chat", profile=prof)
        resp = self.client.delete(f"/api/admin/llm-profiles/{prof.pk}/")
        # PROTECT FK should error rather than cascade-delete configs.
        self.assertIn(resp.status_code, (400, 409, 500))
        self.assertTrue(LLMProfile.objects.filter(pk=prof.pk).exists())

    def test_test_action_returns_status_shape(self):
        prof = LLMProfile.objects.create(
            name="x", provider="dashscope",
            base_url="https://invalid.example.test/v1",
            api_key_encrypted=encrypt("k"),
            default_model_id="qwen",
        )
        resp = self.client.post(f"/api/admin/llm-profiles/{prof.pk}/test/")
        self.assertIn(resp.status_code, (200, 502))
        self.assertIn("ok", resp.data)


class AdminLLMConfigProfileFKTest(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            "admin", "a@x.com", "pw",
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.profile = LLMProfile.objects.create(
            name="dashscope-qwen", provider="dashscope",
            base_url="https://ds.test/anthropic",
            api_key_encrypted=encrypt("sk-prof"),
            default_model_id="qwen3.5-plus",
        )

    def test_create_config_with_profile(self):
        resp = self.client.post(
            "/api/admin/llm-configs/",
            {
                "purpose": "chat",
                "profile": self.profile.pk,
                "provider": "minimax",   # legacy alias override
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        cfg = LLMConfig.objects.get(purpose="chat")
        self.assertEqual(cfg.profile_id, self.profile.pk)

    def test_list_exposes_profile_name(self):
        LLMConfig.objects.create(
            purpose="chat", profile=self.profile, provider="minimax",
        )
        resp = self.client.get("/api/admin/llm-configs/")
        rows = (
            resp.data["results"]
            if isinstance(resp.data, dict) and "results" in resp.data
            else list(resp.data)
        )
        chat = next(r for r in rows if r["purpose"] == "chat")
        self.assertEqual(chat["profile"], self.profile.pk)
        self.assertEqual(chat["profile_name"], "dashscope-qwen")

    def test_unbind_profile_via_patch(self):
        cfg = LLMConfig.objects.create(
            purpose="chat", profile=self.profile,
        )
        resp = self.client.patch(
            f"/api/admin/llm-configs/{cfg.pk}/",
            {"profile": None},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        cfg.refresh_from_db()
        self.assertIsNone(cfg.profile)
