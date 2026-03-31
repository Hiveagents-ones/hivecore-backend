# -*- coding: utf-8 -*-
"""Celery tasks for async image generation in design prototypes.

When the design streaming loop encounters an ``image`` element, it
dispatches ``generate_design_image`` to a separate worker so that the
main chat worker is not blocked (~17 s per image).

Flow:
  design stream → detect image element → .delay() this task
  this task → flash LLM (prompt) → MiniMax (image) → update state → SSE push
"""

from __future__ import annotations

import logging

from celery import shared_task

logger = logging.getLogger(__name__)


@shared_task(
    bind=True,
    ignore_result=True,
    time_limit=120,
    soft_time_limit=100,
    max_retries=1,
)
def generate_design_image(
    self,
    *,
    session_id: str,
    element_id: str,
    placeholder: str,
    project_desc: str,
    previous_prompts: list[str],
    project_id: str,
    tenant_id: str,
    width: int | None = None,
    height: int | None = None,
) -> None:
    """Generate a real image for a design element placeholder.

    Steps:
      1. Call flash LLM to create a consistent image generation prompt.
      2. Call MiniMax image-01 to generate the image (using element size).
      3. Update the element in DesignSession.current_state with imageUrl.
      4. Push an SSE ``element update`` event so the frontend swaps the
         placeholder for the real image in real time.

    Args:
        session_id: DesignSession UUID.
        element_id: The image element ID in the design state.
        placeholder: The element's placeholder description text.
        project_desc: Full project requirement description.
        previous_prompts: Prompts generated for earlier images
            (for style consistency).
        project_id: Project ID (for SSE channel).
        tenant_id: Tenant UUID (for SSE channel).
        width: Element width in design pixels.
        height: Element height in design pixels.
    """
    import asyncio

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(
            _run(
                session_id=session_id,
                element_id=element_id,
                placeholder=placeholder,
                project_desc=project_desc,
                previous_prompts=previous_prompts,
                project_id=project_id,
                tenant_id=tenant_id,
                width=width,
                height=height,
            )
        )
    finally:
        loop.close()


async def _run(
    *,
    session_id: str,
    element_id: str,
    placeholder: str,
    project_desc: str,
    previous_prompts: list[str],
    project_id: str,
    tenant_id: str,
    width: int | None = None,
    height: int | None = None,
) -> None:
    from api.models import DesignSession
    from api.services.design._image_gen import (
        generate_image_for_element,
    )
    from observability.pubsub import publish_design_operation

    result = await generate_image_for_element(
        element_id=element_id,
        placeholder=placeholder,
        project_desc=project_desc,
        previous_prompts=previous_prompts,
        width=width,
        height=height,
    )

    image_url = result.get("image_url")
    if not image_url:
        logger.warning(
            "[image_gen_task] Failed to generate image for element %s",
            element_id,
        )
        return

    # ── Write imageUrl to Redis immediately ──────────────────────
    # During streaming, elements live in Redis (dual-write from tools.py).
    # The final DB save merges Redis imageUrls into the state.
    try:
        from api.services.design.tools import redis_set_element_image_url
        redis_set_element_image_url(session_id, element_id, image_url)
        logger.info("[image_gen_task] Wrote imageUrl to Redis for element %s", element_id)
    except Exception:
        logger.warning("[image_gen_task] Failed to write imageUrl to Redis for %s", element_id)

    # ── Also try to update DB directly (if streaming already saved state) ──
    try:
        session = DesignSession.objects.get(id=session_id)
        state = session.current_state or {}
        elements = state.get("elements", {})
        if element_id in elements:
            elements[element_id]["imageUrl"] = image_url
            session.current_state = state
            session.save(update_fields=["current_state", "updated_at"])
            logger.info("[image_gen_task] Updated element %s in DB", element_id)
        else:
            logger.info(
                "[image_gen_task] Element %s not in DB yet, Redis has it — "
                "will be merged on design save",
                element_id,
            )
    except DesignSession.DoesNotExist:
        logger.info("[image_gen_task] Session %s not in DB yet, Redis has it", session_id)

    # Push SSE update so frontend renders the real image immediately
    update_op = {
        "event": "element",
        "op": "update",
        "elementId": element_id,
        "changes": {"imageUrl": image_url},
    }

    try:
        publish_design_operation(
            design_session_id=session_id,
            tenant_id=tenant_id,
            operation=update_op,
            version=session.version + 1,
            project_id=project_id,
        )
    except Exception:
        logger.exception(
            "[image_gen_task] Failed to publish SSE for element %s",
            element_id,
        )

    # Store the prompt in Redis so subsequent image tasks can read it
    # for style consistency.
    _store_image_prompt(session_id, result.get("prompt", ""))


def _store_image_prompt(session_id: str, prompt: str) -> None:
    """Append a generated prompt to the session's prompt list in Redis."""
    try:
        from django.conf import settings
        import redis

        redis_url = getattr(settings, "REDIS_URL", None)
        if not redis_url or not prompt:
            return
        client = redis.from_url(redis_url)
        key = f"design:image_prompts:{session_id}"
        client.rpush(key, prompt)
        client.expire(key, 3600)  # 1 hour TTL
    except Exception:
        logger.debug("[image_gen_task] Failed to store prompt in Redis")


def get_previous_prompts(session_id: str) -> list[str]:
    """Read previously generated prompts from Redis for consistency."""
    try:
        from django.conf import settings
        import redis

        redis_url = getattr(settings, "REDIS_URL", None)
        if not redis_url:
            return []
        client = redis.from_url(redis_url)
        key = f"design:image_prompts:{session_id}"
        return [p.decode() for p in client.lrange(key, 0, -1)]
    except Exception:
        return []
