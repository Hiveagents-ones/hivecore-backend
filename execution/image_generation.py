# -*- coding: utf-8 -*-
"""Image generation service using MiniMax image-01 API.

This module provides AI image generation for Agent avatars using
the MiniMax image-01 model. Generated images are uploaded to cloud
storage (Aliyun OSS / AWS S3) via the unified cloud_storage layer.
"""

import hashlib
import logging
import os
import uuid

import requests

logger = logging.getLogger(__name__)

_MINIMAX_API_BASE = "https://api.minimaxi.com"


def _get_minimax_api_key() -> str | None:
    """Get MiniMax API key from environment.

    Returns:
        `str | None`:
            API key or None if not configured.
    """
    return os.environ.get("MINIMAX_API_KEY")


def _upload_to_cloud(image_bytes: bytes, agent_id: str, mime_type: str) -> str | None:
    """Upload avatar image to cloud storage and return CDN URL.

    Args:
        image_bytes (`bytes`):
            Raw image bytes.
        agent_id (`str`):
            Agent identifier for filename.
        mime_type (`str`):
            MIME type of the image.

    Returns:
        `str | None`:
            Public CDN URL or None on failure.
    """
    from backend.cloud_storage import upload_object, get_cdn_url

    ext_map = {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/webp": ".webp",
    }
    ext = ext_map.get(mime_type, ".png")

    short_hash = hashlib.md5(agent_id.encode()).hexdigest()[:12]
    unique = uuid.uuid4().hex[:8]
    key = f"avatars/agents/{short_hash}_{unique}{ext}"

    ok = upload_object(key, image_bytes, content_type=mime_type)
    if not ok:
        logger.error("Cloud upload failed for agent %s", agent_id)
        return None

    url = get_cdn_url(key)
    logger.info("Avatar uploaded to cloud: %s", url)
    return url


def generate_agent_avatar(
    agent_name: str,
    agent_description: str,
    agent_id: str,
    style: str = "professional",
) -> dict:
    """Generate an avatar image for an Agent using MiniMax image-01.

    Args:
        agent_name (`str`):
            The name/role of the agent (e.g., "Frontend Developer").
        agent_description (`str`):
            Description of the agent's capabilities.
        agent_id (`str`):
            Unique identifier for the agent.
        style (`str`, optional):
            Avatar style - "professional", "cartoon", "pixel", "3d".

    Returns:
        `dict`:
            Keys: success, image_url (on success), error (on failure).
    """
    api_key = _get_minimax_api_key()
    if not api_key:
        return {
            "success": False,
            "error": "MINIMAX_API_KEY not configured.",
        }

    # Build style-specific prompt fragment
    style_prompts = {
        "professional": "modern professional avatar, clean design, subtle gradient background",
        "cartoon": "cute cartoon character avatar, vibrant colors, friendly expression",
        "pixel": "pixel art avatar, retro gaming style, 8-bit aesthetic",
        "3d": "3D rendered character avatar, soft lighting, modern CGI style",
    }
    style_desc = style_prompts.get(style, style_prompts["professional"])

    prompt = (
        f"Create a single avatar icon for an AI Agent.\n"
        f"Role: {agent_name}\n"
        f"Description: {agent_description}\n\n"
        f"Style: {style_desc}\n"
        f"Requirements:\n"
        f"- Single centered character or icon\n"
        f"- Circular or rounded square composition suitable for avatar use\n"
        f"- High contrast, easily recognizable at small sizes\n"
        f"- No text or labels in the image\n"
        f"- Professional tech industry aesthetic\n"
        f"- Symbolic representation of the role"
    )

    try:
        logger.info("Generating avatar for agent: %s (MiniMax image-01)", agent_id)

        resp = requests.post(
            f"{_MINIMAX_API_BASE}/v1/image_generation",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": "image-01",
                "prompt": prompt,
                "aspect_ratio": "1:1",
                "n": 1,
                "response_format": "url",
            },
            timeout=120,
        )
        resp.raise_for_status()
        data = resp.json()

        # Check MiniMax response status
        base_resp = data.get("base_resp", {})
        if base_resp.get("status_code", 0) != 0:
            error_msg = base_resp.get("status_msg", "Unknown MiniMax error")
            logger.error("MiniMax API error for %s: %s", agent_id, error_msg)
            return {"success": False, "error": error_msg}

        # Extract image URL(s) from response
        image_urls = data.get("data", {}).get("image_urls", [])
        if not image_urls:
            return {"success": False, "error": "No image generated in response"}

        # Download the image and upload to cloud storage
        minimax_url = image_urls[0]
        img_resp = requests.get(minimax_url, timeout=60)
        img_resp.raise_for_status()

        content_type = img_resp.headers.get("Content-Type", "image/png")
        image_bytes = img_resp.content

        cloud_url = _upload_to_cloud(image_bytes, agent_id, content_type)
        if not cloud_url:
            return {"success": False, "error": "Failed to upload avatar to cloud storage"}

        logger.info("Avatar generated successfully for: %s → %s", agent_id, cloud_url)
        return {
            "success": True,
            "image_url": cloud_url,
        }

    except requests.exceptions.RequestException as e:
        logger.error("Avatar generation HTTP error for %s: %s", agent_id, e)
        return {"success": False, "error": str(e)}
    except Exception as e:
        logger.error("Avatar generation failed for %s: %s", agent_id, e)
        return {"success": False, "error": str(e)}


def generate_avatars_batch(
    agents: list[dict],
    style: str = "professional",
) -> list[dict]:
    """Generate avatars for multiple agents.

    Args:
        agents (`list[dict]`):
            List of dicts with 'agent_id', 'name', 'description'.
        style (`str`, optional):
            Avatar style.

    Returns:
        `list[dict]`:
            List of dicts with 'agent_id' and 'avatar_url' or 'error'.
    """
    results = []

    for agent in agents:
        result = generate_agent_avatar(
            agent_name=agent.get("name", "AI Agent"),
            agent_description=agent.get("description", ""),
            agent_id=agent.get("agent_id", "unknown"),
            style=style,
        )

        results.append({
            "agent_id": agent.get("agent_id"),
            "avatar_url": result.get("image_url") if result["success"] else None,
            "error": result.get("error") if not result["success"] else None,
        })

    return results
