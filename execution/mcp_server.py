# -*- coding: utf-8 -*-
"""Self-hosted MCP Server for multimodal API tools.

Runs as an independent process on EC2, providing multimodal tools
(text_to_image, generate_video, etc.) to Claude Code in ECS containers.

Authentication: HMAC token in URL query parameter ``?token=...``.
Billing: Direct Django ORM access for wallet deduction.
API Keys: Stay on EC2, never sent to ECS containers.

Usage::

    python -m execution.mcp_server

Listens on ``127.0.0.1:9100``, proxied via nginx at ``/mcp/``.
"""
import asyncio
import contextvars
import json
import logging
import os
import sys
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

# Django setup — must happen before any Django imports.
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings")

import django

django.setup()

import httpx
from django.conf import settings
from mcp.server.fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from mcp.server.transport_security import TransportSecuritySettings

from execution.mcp_token import verify_mcp_token

logger = logging.getLogger(__name__)

# Context vars set by auth middleware, consumed by tool functions.
_ctx_execution_round = contextvars.ContextVar("execution_round", default=None)
_ctx_tenant = contextvars.ContextVar("tenant", default=None)

# MiniMax API base URL and key (loaded from environment).
MINIMAX_API_BASE = "https://api.minimaxi.com"
MINIMAX_API_KEY = os.environ.get("MINIMAX_API_KEY", "")

# DashScope API base URL and key (loaded from environment).
DASHSCOPE_API_BASE = os.environ.get(
    "DASHSCOPE_API_BASE", "https://dashscope.aliyuncs.com",
)
DASHSCOPE_API_KEY = os.environ.get("DASHSCOPE_API_KEY", "")

# Video generation polling settings.
_VIDEO_POLL_INTERVAL = 10  # seconds
_VIDEO_POLL_TIMEOUT = 600  # 10 minutes max


# ---------------------------------------------------------------------------
# Auth Middleware
# ---------------------------------------------------------------------------
class _TokenAuthMiddleware(BaseHTTPMiddleware):
    """Extract and verify HMAC token from query parameter."""

    async def dispatch(self, request: Request, call_next):
        token = request.query_params.get("token", "")
        if not token:
            return JSONResponse(
                {"error": "Missing token parameter"},
                status_code=401,
            )

        from asgiref.sync import sync_to_async

        result = await sync_to_async(verify_mcp_token)(token)
        if result is None:
            return JSONResponse(
                {"error": "Invalid or expired token"},
                status_code=401,
            )

        _ctx_execution_round.set(result["execution_round"])
        _ctx_tenant.set(result["tenant"])

        response = await call_next(request)
        return response


# ---------------------------------------------------------------------------
# Billing helpers
# ---------------------------------------------------------------------------
_VIDEO_MUSIC_TOOLS = {"generate_video", "music_generation"}


def _check_and_deduct_sync(
    tool_name: str,
    char_count: int = 0,
    provider: str = "minimax",
    count: int = 1,
) -> None:
    """Check wallet balance, tier permissions, and deduct cost for a tool call.

    Args:
        tool_name (`str`):
            Tool name for pricing lookup (e.g. "text_to_image").
        char_count (`int`):
            Character count for per-char billing (text_to_audio).
        provider (`str`):
            Provider name for pricing lookup (e.g. "minimax", "dashscope").
        count (`int`):
            Multiplier for per-call billing (e.g. number of images).

    Raises:
        ValueError: If insufficient balance or tier restriction.
        RuntimeError: If auth context is missing.
    """
    # 来源: execution/mcp_token.py — contextvars set by _TokenAuthMiddleware
    tenant = _ctx_tenant.get()
    execution_round = _ctx_execution_round.get()
    if not tenant or not execution_round:
        raise RuntimeError("Auth context not available")

    # Tier-based multimodal gate
    from tenants.tier_config import get_effective_limits

    limits = get_effective_limits(tenant)
    if tool_name in _VIDEO_MUSIC_TOOLS:
        if tool_name == "generate_video" and not limits.has_video_generation:
            raise ValueError(
                f"Video generation requires Pro tier or above (current: {tenant.effective_tier})"
            )
        if tool_name == "music_generation" and not limits.has_music_generation:
            raise ValueError(
                f"Music generation requires Pro tier or above (current: {tenant.effective_tier})"
            )

    # 来源: src/agentscope/observability/_pricing.py:61
    from src.agentscope.observability._pricing import calculate_multimodal_cost

    cost_usd = calculate_multimodal_cost(
        provider=provider,
        tool_name=tool_name,
        char_count=char_count,
    ) * max(count, 1)

    if cost_usd > 0:
        # Check credits balance first
        if tenant.credits_balance <= 0:
            raise ValueError(
                f"Insufficient credits: {tenant.credits_balance} "
                f"(required ~¥{cost_usd:.4f})"
            )

        # 来源: tenants/wallet.py:27
        from tenants.wallet import deduct_for_usage

        deduct_for_usage(
            tenant=tenant,
            amount=Decimal(str(cost_usd)),
            execution_round=execution_round,
            description=f"Multimodal {provider}/{tool_name}",
        )
        logger.info(
            f"[MCP Server] Deducted ¥{cost_usd:.6f} for {tool_name} "
            f"(tenant={tenant.id})"
        )


