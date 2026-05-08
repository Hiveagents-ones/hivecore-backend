"""Tests for DB-aware variants of agentscope.scripts._llm_config helpers."""
import os
import sys
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings_test")

import django  # noqa: E402

django.setup()

from django.test import TestCase  # noqa: E402

from agentscope.scripts._llm_config import (  # noqa: E402
    get_acceptance_llm_config,
    get_agent_llm_config,
    get_embedding_config,
    get_image_gen_config,
    get_sandbox_llm_config,
    invalidate_db_cache,
)
from api._llm_secrets import encrypt  # noqa: E402
from api.models import LLMConfig  # noqa: E402


class LLMConfigDBTest(TestCase):
    def setUp(self):
        invalidate_db_cache()
        # Also flush secret cache and stub _load_secret so we don't hit
        # AWS Secrets Manager / Aliyun KMS via the developer's local creds.
        from agentscope.scripts import _llm_config as _llm_mod

        _llm_mod._secret_cache.clear()
        self._secret_patch = patch.object(
            _llm_mod, "_load_secret", return_value={},
        )
        self._secret_patch.start()
        self.addCleanup(self._secret_patch.stop)
        # Make sure env doesn't leak into the "fallback" branch unexpectedly.
        # Saved so we can restore in tearDown.
        self._saved_env = {}
        for var in [
            "AGENT_LLM_API_KEY", "AGENT_LLM_BASE_URL",
            "AGENT_LLM_MODEL", "AGENT_LLM_PROVIDER",
            "SANDBOX_ANTHROPIC_API_KEY", "SANDBOX_ANTHROPIC_BASE_URL",
            "SANDBOX_CLAUDE_CODE_MODEL",
            "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL",
            "ACCEPTANCE_LLM_API_KEY", "ACCEPTANCE_LLM_BASE_URL",
            "ACCEPTANCE_LLM_MODEL",
            "SILICONFLOW_API_KEY", "SILICONFLOW_BASE_URL",
            "SILICONFLOW_EMBEDDING_MODEL",
            "MINIMAX_API_KEY", "MINIMAX_IMAGE_API_BASE",
        ]:
            if var in os.environ:
                self._saved_env[var] = os.environ.pop(var)

    def tearDown(self):
        for k, v in self._saved_env.items():
            os.environ[k] = v
        invalidate_db_cache()

    def test_db_row_takes_precedence_for_chat(self):
        LLMConfig.objects.create(
            purpose="chat",
            provider="dashscope",
            base_url="https://example.test/v1",
            model_id="qwen-test",
            api_key_encrypted=encrypt("sk-test-key"),
        )
        cfg = get_agent_llm_config(purpose="chat")
        self.assertEqual(cfg["model"], "qwen-test")
        self.assertEqual(cfg["api_key"], "sk-test-key")
        self.assertEqual(cfg["base_url"], "https://example.test/v1")
        self.assertEqual(cfg["provider"], "dashscope")

    def test_inactive_row_falls_back_to_env(self):
        LLMConfig.objects.create(
            purpose="chat",
            provider="dashscope",
            base_url="https://example.test/v1",
            model_id="qwen-test",
            api_key_encrypted=encrypt("sk-test-key"),
            is_active=False,
        )
        os.environ["AGENT_LLM_API_KEY"] = "sk-from-env"
        os.environ["AGENT_LLM_BASE_URL"] = "https://env.test/v1"
        os.environ["AGENT_LLM_MODEL"] = "qwen-env"
        os.environ["AGENT_LLM_PROVIDER"] = "minimax"
        cfg = get_agent_llm_config(purpose="chat")
        self.assertEqual(cfg["api_key"], "sk-from-env")
        self.assertEqual(cfg["model"], "qwen-env")

    def test_invalidate_cache_picks_up_new_row(self):
        LLMConfig.objects.create(
            purpose="chat",
            provider="x",
            base_url="https://a.test",
            model_id="m1",
            api_key_encrypted=encrypt("k1"),
        )
        cfg1 = get_agent_llm_config(purpose="chat")
        self.assertEqual(cfg1["model"], "m1")
        # update() bypasses post_save; cache still serves m1.
        LLMConfig.objects.filter(purpose="chat").update(model_id="m2")
        cfg_cached = get_agent_llm_config(purpose="chat")
        self.assertEqual(cfg_cached["model"], "m1")
        invalidate_db_cache()
        cfg2 = get_agent_llm_config(purpose="chat")
        self.assertEqual(cfg2["model"], "m2")

    def test_get_sandbox_uses_sandbox_purpose(self):
        LLMConfig.objects.create(
            purpose="sandbox_claude_code",
            provider="dashscope",
            base_url="https://sb.test",
            model_id="qwen-sandbox",
            api_key_encrypted=encrypt("sb-key"),
        )
        cfg = get_sandbox_llm_config()
        self.assertEqual(cfg["ANTHROPIC_API_KEY"], "sb-key")
        self.assertEqual(cfg["ANTHROPIC_BASE_URL"], "https://sb.test")
        self.assertEqual(cfg["CLAUDE_CODE_MODEL"], "qwen-sandbox")

    def test_get_acceptance_uses_acceptance_purpose(self):
        LLMConfig.objects.create(
            purpose="acceptance_scoring",
            provider="dashscope",
            base_url="https://ac.test",
            model_id="qwen-acc",
            api_key_encrypted=encrypt("ac-key"),
        )
        cfg = get_acceptance_llm_config()
        self.assertEqual(cfg["ANTHROPIC_API_KEY"], "ac-key")
        self.assertEqual(cfg["ANTHROPIC_BASE_URL"], "https://ac.test")
        self.assertEqual(cfg["CLAUDE_CODE_MODEL"], "qwen-acc")

    def test_get_embedding_config(self):
        LLMConfig.objects.create(
            purpose="agent_embedding",
            provider="siliconflow",
            base_url="https://api.siliconflow.cn/v1",
            model_id="BAAI/bge-large-zh-v1.5",
            api_key_encrypted=encrypt("sf-key"),
        )
        cfg = get_embedding_config()
        self.assertEqual(cfg["api_key"], "sf-key")
        self.assertEqual(cfg["model"], "BAAI/bge-large-zh-v1.5")

    def test_get_image_gen_config(self):
        LLMConfig.objects.create(
            purpose="image_generation",
            provider="minimax",
            base_url="https://api.minimaxi.com/v1",
            model_id="image-01",
            api_key_encrypted=encrypt("mx-key"),
        )
        cfg = get_image_gen_config()
        self.assertEqual(cfg["api_key"], "mx-key")
        self.assertEqual(cfg["base_url"], "https://api.minimaxi.com/v1")
