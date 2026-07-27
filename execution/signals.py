"""Signals for execution module.

Currently handles PreviewSession lifecycle to trigger Caddy reload
on the ECS backend server.  When a preview session is created,
updated, or deleted, we regenerate ``/etc/caddy/Caddyfile`` so the
wildcard subdomain reverse proxy picks up the change.

Also sweeps stale ``AgentTaskItem`` rows when an ExecutionRound
enters a terminal status — the orchestrator container's own exit
flush handles graceful shutdown, but this signal is the safety net
for hard kills (SIGKILL / ECI eviction / network partition) where
the container had no chance to emit final artifacts.
"""
from __future__ import annotations

import logging

from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver
from django.utils import timezone

logger = logging.getLogger(__name__)


_TERMINAL_ROUND_STATUSES = {"failed", "completed", "cancelled"}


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

        # Caddy refresh is best-effort infrastructure maintenance. A broker
        # outage after the database commit must not turn the originating API
        # request into an unhandled 500 or prevent its own recovery path.
        transaction.on_commit(_fire, robust=True)
    except Exception:
        logger.exception(
            "Failed to schedule reload_caddy_task for "
            "PreviewSession %s", getattr(instance, "id", "?"),
        )


@receiver(pre_save, sender="execution.ExecutionRound")
def _capture_prior_round_status(sender, instance, **kwargs) -> None:
    """Stash the on-disk status before save so post_save can detect
    a transition into a terminal state (avoid sweeping every time
    a still-running round is touched).
    """
    if not instance.pk:
        instance._prior_status = None
        return
    try:
        instance._prior_status = sender.objects.filter(
            pk=instance.pk,
        ).values_list("status", flat=True).first()
    except Exception:
        instance._prior_status = None


@receiver(post_save, sender="execution.ExecutionRound")
def _sweep_stale_tasks_on_round_terminal(
    sender, instance, **kwargs,
) -> None:
    """Backstop for the orchestrator-side exit flush.

    When a round transitions into ``failed`` / ``completed`` /
    ``cancelled`` and there are still ``working`` AgentTaskItem rows
    for this project, mark them as ``error`` with ``completed_at=now``.
    The orchestrator's own ``_flush_pending_task_status`` covers
    graceful exits; this signal catches the SIGKILL / network
    partition cases where the container died mid-task.

    Scope: AgentTaskItem is project-scoped (no FK to ExecutionRound),
    and HiveCore only runs one round per project at a time, so the
    project_id filter is sufficient.
    """
    if instance.status not in _TERMINAL_ROUND_STATUSES:
        return
    prior = getattr(instance, "_prior_status", None)
    # Only sweep on the transition into a terminal status — avoid
    # rewriting completed_at every time the row is saved.
    if prior == instance.status:
        return
    try:
        from api.models import AgentTaskItem
        from django.db import transaction

        project_id = instance.project_id

        def _fire() -> None:
            now = timezone.now()
            updated = AgentTaskItem.objects.filter(
                project_id=project_id,
                status="working",
                started_at__isnull=False,
            ).update(
                status="error",
                completed_at=now,
                progress=100,
            )
            if updated:
                logger.info(
                    "[round-sweep] round %s entered %s; "
                    "marked %d stale working task(s) as error",
                    instance.pk, instance.status, updated,
                )

        transaction.on_commit(_fire)
    except Exception:
        logger.exception(
            "Failed to sweep stale AgentTaskItem rows for "
            "round %s", getattr(instance, "pk", "?"),
        )