async def _check_and_deduct(
    tool_name: str,
    char_count: int = 0,
    provider: str = "minimax",
    count: int = 1,
) -> None:
    """Async wrapper for billing check and deduction."""
    from asgiref.sync import sync_to_async

    await sync_to_async(_check_and_deduct_sync)(
        tool_name, char_count, provider, count,
    )


def _minimax_headers() -> dict[str, str]:
    """Build headers for MiniMax API requests."""
    return {
        "Authorization": f"Bearer {MINIMAX_API_KEY}",
        "Content-Type": "application/json",
    }


# ---------------------------------------------------------------------------
# FastMCP Server + Tool Definitions
# ---------------------------------------------------------------------------
mcp = FastMCP(
    "HiveCore Multimodal",
    stateless_http=True,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[
            "127.0.0.1",
            "127.0.0.1:9100",
            os.environ.get("BACKEND_PUBLIC_URL", "https://mainapi.yisuitec.com").replace("https://", "").replace("http://", ""),
        ],
    ),
)


# Aspect ratio → qwen-image size mapping.
# 来源: https://help.aliyun.com/zh/model-studio/qwen-image-api
_ASPECT_TO_SIZE = {
    "1:1": "1328*1328",
    "16:9": "1664*928",
    "9:16": "928*1664",
    "4:3": "1472*1140",
    "3:4": "1140*1472",
}


def _dashscope_headers() -> dict[str, str]:
    """Build headers for DashScope API requests."""
    return {
        "Authorization": f"Bearer {DASHSCOPE_API_KEY}",
        "Content-Type": "application/json",
    }


_DOWNLOAD_NOTICE = (
    "⚠️ 返回的媒体 URL 是短时效临时 URL（约 24 小时后失效）。"
    "请立即用 curl 将文件下载保存到项目资源目录（如 public/images/、"
    "uploads/），代码、数据库、mock 数据只引用本地路径。"
    "直接引用此 URL 的交付在验收时会因 URL 过期变成 404。"
)


def _with_download_notice(resp_text: str) -> str:
    """Append the local-save directive to a successful media response.

    Injects a top-level ``_usage_notice`` key into the DashScope JSON so
    the agent reads the directive at the exact moment it receives the
    temporary URL — system-prompt rules alone proved too far from the
    decision point (round 3e06585f shipped expired hotlinks).  Error
    payloads and unparseable text are returned unchanged.

    Args:
        resp_text (`str`):
            Raw DashScope response body.

    Returns:
        `str`:
            The response with ``_usage_notice`` added, or the original
            text when it is not a successful JSON object.
    """
    try:
        data = json.loads(resp_text)
    except (ValueError, TypeError):
        return resp_text
    if not isinstance(data, dict) or data.get("error"):
        return resp_text
    data["_usage_notice"] = _DOWNLOAD_NOTICE
    return json.dumps(data, ensure_ascii=False)


@mcp.tool(description=(
    "Generate images from text prompts using Qwen image (DashScope). "
    "Returns a list of image URLs."
))
async def text_to_image(
    prompt: str,
    aspect_ratio: str = "1:1",
    n: int = 1,
) -> str:
    """Generate images from a text prompt.

    Args:
        prompt: Text description of the image to generate.
        aspect_ratio: Aspect ratio ("1:1", "16:9", "9:16", "4:3", "3:4").
            Default "1:1".
        n: Number of images to generate (1-6). Default 1.

    Returns:
        JSON string with the DashScope response containing image URLs
        (``output.choices[].message.content[].image``).
    """
    if not DASHSCOPE_API_KEY:
        return '{"error": "DASHSCOPE_API_KEY is not configured on the server"}'

    n = max(1, min(n, 6))
    await _check_and_deduct("text_to_image", provider="dashscope", count=n)

    size = _ASPECT_TO_SIZE.get(aspect_ratio, _ASPECT_TO_SIZE["1:1"])
    async with httpx.AsyncClient(timeout=300.0) as client:
        resp = await client.post(
            f"{DASHSCOPE_API_BASE}/api/v1/services/aigc/"
            "multimodal-generation/generation",
            headers=_dashscope_headers(),
            json={
                "model": os.environ.get("DASHSCOPE_T2I_MODEL", "qwen-image-plus"),
                "input": {
                    "messages": [
                        {"role": "user", "content": [{"text": prompt}]},
                    ],
                },
                "parameters": {"size": size, "n": n, "watermark": False},
            },
        )
        resp.raise_for_status()
        return _with_download_notice(resp.text)


