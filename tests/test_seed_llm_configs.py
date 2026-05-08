"""Tests for the seed_llm_configs management command."""
import os
import sys
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings_test")

import django  # noqa: E402

django.setup()

from django.core.management import call_command  # noqa: E402
from django.test import TestCase  # noqa: E402

from api._llm_secrets import decrypt  # noqa: E402
from api.models import LLMConfig  # noqa: E402

# We always stub _load_secret in these tests so the dev's local AWS
# credentials don't accidentally drive the seed.
_FAKE_ENV = {
    "AGENT_LLM_PROVIDER": "minimax",
    "AGENT_LLM_API_KEY": "k-agent",
    "AGENT_LLM_BASE_URL": "https://agent.test/v1",
    "AGENT_LLM_MODEL": "qwen-agent",
    "ACCEPTANCE_LLM_API_KEY": "k-acc",
    "ACCEPTANCE_LLM_BASE_URL": "https://acc.test/v1",
    "ACCEPTANCE_LLM_MODEL": "qwen-acc",
    "SANDBOX_ANTHROPIC_API_KEY": "k-sb",
    "SANDBOX_ANTHROPIC_BASE_URL": "https://sb.test/v1",
    "SANDBOX_CLAUDE_CODE_MODEL": "qwen-sb",
    "SILICONFLOW_API_KEY": "k-sf",
    "SILICONFLOW_BASE_URL": "https://sf.test/v1",
    "SILICONFLOW_EMBEDDING_MODEL": "BAAI/bge",
    "MINIMAX_API_KEY": "k-mx",
    "MINIMAX_IMAGE_API_BASE": "https://mx.test/v1",
    "CONTAINER_AGENT_MODEL": "qwen-container",
}


def _patch_secret_loader():
    from agentscope.scripts import _llm_config as _llm_mod
    return patch.object(_llm_mod, "_load_secret", return_value={})


class SeedLLMConfigsTest(TestCase):
    def setUp(self):
        # Clear caches to avoid bleed-through.
        from agentscope.scripts._llm_config import (
            _db_cache as db_cache,
            _secret_cache as secret_cache,
        )
        db_cache.clear()
        secret_cache.clear()

    def test_seeds_chat_purpose_from_env(self):
        with patch.dict(os.environ, _FAKE_ENV, clear=False), \
                _patch_secret_loader():
            call_command("seed_llm_configs")
        row = LLMConfig.objects.get(purpose="chat")
        self.assertEqual(row.provider, "minimax")
        self.assertEqual(row.base_url, "https://agent.test/v1")
        self.assertEqual(row.model_id, "qwen-agent")
        self.assertEqual(decrypt(bytes(row.api_key_encrypted)), "k-agent")

    def test_seeds_all_9_purposes(self):
        with patch.dict(os.environ, _FAKE_ENV, clear=False), \
                _patch_secret_loader():
            call_command("seed_llm_configs")
        purposes = set(LLMConfig.objects.values_list("purpose", flat=True))
        self.assertEqual(purposes, {
            "chat", "suggest_agents", "delivery_analyzer",
            "coupling_estimator", "acceptance_scoring",
            "agent_embedding", "image_generation",
            "sandbox_claude_code", "container_agent",
        })

    def test_dry_run_does_not_write(self):
        with patch.dict(os.environ, _FAKE_ENV, clear=False), \
                _patch_secret_loader():
            call_command("seed_llm_configs", "--dry-run")
        self.assertEqual(LLMConfig.objects.count(), 0)

    def test_idempotent(self):
        with patch.dict(os.environ, _FAKE_ENV, clear=False), \
                _patch_secret_loader():
            call_command("seed_llm_configs")
            call_command("seed_llm_configs")
        self.assertEqual(LLMConfig.objects.filter(purpose="chat").count(), 1)
