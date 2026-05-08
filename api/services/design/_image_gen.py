# -*- coding: utf-8 -*-
"""Async image generation for design prototypes.

Handles on-the-fly image generation during streaming design creation:
1. When an image element arrives, call a flash LLM to produce a
   high-quality generation prompt (maintaining style consistency with
   previously generated prompts).
2. Call MiniMax image-01 API to generate the actual image.
3. Return the image URL so the caller can update the element via SSE.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# MiniMax image generation config (DB-first, env fallback)
# ---------------------------------------------------------------------------


def _get_minimax_api_base() -> str:
    """Resolve MiniMax image API base URL (DB row > env)."""
    from agentscope.scripts._llm_config import get_image_gen_config

    cfg = get_image_gen_config()
    return (
        cfg.get("base_url")
        or os.environ.get("MINIMAX_IMAGE_API_BASE")
        or "https://api.minimaxi.com"
    )


def _get_minimax_image_key() -> str:
    """Get API key for MiniMax image generation.

    Lookup precedence: ``LLMConfig`` row for ``image_generation`` →
    ``MINIMAX_API_KEY`` → ``SANDBOX_ANTHROPIC_*`` env fallbacks.
    """
    from agentscope.scripts._llm_config import get_image_gen_config

    cfg = get_image_gen_config()
    key = cfg.get("api_key") or ""
    if not key:
        key = os.environ.get("MINIMAX_API_KEY", "")
    if not key:
        key = os.environ.get("SANDBOX_ANTHROPIC_API_KEY", "")
    if not key:
        key = os.environ.get("SANDBOX_ANTHROPIC_AUTH_TOKEN", "")
    return key


# ---------------------------------------------------------------------------
# Flash LLM: generate a consistent image prompt
# ---------------------------------------------------------------------------

_PROMPT_GEN_SYSTEM = """\
你是一个专业的 AI 生图提示词专家。你的任务是根据项目需求和元素描述，\
生成一条高质量的生图 prompt（英文为主，可夹杂关键中文词）。

## 规则
1. prompt 必须包含统一的视觉风格描述（构图、光影、色调、材质表现等），\
确保同一项目中多张图的风格一致。
2. 如果提供了"之前的 prompt"，请保持相同的风格基调。
3. 只输出 prompt 文本本身，不要输出任何解释。
4. prompt 长度控制在 50-150 词。"""

_PROMPT_GEN_USER = """\
## 项目需求
{project_desc}

## 当前元素描述
{placeholder}

## 之前已生成的 prompt（保持风格一致）
{previous_prompts}

