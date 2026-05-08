"""Tests for the migrate_to_profiles management command."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings_test")

import django  # noqa: E402

django.setup()

from django.core.management import call_command  # noqa: E402
from django.test import TestCase  # noqa: E402

from api._llm_secrets import decrypt, encrypt  # noqa: E402
from api.models import LLMConfig, LLMProfile  # noqa: E402


class MigrateToProfilesTest(TestCase):
    def _make(self, purpose, provider, base_url, key, model="qwen3.5-plus"):
        return LLMConfig.objects.create(
            purpose=purpose, provider=provider,
            base_url=base_url, model_id=model,
            api_key_encrypted=encrypt(key),
        )

    def test_groups_by_provider_base_key_triple(self):
        # 4 rows on dashscope endpoint w/ same key BUT 2 different providers:
        #   chat/suggest -> minimax (legacy alias)
        #   acceptance/sandbox -> dashscope
        # Expected: 2 profiles produced.
        self._make("chat", "minimax", "https://ds.test", "sk-A")
        self._make("suggest_agents", "minimax", "https://ds.test", "sk-A")
        self._make("acceptance_scoring", "dashscope", "https://ds.test", "sk-A")
        self._make("sandbox_claude_code", "dashscope", "https://ds.test", "sk-A")
        self._make("agent_embedding", "siliconflow",
                   "https://sf.test", "sk-B", model="bge")

        call_command("migrate_to_profiles")

        # 3 profiles: minimax+ds+A, dashscope+ds+A, siliconflow+sf+B
        self.assertEqual(LLMProfile.objects.count(), 3)

        # All 5 LLMConfig rows now have profile FK; their endpoint+key
        # fields are blanked (profile carries them).
        for c in LLMConfig.objects.all():
            self.assertIsNotNone(c.profile)
            self.assertEqual(c.base_url, "")
            self.assertEqual(bytes(c.api_key_encrypted), b"")

    def test_default_model_id_set_when_all_rows_share_model(self):
        self._make("chat", "minimax", "https://ds.test", "sk-A", model="qwen-plus")
        self._make("suggest_agents", "minimax", "https://ds.test", "sk-A", model="qwen-plus")
        call_command("migrate_to_profiles")
        prof = LLMProfile.objects.get(provider="minimax")
        # Both rows agreed → profile.default_model_id is set, row.model_id cleared
        self.assertEqual(prof.default_model_id, "qwen-plus")
        for c in LLMConfig.objects.filter(profile=prof):
            self.assertEqual(c.model_id, "")

    def test_default_model_id_blank_when_rows_disagree(self):
        self._make("chat", "minimax", "https://ds.test", "sk-A", model="qwen-plus")
        self._make("suggest_agents", "minimax", "https://ds.test", "sk-A", model="qwen-flash")
        call_command("migrate_to_profiles")
        prof = LLMProfile.objects.get(provider="minimax")
        # Disagreement → leave profile.default_model_id blank, keep per-row
        self.assertEqual(prof.default_model_id, "")
        models = set(LLMConfig.objects.filter(profile=prof).values_list("model_id", flat=True))
        self.assertEqual(models, {"qwen-plus", "qwen-flash"})

    def test_dry_run_does_not_write(self):
        self._make("chat", "minimax", "https://ds.test", "sk-A")
        call_command("migrate_to_profiles", "--dry-run")
        self.assertEqual(LLMProfile.objects.count(), 0)
        chat = LLMConfig.objects.get(purpose="chat")
        self.assertIsNone(chat.profile)
        self.assertEqual(chat.base_url, "https://ds.test")

    def test_idempotent_skips_already_bound(self):
        self._make("chat", "minimax", "https://ds.test", "sk-A")
        call_command("migrate_to_profiles")
        first_count = LLMProfile.objects.count()
        call_command("migrate_to_profiles")
        # Re-running shouldn't multiply profiles.
        self.assertEqual(LLMProfile.objects.count(), first_count)
        # And profile encrypted key should still decrypt to original.
        prof = LLMProfile.objects.first()
        self.assertEqual(decrypt(bytes(prof.api_key_encrypted)), "sk-A")

    def test_skips_rows_without_key_or_url(self):
        # An LLMConfig with no base_url AND no api_key cannot be grouped.
        # (e.g. image_generation pre-seed before user adds anything)
        LLMConfig.objects.create(
            purpose="image_generation", provider="minimax",
            base_url="", model_id="",
            api_key_encrypted=b"",
        )
        call_command("migrate_to_profiles")
        # No profile created, row left untouched.
        self.assertEqual(LLMProfile.objects.count(), 0)
        row = LLMConfig.objects.get(purpose="image_generation")
        self.assertIsNone(row.profile)
