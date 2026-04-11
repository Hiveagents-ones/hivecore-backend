"""Signals for execution module.

Currently handles PreviewSession lifecycle to trigger Caddy reload
on the ECS backend server.  When a preview session is created,
updated, or deleted, we regenerate ``/etc/caddy/Caddyfile`` so the
wildcard subdomain reverse proxy picks up the change.
"""
from __future__ import annotations

import logging

from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

logger = logging.getLogger(__name__)


@receiver(post_save, sender="execution.PreviewSession")
@receiver(post_delete, sender="execution.PreviewSession")
@receiver(post_save, sender="execution.PreviewService")
@receiver(post_delete, sender="execution.PreviewService")
def _reload_caddy_on_preview_change(
    sender, instance, **kwargs,
) -> None:
    """Trigger Caddy reload when a PreviewSession changes.

    Uses celery task so the save/delete transaction returns fast.
    The task itself is idempotent and debounced by Caddy's own
    config hot-reload.
    """
    try:
        from execution.preview_tasks import reload_caddy_task

        # Use on_commit to avoid firing while the transaction is
        # still open (otherwise the worker might read stale data).
        from django.db import transaction

        def _fire():
            reload_caddy_task.delay()

        transaction.on_commit(_fire)
    except Exception:
        logger.exception(
            "Failed to schedule reload_caddy_task for "
            "PreviewSession %s", getattr(instance, "id", "?"),
        )
