# -*- coding: utf-8 -*-
"""LLM utility functions for initialization, calling, and JSON parsing.

This module provides:
- LLM provider initialization (via centralized _llm_config)
- Raw and JSON-structured LLM calls with retry logic
- JSON extraction and repair utilities
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)


def extract_text_from_response(resp: Any) -> str:
    """Extract text content from ChatResponse or similar objects.

    Args:
        resp: Response object (ChatResponse, dict, or string)

    Returns:
        str: Extracted text content
    """
    # If it's already a string, return it
    if isinstance(resp, str):
        return resp

    # Try get_text_content method first (Msg objects)
    # Note: ChatResponse inherits from DictMixin which makes hasattr raise KeyError
    # So we check the method exists in the class itself
    if callable(getattr(type(resp), "get_text_content", None)):
        try:
            return resp.get_text_content() or ""
        except (KeyError, AttributeError):
            pass

    # Handle ChatResponse with content attribute (check via type to avoid KeyError)
    content = None
    try:
        content = resp.content
    except (KeyError, AttributeError):
        pass

    if content is not None:
        if isinstance(content, str):
            return content
        if isinstance(content, (list, tuple)):
            text_parts = []
            for block in content:
                if isinstance(block, dict):
                    if block.get("type") == "text" and "text" in block:
                        text_parts.append(block["text"])
                    elif "content" in block:
                        text_parts.append(str(block["content"]))
                elif isinstance(block, str):
                    text_parts.append(block)
            return "\n".join(text_parts)

    # Handle dict response
    if isinstance(resp, dict):
        if "text" in resp:
            return resp["text"]
        if "content" in resp:
            return str(resp["content"])
        if "message" in resp and isinstance(resp["message"], dict):
            return resp["message"].get("content", "")

    return str(resp)


# Cached LLM instance for hot-swap support
_cached_llm: Any = None
_cached_llm_fingerprint: str = ""


def _close_llm_client(llm: Any) -> None:
    """Close the underlying HTTP client of an LLM instance.

    Prevents resource leaks when replacing cached LLM instances.
    Handles both sync (anthropic.Anthropic) and async
    (anthropic.AsyncAnthropic) clients.
    """
    client = getattr(llm, "client", None)
    if client is None:
        return
    # Sync client (anthropic.Anthropic) has .close()
    if hasattr(client, "close") and callable(client.close):
        try:
            client.close()
        except Exception:
            pass


def get_llm() -> tuple[Any, str]:
    """Get LLM instance, auto-refreshing when config changes.

    Unlike `initialize_llm()`, this function caches the LLM instance
    and only recreates it when the underlying config (provider, api_key,
    base_url, model) changes. Safe to call before every LLM invocation.

    Returns:
        `tuple[Any, str]`:
            (llm_instance, provider_name_used)
    """
    global _cached_llm, _cached_llm_fingerprint
    from ._llm_config import get_agent_llm_config

    cfg = get_agent_llm_config()
    fingerprint = f"{cfg['provider']}|{cfg['api_key']}|{cfg['base_url']}|{cfg['model']}"

    if _cached_llm is not None and fingerprint == _cached_llm_fingerprint:
        provider = cfg["provider"] or "unknown"
        return _cached_llm, provider

    # Close old client before replacing to prevent resource leaks
    if _cached_llm is not None:
        _close_llm_client(_cached_llm)

    # Config changed (or first call) — rebuild LLM
    llm, provider = initialize_llm()
    _cached_llm = llm
    _cached_llm_fingerprint = fingerprint
    logger.info("[get_llm] LLM instance refreshed: provider=%s, model=%s", provider, cfg["model"])
    return llm, provider


def initialize_llm(
    provider: str | None = None,
    silicon_creds: dict[str, str | None] | None = None,
    zhipu_creds: dict[str, str | None] | None = None,
) -> tuple[Any, str]:
    """Initialize LLM based on centralized config (no auto-detection).

    Configuration is read from AWS Secrets Manager (hivecore/agent-llm)
    or environment variables (AGENT_LLM_PROVIDER, AGENT_LLM_API_KEY, etc.).

    Args:
        provider (`str | None`, optional):
            Provider override. If None or "auto", reads from config.
        silicon_creds (`dict | None`, optional):
            Deprecated, ignored. Kept for backward compatibility.
        zhipu_creds (`dict | None`, optional):
            Deprecated, ignored. Kept for backward compatibility.

    Returns:
        `tuple[Any, str]`:
            (llm_instance, provider_name_used)
    """
    from ._llm_config import get_agent_llm_config

    cfg = get_agent_llm_config()
    # Treat None and "auto" as "read from config"
    if not provider or provider == "auto":
        provider = cfg["provider"]
    api_key = cfg["api_key"]
    base_url = cfg["base_url"]
    model = cfg["model"]

    if not provider:
        raise ValueError(
            "AGENT_LLM_PROVIDER not configured. "
            "Set in AWS Secret 'hivecore/agent-llm' or environment variable."
        )
    if not api_key:
        raise ValueError(
            "AGENT_LLM_API_KEY not configured. "
            "Set in AWS Secret 'hivecore/agent-llm' or environment variable."
        )

    from ._observability import get_logger
    obs_logger = get_logger()

    if provider in ("zhipu-anthropic",):
        # Zhipu uses Bearer token auth instead of standard x-api-key
        obs_logger.info(f"[LLM] Using Zhipu Anthropic-compatible API: {model}")

        from agentscope.model import AnthropicChatModel

        return (
            AnthropicChatModel(
                model_name=model,
                api_key=api_key,
                max_tokens=8192,
                stream=False,
                client_args={
                    "base_url": base_url,
                    "default_headers": {
                        "Authorization": f"Bearer {api_key}",
                    },
                },
            ),
            provider,
        )
    elif provider == "minimax":
        # MiniMax uses Bearer token auth (auth_token, not api_key)
        obs_logger.info(f"[LLM] Using MiniMax Anthropic-compatible API: {model}")

        from agentscope.model import AnthropicChatModel

        return (
            AnthropicChatModel(
                model_name=model,
                max_tokens=8192,
                stream=False,
                client_args={
                    "base_url": base_url,
                    "auth_token": api_key,
                },
            ),
            provider,
        )
    elif provider in ("anthropic", "siliconflow"):
        # Standard Anthropic-compatible API (x-api-key auth)
        obs_logger.info(f"[LLM] Using Anthropic-compatible API: {model}")

        from agentscope.model import AnthropicChatModel

        return (
            AnthropicChatModel(
                model_name=model,
                api_key=api_key,
                max_tokens=8192,
                stream=False,
                client_args={"base_url": base_url},
            ),
            provider,
        )
    elif provider in ("openai",):
        obs_logger.info(f"[LLM] Using OpenAI-compatible API: {model}")

        from agentscope.model import OpenAIChatModel

        return (
            OpenAIChatModel(
                model_name=model,
                api_key=api_key,
                stream=False,
                client_args={"base_url": base_url},
            ),
            provider,
        )
    else:
        raise ValueError(f"Unknown AGENT_LLM_PROVIDER: {provider}")


async def call_llm_raw(
    llm: Any,
    messages: list[dict[str, str]],
    *,
    temperature: float = 0.7,
    retries: int = 3,
    label: str = "",
    verbose: bool = False,
) -> str:
    """Call LLM and return raw text response.

    Args:
        llm: LLM model instance
        messages: List of message dicts with 'role' and 'content'
        temperature: Sampling temperature
        retries: Number of retry attempts
        label: Label for logging
        verbose: Whether to print debug info

    Returns:
        str: Raw LLM response text
    """
    import asyncio
    from ._observability import get_llm_observer

    observer = get_llm_observer()
    last_err: Exception | None = None

    # Log call start if verbose
    start_time = observer.on_call_start(label, len(messages)) if verbose else 0

    for attempt in range(retries):
        if attempt > 0 and verbose:
            # Re-start timing for retry
            start_time = observer.on_call_start(label, len(messages))

        try:
            # Rate limit API calls to prevent 429 errors
            from ._api_scheduler import zhipu_rate_limit

            async with zhipu_rate_limit(label or "agent_llm"):
                # OpenAIChatModel.__call__ is async, so await it directly
                resp = await llm(messages, temperature=temperature)
            text = extract_text_from_response(resp)

            # Track token usage if available
            usage = getattr(resp, "usage", None)
            # ChatUsage uses input_tokens/output_tokens, not prompt_tokens/completion_tokens
            # Also, DictMixin raises KeyError instead of returning default, so use .get()
            if usage:
                prompt_tokens = usage.get("input_tokens", 0) or 0
                completion_tokens = usage.get("output_tokens", 0) or 0
            else:
                prompt_tokens = 0
                completion_tokens = 0

            if verbose:
                observer.on_call_success(
                    label, start_time, prompt_tokens, completion_tokens, len(text)
                )
            elif prompt_tokens > 0 or completion_tokens > 0:
                # Still track tokens even if not verbose
                observer.ctx.track_llm_call(label, prompt_tokens, completion_tokens)

            return text
        except Exception as exc:
            last_err = exc
            if verbose:
                observer.on_call_error(label, exc, attempt + 1, retries)
            if attempt < retries - 1:
                # Longer backoff for 429 rate limit errors
                is_rate_limit = "429" in str(exc) or "rate" in str(exc).lower()
                if is_rate_limit:
                    wait_time = 10.0 * (attempt + 1)  # 10s, 20s, 30s...
                    logger.warning(
                        "[call_llm_raw] Rate limit hit, waiting %.1fs (attempt=%d)",
                        wait_time,
                        attempt + 1,
                    )
                else:
                    wait_time = 1.5 * (attempt + 1)
                await asyncio.sleep(wait_time)

    raise RuntimeError(f"LLM 调用失败 ({label}): {last_err}")


def extract_json_block(text: str) -> str | None:
    """Extract JSON block from markdown code fence.

    Args:
        text: Text potentially containing ```json ... ``` block

    Returns:
        str or None: Extracted JSON string or None if not found
    """
    # Try to find ```json ... ``` block
    pattern = r"```(?:json)?\s*\n?([\s\S]*?)\n?```"
    match = re.search(pattern, text)
    if match:
        return match.group(1).strip()

    # Try to find raw JSON object/array
    text = text.strip()
    if text.startswith("{") or text.startswith("["):
        return text

    return None


def repair_truncated_json(text: str) -> str:
    """Attempt to repair truncated JSON by balancing brackets.

    Args:
        text: Potentially truncated JSON string

    Returns:
        str: Repaired JSON string
    """
    text = text.strip()
    if not text:
        return text

    # Count brackets
    open_braces = text.count("{")
    close_braces = text.count("}")
    open_brackets = text.count("[")
    close_brackets = text.count("]")

    # Add missing closing brackets
    result = text
    result += "]" * (open_brackets - close_brackets)
    result += "}" * (open_braces - close_braces)

    return result


def parse_json_from_text(text: str) -> dict[str, Any] | list[Any] | None:
    """Parse JSON from text with multiple fallback strategies.

    Args:
        text: Text containing JSON data

    Returns:
        Parsed JSON object or None if parsing fails
    """
    if not text:
        return None

    # Strategy 1: Direct parse
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    # Strategy 2: Extract from code block
    extracted = extract_json_block(text)
    if extracted:
        try:
            return json.loads(extracted)
        except json.JSONDecodeError:
            # Strategy 3: Repair truncated JSON
            repaired = repair_truncated_json(extracted)
            try:
                return json.loads(repaired)
            except json.JSONDecodeError:
                pass

    # Strategy 4: Find first { or [ and parse from there
    for start_char, end_char in [("{", "}"), ("[", "]")]:
        start_idx = text.find(start_char)
        if start_idx >= 0:
            # Find matching end
            depth = 0
            in_string = False
            escape = False
            for i, c in enumerate(text[start_idx:], start_idx):
                if escape:
                    escape = False
                    continue
                if c == "\\":
                    escape = True
                    continue
                if c == '"' and not escape:
                    in_string = not in_string
                    continue
                if in_string:
                    continue
                if c == start_char:
                    depth += 1
                elif c == end_char:
                    depth -= 1
                    if depth == 0:
                        candidate = text[start_idx : i + 1]
                        try:
                            return json.loads(candidate)
                        except json.JSONDecodeError:
                            break

    return None


async def call_llm_json(
    llm: Any,
    messages: list[dict[str, str]],
    *,
    temperature: float = 0.7,
    retries: int = 3,
    label: str = "",
    verbose: bool = False,
) -> tuple[dict[str, Any], str]:
    """Call LLM and parse response as JSON.

    Args:
        llm: LLM model instance
        messages: List of message dicts with 'role' and 'content'
        temperature: Sampling temperature
        retries: Number of retry attempts
        label: Label for logging
        verbose: Whether to print debug info

    Returns:
        tuple: (parsed_json_dict, raw_response_text)

    Raises:
        RuntimeError: If JSON parsing fails after all retries
    """
    raw = await call_llm_raw(
        llm,
        messages,
        temperature=temperature,
        retries=retries,
        label=label,
        verbose=verbose,
    )

    parsed = parse_json_from_text(raw)
    if parsed is not None:
        if isinstance(parsed, dict):
            return parsed, raw
        elif isinstance(parsed, list):
            return {"items": parsed}, raw

    # If parsing failed, return empty dict with warning
    if verbose:
        from ._observability import get_llm_observer
        get_llm_observer().on_json_parse_error(label, len(raw))
    return {}, raw


__all__ = [
    "get_llm",
    "initialize_llm",
    "call_llm_raw",
    "call_llm_json",
    "extract_json_block",
    "repair_truncated_json",
    "parse_json_from_text",
    "extract_text_from_response",
]
