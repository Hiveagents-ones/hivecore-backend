"""Seed the LLMConfig table from current env vars / Secrets Manager.

Idempotent — re-running re-syncs values into existing rows. Use
``--dry-run`` to preview without writing. Run after applying the
LLMConfig migration; safe to run multiple times.

Examples
--------
    # Bootstrap all 9 purposes from current env / secrets:
    python manage.py seed_llm_configs

    # Just the chat purpose:
    python manage.py seed_llm_configs --purpose chat

    # Preview without writing:
    python manage.py seed_llm_configs --dry-run
"""
import os
from typing import Any

from django.core.management.base import BaseCommand

from api._llm_secrets import encrypt
from api.models import LLMConfig

# (purpose, provider_default, env_keys_by_field, secret_name)
# env_keys_by_field maps an LLMConfig field to the list of env vars to
# try in priority order.
_PURPOSES: list[tuple[str, str, dict[str, list[str]], str]] = [
    ("chat", "dashscope", {
        "api_key": ["AGENT_LLM_API_KEY"],
        "base_url": ["AGENT_LLM_BASE_URL"],
        "model_id": ["AGENT_LLM_MODEL"],
        "provider": ["AGENT_LLM_PROVIDER"],
    }, "hivecore/agent-llm"),
    ("suggest_agents", "dashscope", {
        "api_key": ["AGENT_LLM_API_KEY"],
        "base_url": ["AGENT_LLM_BASE_URL"],
        "model_id": ["AGENT_LLM_MODEL"],
        "provider": ["AGENT_LLM_PROVIDER"],
    }, "hivecore/agent-llm"),
    ("delivery_analyzer", "dashscope", {
        "api_key": ["AGENT_LLM_API_KEY"],
        "base_url": ["AGENT_LLM_BASE_URL"],
        "model_id": ["AGENT_LLM_MODEL"],
        "provider": ["AGENT_LLM_PROVIDER"],
    }, "hivecore/agent-llm"),
    ("coupling_estimator", "dashscope", {
        "api_key": ["COUPLING_ESTIMATOR_API_KEY", "AGENT_LLM_API_KEY"],
        "base_url": ["COUPLING_ESTIMATOR_BASE_URL", "AGENT_LLM_BASE_URL"],
        "model_id": ["COUPLING_ESTIMATOR_MODEL", "AGENT_LLM_MODEL"],
        "provider": ["AGENT_LLM_PROVIDER"],
    }, "hivecore/agent-llm"),
    ("acceptance_scoring", "dashscope", {
        "api_key": ["ACCEPTANCE_LLM_API_KEY"],
        "base_url": ["ACCEPTANCE_LLM_BASE_URL"],
        "model_id": ["ACCEPTANCE_LLM_MODEL", "ACCEPTANCE_SCORING_MODEL"],
    }, "hivecore/acceptance-llm"),
    ("agent_embedding", "siliconflow", {
        "api_key": ["SILICONFLOW_API_KEY"],
        "base_url": ["SILICONFLOW_BASE_URL"],
        "model_id": ["SILICONFLOW_EMBEDDING_MODEL"],
    }, ""),
    ("image_generation", "minimax", {
        "api_key": ["MINIMAX_API_KEY"],
        "base_url": ["MINIMAX_IMAGE_API_BASE"],
    }, ""),
    ("sandbox_claude_code", "dashscope", {
        "api_key": ["SANDBOX_ANTHROPIC_API_KEY"],
        "base_url": ["SANDBOX_ANTHROPIC_BASE_URL"],
        "model_id": ["SANDBOX_CLAUDE_CODE_MODEL"],
    }, "hivecore/sandbox-llm"),
    ("container_agent", "dashscope", {
        # CONTAINER_AGENT only really differs by model_id; reuse sandbox
        # endpoint+key so callers can override the model alone.
        "model_id": ["CONTAINER_AGENT_MODEL"],
        "api_key": ["SANDBOX_ANTHROPIC_API_KEY"],
        "base_url": ["SANDBOX_ANTHROPIC_BASE_URL"],
    }, "hivecore/sandbox-llm"),
]


def _first_env(keys: list[str]) -> str:
    for k in keys:
        v = os.environ.get(k)
        if v:
            return v
    return ""


def _try_secret(secret_name: str) -> dict[str, str]:
    if not secret_name:
        return {}
    try:
        from agentscope.scripts._llm_config import _load_secret

        return _load_secret(secret_name) or {}
    except Exception:
        return {}


class Command(BaseCommand):
    help = (
        "Seed LLMConfig from current env vars / Secrets Manager "
        "(idempotent)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show actions without writing.",
        )
        parser.add_argument(
            "--purpose",
            help="Only seed this single purpose.",
        )

    def handle(self, *args: Any, **options: Any):
        dry = options["dry_run"]
        only = options.get("purpose")

        for purpose, provider_default, env_map, secret_name in _PURPOSES:
            if only and only != purpose:
                continue
            secret = _try_secret(secret_name)

            def pick(field: str) -> str:
                v = _first_env(env_map.get(field, []))
                if v:
                    return v
                # Heuristic: secret keys are the same env var names
                for k in env_map.get(field, []):
                    if k in secret:
                        return secret[k]
                return ""

            api_key = pick("api_key")
            base_url = pick("base_url")
            model_id = pick("model_id")
            provider = pick("provider") or provider_default

            if not (api_key or base_url or model_id):
                self.stdout.write(self.style.WARNING(
                    f"[{purpose}] no env/secret found, skipping"
                ))
                continue

            payload = {
                "provider": provider,
                "base_url": base_url,
                "model_id": model_id,
                "api_key_encrypted": encrypt(api_key),
                "is_active": True,
            }

            if dry:
                self.stdout.write(self.style.NOTICE(
                    f"[DRY] {purpose}: provider={provider} "
                    f"base={base_url} model={model_id} "
                    f"key={'<set>' if api_key else '<missing>'}"
                ))
                continue

            obj, created = LLMConfig.objects.update_or_create(
                purpose=purpose, defaults=payload,
            )
            verb = "CREATED" if created else "UPDATED"
            self.stdout.write(self.style.SUCCESS(
                f"[{verb}] {purpose}: provider={provider} "
                f"base={base_url} model={model_id}"
            ))