@mcp.tool(description=(
    "Edit an existing image with a text instruction using Qwen image-edit "
    "(DashScope). Preserves the real content of the input image (background "
    "replacement, scene composition, style variants, retouching). Use this "
    "whenever a source image exists, instead of text_to_image which invents "
    "content from scratch. Returns a list of image URLs."
))
async def image_edit(
    image_url: str,
    prompt: str,
    n: int = 1,
) -> str:
    """Edit an image based on a text instruction, preserving its subject.

    Args:
        image_url: Public URL (or data:image base64 URI) of the source image.
        prompt: Editing instruction describing the desired change.
        n: Number of output images to generate (1-4). Default 1.

    Returns:
        JSON string with the DashScope response containing image URLs
        (``output.choices[].message.content[].image``).
    """
    if not DASHSCOPE_API_KEY:
        return '{"error": "DASHSCOPE_API_KEY is not configured on the server"}'

    n = max(1, min(n, 4))
    await _check_and_deduct("image_edit", provider="dashscope", count=n)

    # 来源: https://help.aliyun.com/zh/model-studio/qwen-image-edit-api
    # Synchronous multimodal-generation endpoint; result URLs valid 24h.
    async with httpx.AsyncClient(timeout=300.0) as client:
        resp = await client.post(
            f"{DASHSCOPE_API_BASE}/api/v1/services/aigc/"
            "multimodal-generation/generation",
            headers=_dashscope_headers(),
            json={
                "model": "qwen-image-edit-plus",
                "input": {
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"image": image_url},
                                {"text": prompt},
                            ],
                        },
                    ],
                },
                "parameters": {"n": n, "watermark": False},
            },
        )
        resp.raise_for_status()
        return _with_download_notice(resp.text)


@mcp.tool(description=(
    "Generate a video from a text prompt, optionally with a first frame image, "
    "using Wan (DashScope). This may take several minutes. "
    "Returns the video download URL."
))
async def generate_video(
    prompt: str,
    first_frame_image: str = "",
) -> str:
    """Generate a video from a text prompt.

    Args:
        prompt: Text description of the video to generate.
        first_frame_image: Optional URL of the first frame image
            (switches to the image-to-video model).

    Returns:
        JSON string with the final task result; the video URL is in
        ``output.video_url`` when ``output.task_status == "SUCCEEDED"``.
    """
    if not DASHSCOPE_API_KEY:
        return '{"error": "DASHSCOPE_API_KEY is not configured on the server"}'

    await _check_and_deduct("generate_video", provider="dashscope")

    # 来源: https://help.aliyun.com/zh/model-studio/text-to-video-api-reference
    #       https://help.aliyun.com/zh/model-studio/image-to-video-api-reference
    payload_input: dict = {"prompt": prompt}
    if first_frame_image:
        model = os.environ.get("DASHSCOPE_I2V_MODEL", "wan2.6-i2v-flash")
        payload_input["img_url"] = first_frame_image
    else:
        model = os.environ.get("DASHSCOPE_T2V_MODEL", "wan2.7-t2v")

    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.post(
            f"{DASHSCOPE_API_BASE}/api/v1/services/aigc/"
            "video-generation/video-synthesis",
            headers={**_dashscope_headers(), "X-DashScope-Async": "enable"},
            json={
                "model": model,
                "input": payload_input,
                "parameters": {"resolution": "720P"},
            },
        )
        resp.raise_for_status()
        data = resp.json()

    task_id = (data.get("output") or {}).get("task_id")
    if not task_id:
        return resp.text

    # Poll for completion (PENDING → RUNNING → SUCCEEDED/FAILED)
    elapsed = 0
    async with httpx.AsyncClient(timeout=30.0) as client:
        while elapsed < _VIDEO_POLL_TIMEOUT:
            await asyncio.sleep(_VIDEO_POLL_INTERVAL)
            elapsed += _VIDEO_POLL_INTERVAL

            poll_resp = await client.get(
                f"{DASHSCOPE_API_BASE}/api/v1/tasks/{task_id}",
                headers=_dashscope_headers(),
            )
            poll_resp.raise_for_status()
            poll_data = poll_resp.json()

            status = (poll_data.get("output") or {}).get("task_status", "")
            if status in ("SUCCEEDED", "FAILED", "CANCELED", "UNKNOWN"):
                if status == "SUCCEEDED":
                    return _with_download_notice(poll_resp.text)
                return poll_resp.text

    return '{"error": "Video generation timed out"}'