请直接输出这张图的生图 prompt："""


async def generate_image_prompt(
    project_desc: str,
    placeholder: str,
    previous_prompts: list[str],
) -> str:
    """Call a flash LLM to produce a generation prompt.

    Args:
        project_desc: Full project requirement description.
        placeholder: The image element's placeholder text.
        previous_prompts: Prompts generated for earlier images
            in the same session (for style consistency).

    Returns:
        str: The image generation prompt.
    """
    from agentscope.scripts._llm_config import get_agent_llm_config

    cfg = get_agent_llm_config()
    api_key = cfg["api_key"]
    base_url = cfg["base_url"]
    provider = cfg["provider"]
    # Prefer a flash/fast model variant; fall back to the configured model
    model = os.environ.get("FLASH_LLM_MODEL", "") or cfg["model"]

    prev_text = "\n".join(
        f"{i + 1}. {p}" for i, p in enumerate(previous_prompts)
    ) if previous_prompts else "（这是第一张图，请自行确定风格基调）"

    user_msg = _PROMPT_GEN_USER.format(
        project_desc=project_desc,
        placeholder=placeholder,
        previous_prompts=prev_text,
    )

    try:
        from anthropic import Anthropic

        if provider == "minimax":
            client = Anthropic(auth_token=api_key, base_url=base_url)
        else:
            client = Anthropic(api_key=api_key, base_url=base_url)

        # Use sync client in a thread to avoid blocking the event loop
        resp = await asyncio.to_thread(
            client.messages.create,
            model=model,
            system=_PROMPT_GEN_SYSTEM,
            messages=[{"role": "user", "content": user_msg}],
            max_tokens=512,
        )
        # Skip ThinkingBlock, find the TextBlock
        for block in resp.content:
            if getattr(block, "type", None) == "text":
                return block.text.strip()
        # If no text block found, use the first block's string repr
        return str(resp.content[0]).strip()
    except Exception:
        logger.exception("[image_gen] Flash LLM call failed, using fallback")
        # Fallback: construct a basic prompt from the placeholder
        return f"professional product design, clean white background, {placeholder}"


# ---------------------------------------------------------------------------
# MiniMax image generation
# ---------------------------------------------------------------------------

def _snap_to_8(value: int, lo: int = 512, hi: int = 2048) -> int:
    """Clamp *value* into [lo, hi] and round to nearest multiple of 8."""
    return max(lo, min(hi, round(value / 8) * 8))


async def generate_image(
    prompt: str,
    width: int | None = None,
    height: int | None = None,
) -> str | None:
    """Call MiniMax image-01 to generate an image.

    Args:
        prompt: The image generation prompt.
        width: Desired width in px (512-2048, multiples of 8).
        height: Desired height in px (512-2048, multiples of 8).
            When both are provided the API uses exact pixel size;
            otherwise falls back to aspect_ratio "1:1".

    Returns:
        The image URL, or None on failure.
    """
    api_key = _get_minimax_image_key()
    if not api_key:
        logger.warning("[image_gen] No MiniMax API key available")
        return None

    payload: dict[str, Any] = {
        "model": "image-01",
        "prompt": prompt,
        "n": 1,
        "prompt_optimizer": True,
    }

    if width and height:
        payload["width"] = _snap_to_8(width)
        payload["height"] = _snap_to_8(height)
    else:
        payload["aspect_ratio"] = "1:1"

    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(
                f"{_get_minimax_api_base()}/v1/image_generation",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            data = resp.json()
            status_code = data.get("base_resp", {}).get("status_code", -1)
            if status_code == 0:
                urls = data.get("data", {}).get("image_urls", [])
                if urls:
                    return urls[0]
            logger.warning(
                "[image_gen] MiniMax returned status %s: %s",
                status_code,
                data.get("base_resp", {}).get("status_msg", ""),
            )
    except Exception:
        logger.exception("[image_gen] MiniMax API call failed")
    return None


# ---------------------------------------------------------------------------
# Combined pipeline: flash prompt → image generation
# ---------------------------------------------------------------------------

async def generate_image_for_element(
    element_id: str,
    placeholder: str,
    project_desc: str,
    previous_prompts: list[str],
    width: int | None = None,
    height: int | None = None,
) -> dict[str, Any]:
    """Full pipeline: flash LLM → image prompt → MiniMax image generation.

    Args:
        element_id: The design element ID.
        placeholder: The image element's placeholder description.
        project_desc: Full project requirement description.
        previous_prompts: Previously generated prompts for consistency.
        width: Element width in px (passed to MiniMax for exact sizing).
        height: Element height in px.

    Returns:
        dict with keys: element_id, prompt, image_url (or None).
    """
    prompt = await generate_image_prompt(
        project_desc=project_desc,
        placeholder=placeholder,
        previous_prompts=previous_prompts,
    )
    logger.info(
        "[image_gen] Element %s prompt: %s", element_id, prompt[:100],
    )

    image_url = await generate_image(prompt, width=width, height=height)
    logger.info(
        "[image_gen] Element %s url: %s",
        element_id,
        image_url[:80] if image_url else "FAILED",
    )

    return {
        "element_id": element_id,
        "prompt": prompt,
        "image_url": image_url,
    }


# ---------------------------------------------------------------------------
# Synchronous variants — for Celery gevent workers where asyncio doesn't work
# ---------------------------------------------------------------------------


def generate_image_prompt_sync(
    project_desc: str,
    placeholder: str,
    previous_prompts: list[str],
) -> str:
    """Synchronous version of generate_image_prompt."""
    from agentscope.scripts._llm_config import get_agent_llm_config

    cfg = get_agent_llm_config()
    api_key = cfg["api_key"]
    base_url = cfg["base_url"]
    provider = cfg["provider"]
    model = os.environ.get("FLASH_LLM_MODEL", "") or cfg["model"]

    prev_text = "\n".join(
        f"{i + 1}. {p}" for i, p in enumerate(previous_prompts)
    ) if previous_prompts else "（这是第一张图，请自行确定风格基调）"

    user_msg = _PROMPT_GEN_USER.format(
        project_desc=project_desc,
        placeholder=placeholder,
        previous_prompts=prev_text,
    )

    try:
        from anthropic import Anthropic

        if provider == "minimax":
            client = Anthropic(auth_token=api_key, base_url=base_url)
        else:
            client = Anthropic(api_key=api_key, base_url=base_url)

        resp = client.messages.create(
            model=model,
            system=_PROMPT_GEN_SYSTEM,
            messages=[{"role": "user", "content": user_msg}],
            max_tokens=512,
        )
        for block in resp.content:
            if getattr(block, "type", None) == "text":
                return block.text.strip()
        return str(resp.content[0]).strip()
    except Exception:
        logger.exception("[image_gen] Flash LLM call failed, using fallback")
        return f"professional product design, clean white background, {placeholder}"


def generate_image_sync(
    prompt: str,
    width: int | None = None,
    height: int | None = None,
) -> str | None:
    """Synchronous version of generate_image."""
    import httpx as _httpx

    api_key = _get_minimax_image_key()
    if not api_key:
        logger.warning("[image_gen] No MiniMax API key available")
        return None

    payload: dict[str, Any] = {
        "model": "image-01",
        "prompt": prompt,
        "n": 1,
        "prompt_optimizer": True,
    }

    if width and height:
        payload["width"] = _snap_to_8(width)
        payload["height"] = _snap_to_8(height)
    else:
        payload["aspect_ratio"] = "1:1"

    try:
        with _httpx.Client(timeout=120.0) as client:
            resp = client.post(
                f"{_get_minimax_api_base()}/v1/image_generation",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            data = resp.json()
            status_code = data.get("base_resp", {}).get("status_code", -1)
            if status_code == 0:
                urls = data.get("data", {}).get("image_urls", [])
                if urls:
                    return urls[0]
            logger.warning(
                "[image_gen] MiniMax returned status %s: %s",
                status_code,
                data.get("base_resp", {}).get("status_msg", ""),
            )
    except Exception:
        logger.exception("[image_gen] MiniMax API call failed")
    return None
