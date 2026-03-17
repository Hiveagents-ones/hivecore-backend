# -*- coding: utf-8 -*-
"""Centralized LLM provider configuration.

LLM configuration is sourced from a cloud Secrets Manager:
- AWS Secrets Manager (default) or Aliyun KMS, based on ``CLOUD_PROVIDER``.
- hivecore/agent-llm: Agent LLM (for reasoning/orchestration)
- hivecore/sandbox-llm: Sandbox (ECS/ECI) Claude Code CLI env vars
  Keys map 1:1 to Claude Code env vars:
    ANTHROPIC_BASE_URL, ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN
  Switching provider = update the Secret, zero code changes.

For local development, override via environment variables with the same names.
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

logger = logging.getLogger(__name__)

_AWS_REGION = os.getenv("AWS_DEFAULT_REGION", "ap-northeast-1")

# TTL cache: refresh secrets every 60 seconds
_SECRET_TTL = 60
_secret_cache: dict[str, tuple[dict[str, str], float]] = {}


def _load_aliyun_secret(secret_name: str) -> dict[str, str]:
    """Load from Aliyun KMS Secrets Manager.

    Args:
        secret_name (`str`):
            The Aliyun KMS secret name.

    Returns:
        `dict[str, str]`:
            Parsed secret key-value pairs, or empty dict on failure.
    """
    try:
        from alibabacloud_kms20160120.client import Client
        from alibabacloud_tea_openapi.models import Config

        config = Config(
            access_key_id=os.getenv("ALIBABA_CLOUD_ACCESS_KEY_ID", ""),
            access_key_secret=os.getenv(
                "ALIBABA_CLOUD_ACCESS_KEY_SECRET", ""
            ),
            region_id=os.getenv("ECI_REGION", "cn-shanghai"),
        )
        client = Client(config)

        from alibabacloud_kms20160120.models import GetSecretValueRequest

        request = GetSecretValueRequest(secret_name=secret_name)
        response = client.get_secret_value(request)
        return json.loads(response.body.secret_data)
    except Exception as exc:
        logger.debug(
            "Could not load Aliyun secret '%s': %s", secret_name, exc
        )
        return {}


def _load_aws_secret(secret_name: str) -> dict[str, str]:
    """Load from AWS Secrets Manager.

    Args:
        secret_name (`str`):
            The AWS Secrets Manager secret ID.

    Returns:
        `dict[str, str]`:
            Parsed secret key-value pairs, or empty dict on failure.
    """
    try:
        import boto3

        client = boto3.client("secretsmanager", region_name=_AWS_REGION)
        response = client.get_secret_value(SecretId=secret_name)
        return json.loads(response["SecretString"])
    except Exception as exc:
        logger.debug(
            "Could not load AWS secret '%s': %s", secret_name, exc
        )
        return {}


def _load_secret(secret_name: str) -> dict[str, str]:
    """Load configuration from cloud Secrets Manager with TTL cache.

    Selects AWS Secrets Manager or Aliyun KMS based on the
    ``CLOUD_PROVIDER`` environment variable ("aliyun" or "aws"/default).

    Caches the result for 60 seconds, then re-fetches.
    This allows hot-switching providers without restarting services.

    Args:
        secret_name (`str`):
            The secret ID / name.

    Returns:
        `dict[str, str]`:
            Parsed secret key-value pairs.
    """
    now = time.time()
    cached = _secret_cache.get(secret_name)
    if cached is not None:
        value, fetched_at = cached
        if now - fetched_at < _SECRET_TTL:
            return value

    provider = os.getenv("CLOUD_PROVIDER", "local")
    if provider == "aliyun":
        result = _load_aliyun_secret(secret_name)
    else:
        result = _load_aws_secret(secret_name)

    if result:
        _secret_cache[secret_name] = (result, now)
        return result

    # On error / empty result, keep using cached value if available
    if cached is not None:
        logger.debug(
            "Falling back to cached value for secret '%s'.",
            secret_name,
        )
        return cached[0]
    return {}


def _load_env_file() -> None:
    """Load .env file if present (for local development).

    Searches common locations and loads environment variables
    without overriding existing ones.
    """
    from pathlib import Path

    env_candidates = [
        Path.cwd() / ".env",
        Path.cwd().parent / ".env",
        Path(__file__).parent.parent.parent.parent / ".env",
    ]
    for env_path in env_candidates:
        if env_path.exists():
            try:
                with open(env_path) as f:
                    for line in f:
                        line = line.strip()
                        if line and not line.startswith("#") and "=" in line:
                            key, _, value = line.partition("=")
                            key = key.strip()
                            value = value.strip().strip('"').strip("'")
                            if key and value and key not in os.environ:
                                os.environ[key] = value
                break
            except Exception:
                pass


def get_agent_llm_config() -> dict[str, str]:
    """Get Agent LLM configuration (no auto-detection, direct read).

    Priority: AWS Secret > environment variable.

    Returns:
        `dict[str, str]`:
            Keys: provider, api_key, base_url, model.
    """
    _load_env_file()
    secret = _load_secret("hivecore/agent-llm")
    return {
        "provider": (
            secret.get("AGENT_LLM_PROVIDER")
            or os.getenv("AGENT_LLM_PROVIDER", "")
        ),
        "api_key": (
            secret.get("AGENT_LLM_API_KEY")
            or os.getenv("AGENT_LLM_API_KEY", "")
        ),
        "base_url": (
            secret.get("AGENT_LLM_BASE_URL")
            or os.getenv("AGENT_LLM_BASE_URL", "")
        ),
        "model": (
            secret.get("AGENT_LLM_MODEL")
            or os.getenv("AGENT_LLM_MODEL", "")
        ),
    }


def get_sandbox_llm_config() -> dict[str, str]:
    """Get LLM env vars for ECS sandbox containers (provider-agnostic).

    The secret ``hivecore/sandbox-llm`` stores the exact env var values
    that Claude Code CLI needs.  Switching provider (OpenRouter, Anthropic
    direct, ZhiPu, etc.) only requires updating the Secret — no code
    change, no image rebuild.

    Priority: AWS Secret > environment variable.

    Returns:
        `dict[str, str]`:
            Keys: ANTHROPIC_BASE_URL, ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN.
            Values may be empty strings (e.g. ANTHROPIC_API_KEY="" for OpenRouter).
    """
    _load_env_file()
    secret = _load_secret("hivecore/sandbox-llm")
    return {
        "ANTHROPIC_BASE_URL": (
            secret.get("ANTHROPIC_BASE_URL")
            or os.getenv("SANDBOX_ANTHROPIC_BASE_URL")
            or os.getenv("ANTHROPIC_BASE_URL", "")
        ),
        "ANTHROPIC_API_KEY": (
            secret.get("ANTHROPIC_API_KEY")
            if "ANTHROPIC_API_KEY" in secret
            else os.getenv("SANDBOX_ANTHROPIC_API_KEY")
            or os.getenv("ANTHROPIC_API_KEY", "")
        ),
        "ANTHROPIC_AUTH_TOKEN": (
            secret.get("ANTHROPIC_AUTH_TOKEN")
            or os.getenv("SANDBOX_ANTHROPIC_AUTH_TOKEN")
            or os.getenv("ANTHROPIC_AUTH_TOKEN", "")
        ),
        "CLAUDE_CODE_MODEL": (
            secret.get("CLAUDE_CODE_MODEL")
            or os.getenv("SANDBOX_CLAUDE_CODE_MODEL")
            or os.getenv("CLAUDE_CODE_MODEL", "")
        ),
    }


def get_acceptance_llm_config() -> dict[str, str]:
    """Get LLM config for acceptance tasks (supports vision/screenshots).

    Reads from ``hivecore/acceptance-llm`` secret.  This allows using
    a vision-capable model (e.g. SiliconFlow Kimi K2.5) for acceptance
    while keeping a cheaper text-only model for coding tasks.

    Falls back to :func:`get_sandbox_llm_config` if the secret is not
    configured or empty.

    Returns:
        `dict[str, str]`:
            Keys: ANTHROPIC_BASE_URL, ANTHROPIC_API_KEY,
            ANTHROPIC_AUTH_TOKEN, CLAUDE_CODE_MODEL.
    """
    _load_env_file()
    # Check env vars first, then secret, then fallback to sandbox
    has_env = bool(os.getenv("ACCEPTANCE_LLM_API_KEY") or os.getenv("ACCEPTANCE_LLM_BASE_URL"))
    secret = _load_secret("hivecore/acceptance-llm") if not has_env else {}
    if not secret and not has_env:
        return get_sandbox_llm_config()
    return {
        "ANTHROPIC_BASE_URL": (
            secret.get("ANTHROPIC_BASE_URL")
            or os.getenv("ACCEPTANCE_LLM_BASE_URL", "")
        ),
        "ANTHROPIC_API_KEY": (
            secret.get("ANTHROPIC_API_KEY")
            if "ANTHROPIC_API_KEY" in secret
            else os.getenv("ACCEPTANCE_LLM_API_KEY", "")
        ),
        "ANTHROPIC_AUTH_TOKEN": (
            secret.get("ANTHROPIC_AUTH_TOKEN")
            or os.getenv("ACCEPTANCE_LLM_AUTH_TOKEN", "")
        ),
        "CLAUDE_CODE_MODEL": (
            secret.get("CLAUDE_CODE_MODEL")
            or os.getenv("ACCEPTANCE_LLM_MODEL", "")
        ),
        "SCORING_MODEL": (
            secret.get("SCORING_MODEL")
            or os.getenv("ACCEPTANCE_SCORING_MODEL", "")
        ),
    }


def get_claude_code_config() -> dict[str, str]:
    """Get Claude Code CLI config (legacy, for Docker-based execution).

    Reads from ``hivecore/claude-code-llm`` secret.  Only used by the
    Docker execution path (_claude_code.py).  ECS containers should use
    :func:`get_sandbox_llm_config` instead.

    Returns:
        `dict[str, str]`:
            Keys: api_key, base_url.
    """
    _load_env_file()
    secret = _load_secret("hivecore/claude-code-llm")
    return {
        "api_key": (
            secret.get("CLAUDE_CODE_API_KEY")
            or os.getenv("CLAUDE_CODE_API_KEY", "")
        ),
        "base_url": (
            secret.get("CLAUDE_CODE_BASE_URL")
            or os.getenv("CLAUDE_CODE_BASE_URL", "")
        ),
    }


__all__ = [
    "get_acceptance_llm_config",
    "get_agent_llm_config",
    "get_claude_code_config",
    "get_sandbox_llm_config",
]