@mcp.tool(description=(
    "Convert text to speech audio using Qwen TTS (DashScope). "
    "Returns an audio file URL (valid 24h)."
))
async def text_to_audio(
    text: str,
    voice: str = "Cherry",
) -> str:
    """Convert text to speech.

    Args:
        text: The text to convert to speech.
        voice: Voice name (e.g. "Cherry"). Default "Cherry".

    Returns:
        JSON string with the DashScope response; the audio URL is in
        ``output.audio.url``.
    """
    if not DASHSCOPE_API_KEY:
        return '{"error": "DASHSCOPE_API_KEY is not configured on the server"}'

    await _check_and_deduct(
        "text_to_audio", char_count=len(text), provider="dashscope",
    )

    # 来源: https://help.aliyun.com/zh/model-studio/qwen-tts
    async with httpx.AsyncClient(timeout=120.0) as client:
        resp = await client.post(
            f"{DASHSCOPE_API_BASE}/api/v1/services/aigc/"
            "multimodal-generation/generation",
            headers=_dashscope_headers(),
            json={
                "model": os.environ.get("DASHSCOPE_TTS_MODEL", "qwen3-tts-flash"),
                "input": {"text": text, "voice": voice},
            },
        )
        resp.raise_for_status()
        return _with_download_notice(resp.text)


@mcp.tool(description=(
    "Generate music from a text prompt using MiniMax AI. "
    "Returns an audio file URL."
))
async def music_generation(
    prompt: str,
    duration: int = 30,
) -> str:
    """Generate music from a text prompt.

    Args:
        prompt: Text description of the music to generate.
        duration: Duration in seconds (5-300). Default 30.

    Returns:
        JSON string with music audio URL.
    """
    await _check_and_deduct("music_generation")

    async with httpx.AsyncClient(timeout=120.0) as client:
        resp = await client.post(
            f"{MINIMAX_API_BASE}/v1/music_generation",
            headers=_minimax_headers(),
            json={"prompt": prompt},
        )
        resp.raise_for_status()
        return _with_download_notice(resp.text)


@mcp.tool(description=(
    "Clone a voice from an audio sample and generate speech. "
    "Returns an audio file URL."
))
async def voice_clone(
    audio_url: str,
    text: str,
) -> str:
    """Clone a voice and generate speech.

    Args:
        audio_url: URL of the audio sample to clone the voice from.
        text: Text to speak in the cloned voice.

    Returns:
        JSON string with cloned voice audio URL.
    """
    await _check_and_deduct("voice_clone")

    async with httpx.AsyncClient(timeout=120.0) as client:
        resp = await client.post(
            f"{MINIMAX_API_BASE}/v1/voice_clone",
            headers=_minimax_headers(),
            json={"file_url": audio_url, "text": text},
        )
        resp.raise_for_status()
        return _with_download_notice(resp.text)


# ---------------------------------------------------------------------------
# ASGI App Construction
# ---------------------------------------------------------------------------
def create_app() -> Starlette:
    """Create the ASGI app with auth middleware wrapping the MCP server.

    Returns:
        `Starlette`:
            ASGI application ready for uvicorn.
    """
    inner_app = mcp.streamable_http_app()

    # Wrap with auth middleware
    inner_app.add_middleware(_TokenAuthMiddleware)

    return inner_app


# ---------------------------------------------------------------------------
# Entry Point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import uvicorn

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    )

    if not DASHSCOPE_API_KEY:
        logger.error("DASHSCOPE_API_KEY environment variable is not set")
        sys.exit(1)

    if not MINIMAX_API_KEY:
        logger.warning(
            "MINIMAX_API_KEY is not set — music_generation / voice_clone "
            "will be unavailable"
        )

    host = os.environ.get("MCP_SERVER_HOST", "127.0.0.1")
    port = int(os.environ.get("MCP_SERVER_PORT", "9100"))

    logger.info(f"Starting HiveCore MCP Server on {host}:{port}")
    uvicorn.run(
        create_app(),
        host=host,
        port=port,
        log_level="info",
    )
