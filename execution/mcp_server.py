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


def _check_and_deduct_sync(tool_name: str, char_count: int = 0) -> None:
    """Check wallet balance, tier permissions, and deduct cost for a tool call.

    Args:
        tool_name (`str`):
            Tool name for pricing lookup (e.g. "text_to_image").
        char_count (`int`):
            Character count for per-char billing (text_to_audio).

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
        provider="minimax",
        tool_name=tool_name,
        char_count=char_count,
    )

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
            description=f"Multimodal minimax/{tool_name}",
        )
        logger.info(
            f"[MCP Server] Deducted ¥{cost_usd:.6f} for {tool_name} "
            f"(tenant={tenant.id})"
        )


async def _check_and_deduct(tool_name: str, char_count: int = 0) -> None:
    """Async wrapper for billing check and deduction."""
    from asgiref.sync import sync_to_async

    await sync_to_async(_check_and_deduct_sync)(tool_name, char_count)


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


@mcp.tool(description=(
    "Generate images from text prompts using MiniMax AI. "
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
        aspect_ratio: Aspect ratio (e.g. "1:1", "16:9", "9:16"). Default "1:1".
        n: Number of images to generate (1-9). Default 1.

    Returns:
        JSON string with image URLs.
    """
    await _check_and_deduct("text_to_image")

    async with httpx.AsyncClient(timeout=120.0) as client:
        resp = await client.post(
            f"{MINIMAX_API_BASE}/v1/image_generation",
            headers=_minimax_headers(),
            json={
                "model": "image-01",
                "prompt": prompt,
                "aspect_ratio": aspect_ratio,
                "n": n,
            },
        )
        resp.raise_for_status()
        return resp.text


@mcp.tool(description=(
    "Generate a video from a text prompt, optionally with a first frame image. "
    "This may take several minutes. Returns the video download URL."
))
async def generate_video(
    prompt: str,
    first_frame_image: str = "",
) -> str:
    """Generate a video from a text prompt.

    Args:
        prompt: Text description of the video to generate.
        first_frame_image: Optional URL of the first frame image.

    Returns:
        JSON string with video URL and status.
    """
    await _check_and_deduct("generate_video")

    payload: dict = {"prompt": prompt}
    if first_frame_image:
        payload["first_frame_image"] = first_frame_image

    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            f"{MINIMAX_API_BASE}/v1/video_generation",
            headers=_minimax_headers(),
            json=payload,
        )
        resp.raise_for_status()
        data = resp.json()

    task_id = data.get("task_id")
    if not task_id:
        return resp.text

    # Poll for completion
    elapsed = 0
    async with httpx.AsyncClient(timeout=30.0) as client:
        while elapsed < _VIDEO_POLL_TIMEOUT:
            await asyncio.sleep(_VIDEO_POLL_INTERVAL)
            elapsed += _VIDEO_POLL_INTERVAL

            poll_resp = await client.get(
                f"{MINIMAX_API_BASE}/v1/query/video_generation",
                params={"task_id": task_id},
                headers=_minimax_headers(),
            )
            poll_resp.raise_for_status()
            poll_data = poll_resp.json()

            status = poll_data.get("status", "")
            if status in ("completed", "success", "Finished"):
                return poll_resp.text
            if status in ("failed", "error"):
                return poll_resp.text

    return '{"error": "Video generation timed out"}'


@mcp.tool(description=(
    "Convert text to speech audio using MiniMax AI. "
    "Returns an audio file URL or base64 data."
))
async def text_to_audio(
    text: str,
    voice_id: str = "male-qn-qingse",
    speed: float = 1.0,
) -> str:
    """Convert text to speech.

    Args:
        text: The text to convert to speech.
        voice_id: Voice ID to use. Default "male-qn-qingse".
        speed: Speech speed multiplier (0.5-2.0). Default 1.0.

    Returns:
        JSON string with audio data or URL.
    """
    await _check_and_deduct("text_to_audio", char_count=len(text))

    async with httpx.AsyncClient(timeout=120.0) as client:
        resp = await client.post(
            f"{MINIMAX_API_BASE}/v1/t2a_v2",
            headers=_minimax_headers(),
            json={
                "model": "speech-02-hd",
                "text": text,
                "voice_setting": {"voice_id": voice_id, "speed": speed},
            },
        )
        resp.raise_for_status()
        return resp.text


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
        return resp.text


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
        return resp.text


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

    if not MINIMAX_API_KEY:
        logger.error("MINIMAX_API_KEY environment variable is not set")
        sys.exit(1)

    host = os.environ.get("MCP_SERVER_HOST", "127.0.0.1")
    port = int(os.environ.get("MCP_SERVER_PORT", "9100"))

    logger.info(f"Starting HiveCore MCP Server on {host}:{port}")
    uvicorn.run(
        create_app(),
        host=host,
        port=port,
        log_level="info",
    )
