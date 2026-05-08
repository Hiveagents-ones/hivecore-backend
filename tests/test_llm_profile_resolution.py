"""Tests for LLMProfile resolution inside _load_db_config."""
import os
import sys
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings_test")

import django  # noqa: E402

django.setup()

from django.test import TestCase  # noqa: E402

from agentscope.scripts._llm_config import (  # noqa: E402
    _load_db_config,
    invalidate_db_cache,
)
from api._llm_secrets import encrypt  # noqa: E402
from api.models import LLMConfig, LLMProfile  # noqa: E402


class ProfileResolutionTest(TestCase):
    def setUp(self):
        invalidate_db_cache()
        from agentscope.scripts import _llm_config as _llm_mod

        _llm_mod._secret_cache.clear()
        self._secret_patch = patch.object(
            _llm_mod, "_load_secret", return_value={},
        )
        self._secret_patch.start()
        self.addCleanup(self._secret_patch.stop)

    def test_profile_supplies_all_fields_when_config_blank(self):
        prof = LLMProfile.objects.create(
            name="dashscope-qwen",
            provider="dashscope",
            base_url="https://dashscope.test/anthropic",
            api_key_encrypted=encrypt("sk-prof"),
            default_model_id="qwen3.5-plus",
        )
        LLMConfig.objects.create(
            purpose="chat", profile=prof,
            # All per-row fields blank
        )
        cfg = _load_db_config("chat")
        self.assertIsNotNone(cfg)
        self.assertEqual(cfg["provider"], "dashscope")
        self.assertEqual(cfg["base_url"], "https://dashscope.test/anthropic")
        self.assertEqual(cfg["api_key"], "sk-prof")
        self.assertEqual(cfg["model"], "qwen3.5-plus")

    def test_config_overrides_profile_provider_when_set(self):
        prof = LLMProfile.objects.create(
            name="dashscope-qwen",
            provider="dashscope",
            base_url="https://dashscope.test/anthropic",
            api_key_encrypted=encrypt("sk-prof"),
            default_model_id="qwen3.5-plus",
        )
        # chat row marks itself as 'minimax' (legacy alias) while sharing
        # the profile's endpoint+key.
        LLMConfig.objects.create(
            purpose="chat", profile=prof, provider="minimax",
        )
        cfg = _load_db_config("chat")
        self.assertEqual(cfg["provider"], "minimax")
        self.assertEqual(cfg["api_key"], "sk-prof")
        self.assertEqual(cfg["model"], "qwen3.5-plus")

    def test_config_model_id_overrides_profile_default(self):
        prof = LLMProfile.objects.create(
            name="dashscope-qwen",
            provider="dashscope",
            base_url="https://dashscope.test/anthropic",
            api_key_encrypted=encrypt("sk-prof"),
            default_model_id="qwen3.5-plus",
        )
        LLMConfig.objects.create(
            purpose="container_agent", profile=prof, model_id="qwen-flash",
        )
        cfg = _load_db_config("container_agent")
        self.assertEqual(cfg["model"], "qwen-flash")

    def test_config_api_key_overrides_profile_key(self):
        prof = LLMProfile.objects.create(
            name="shared",
            provider="dashscope",
            base_url="https://x.test",
            api_key_encrypted=encrypt("sk-prof"),
        )
        LLMConfig.objects.create(
            purpose="chat", profile=prof,
            api_key_encrypted=encrypt("sk-row"),
        )
        cfg = _load_db_config("chat")
        self.assertEqual(cfg["api_key"], "sk-row")

    def test_no_profile_uses_legacy_path(self):
        LLMConfig.objects.create(
            purpose="chat",
            provider="anthropic",
            base_url="https://standalone.test",
            model_id="claude-x",
            api_key_encrypted=encrypt("sk-row"),
        )
        cfg = _load_db_config("chat")
        self.assertEqual(cfg["provider"], "anthropic")
        self.assertEqual(cfg["base_url"], "https://standalone.test")
        self.assertEqual(cfg["model"], "claude-x")

    def test_extra_merge_row_wins(self):
        prof = LLMProfile.objects.create(
            name="x",
            provider="dashscope",
            base_url="https://x.test",
            api_key_encrypted=encrypt("k"),
            extra={"max_concurrent": 5, "scheduler_prefix": "p"},
        )
        LLMConfig.objects.create(
            purpose="chat", profile=prof,
            extra={"max_concurrent": 10},
        )
        cfg = _load_db_config("chat")
        self.assertEqual(cfg["extra"]["max_concurrent"], 10)
        self.assertEqual(cfg["extra"]["scheduler_prefix"], "p")

    def test_inactive_row_returns_none_even_with_profile(self):
        prof = LLMProfile.objects.create(
            name="x",
            provider="dashscope",
            base_url="https://x.test",
            api_key_encrypted=encrypt("k"),
        )
        LLMConfig.objects.create(
            purpose="chat", profile=prof, is_active=False,
        )
        cfg = _load_db_config("chat")
        self.assertIsNone(cfg)

    def test_profile_change_invalidates_cache(self):
        prof = LLMProfile.objects.create(
            name="x",
            provider="dashscope",
            base_url="https://x.test",
            api_key_encrypted=encrypt("k"),
            default_model_id="m1",
        )
        LLMConfig.objects.create(purpose="chat", profile=prof)
        cfg1 = _load_db_config("chat")
        self.assertEqual(cfg1["model"], "m1")
        # update via .save() triggers post_save → invalidate
        prof.default_model_id = "m2"
        prof.save()
        cfg2 = _load_db_config("chat")
        self.assertEqual(cfg2["model"], "m2")
