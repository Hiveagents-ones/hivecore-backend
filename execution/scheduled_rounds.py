# -*- coding: utf-8 -*-
"""Celery dispatcher for subscription-style recurring rounds (P2).

The :class:`execution.models.ScheduledRound` model records a per-project
recurring execution schedule.  :func:`dispatch_scheduled_rounds` runs on
Celery Beat every 5 minutes, finds due schedules, and fires a fresh
:class:`execution.models.ExecutionRound` for each — reusing the same
launch recipe as ``ProjectExecuteView`` (round + progress + A2A task).

Firing is guarded so that:

* a schedule never stacks a round on top of an in-flight one,
* a schedule never fires when the tenant's balance is exhausted,
* a schedule auto-pauses after too many consecutive failed rounds.

Each due schedule is processed in its own transaction so one failure
never blocks the rest.  On Postgres, rows are locked with
``select_for_update(skip_locked=True)`` so overlapping dispatch runs (or
multiple beat instances) never both grab the same schedule; on backends
without row-lock support (SQLite in tests) the query degrades to a plain
read — safe because the per-project in-flight guard is the real
idempotency backstop.
"""
from __future__ import annotations

import logging

from celery import shared_task

logger = logging.getLogger(__name__)


# Platform defaults merged *under* each schedule's ``options`` before a
# round fires.  Kept here (not on the model) so the default set can evolve
# without a migration — see design note in the P2 task.
DEFAULT_OPTIONS = {
    "max_rounds": 2,
    "parallel": True,
    "pr_mode": False,
    "skip_validation": False,
    "edit_mode": False,
}


@shared_task(time_limit=300, soft_time_limit=270)
def dispatch_scheduled_rounds() -> dict:
    """Fire a round for every due, enabled ScheduledRound.

    Runs on Celery Beat (every 5 minutes).  Each due schedule is
    handled in isolation; a failure processing one is logged and
    skipped without affecting the others.

    Returns:
        `dict`:
            Counters — ``due``, ``fired``, ``skipped_running``,
            ``skipped_no_balance``, ``paused`` and ``errors``.
    """
    from django.utils import timezone

    from .models import ScheduledRound

    now = timezone.now()
    due_ids = list(
        ScheduledRound.objects
        .filter(enabled=True, next_run_at__lte=now)
        .values_list("id", flat=True)
    )

    stats = {
        "due": len(due_ids),
        "fired": 0,
        "skipped_running": 0,
        "skipped_no_balance": 0,
        "paused": 0,
        "errors": 0,
    }

    for scheduled_round_id in due_ids:
        try:
            _dispatch_one(scheduled_round_id, now, stats)
        except Exception:
            stats["errors"] += 1
            logger.exception(
                "[ScheduledRound] dispatch failed for %s",
                scheduled_round_id,
            )

    if stats["fired"] or stats["paused"]:
        logger.info("[ScheduledRound] dispatch summary: %s", stats)

    return stats


def _dispatch_one(scheduled_round_id, now, stats: dict) -> None:
    """Lock and process a single due schedule inside its own transaction.

    Args:
        scheduled_round_id:
            Primary key of the ScheduledRound to process.
        now (`datetime`):
            The dispatch cycle's reference time.
        stats (`dict`):
            Mutable counters updated in place.
    """
    from django.db import connection, transaction

    from .models import ScheduledRound

    with transaction.atomic():
        qs = ScheduledRound.objects.filter(
            id=scheduled_round_id, enabled=True,
        )
        # Row-lock on backends that support it so overlapping dispatch
        # runs never both grab the same schedule.  skip_locked lets a
        # second worker move on instead of blocking.  SQLite (tests)
        # has neither feature → plain read.
        if connection.features.has_select_for_update:
            lock_kwargs = {}
            if connection.features.has_select_for_update_skip_locked:
                lock_kwargs["skip_locked"] = True
            qs = qs.select_for_update(**lock_kwargs)

        sched = qs.select_related("project", "tenant").first()
        if sched is None:
            # Disabled since the id was listed, or locked by another
            # worker (skip_locked) — nothing to do.
            return
        if sched.next_run_at > now:
            # Advanced by a concurrent dispatch between listing and lock.
            return

        _process_locked(sched, now, stats)


def _process_locked(sched, now, stats: dict) -> None:
    """Decide and act on a locked, due schedule.

    Order of checks: in-flight guard → balance guard → previous-round
    reconciliation + auto-pause → fire.  Reconciliation happens only on
    the fire path (where ``last_round_id`` is immediately overwritten),
    so a failed round is counted exactly once even across skipped cycles.

    Args:
        sched (`ScheduledRound`):
            The locked schedule row.
        now (`datetime`):
            The dispatch cycle's reference time.
        stats (`dict`):
            Mutable counters updated in place.
    """
    from .models import ExecutionRound

    # 1. Never stack on top of an in-flight round for this project.
    has_active = ExecutionRound.objects.filter(
        project_id=sched.project_id,
        status__in=("pending", "running"),
    ).exists()
    if has_active:
        _advance(sched, now)
        sched.save(update_fields=["next_run_at", "updated_at"])
        stats["skipped_running"] += 1
        return

    # 2. Balance gate — reuse the same guard ProjectExecuteView uses.
    #    Insufficient balance is a skip, not a failure (don't penalize).
    from tenants.guards import check_credits_balance

    can_run, msg = check_credits_balance(sched.tenant)
    if not can_run:
        logger.warning(
            "[ScheduledRound] %s skipped — insufficient balance: %s",
            sched.id, msg,
        )
        _advance(sched, now)
        sched.save(update_fields=["next_run_at", "updated_at"])
        stats["skipped_no_balance"] += 1
        return

    # 3. Reconcile the previous round's outcome into the failure streak,
    #    then auto-pause before firing if the threshold is now reached.
    _reconcile_previous(sched)
    if sched.consecutive_failures >= sched.max_consecutive_failures:
        sched.enabled = False
        sched.save(update_fields=[
            "enabled", "consecutive_failures", "updated_at",
        ])
        stats["paused"] += 1
        logger.error(
            "[ScheduledRound] %s auto-paused after %d consecutive failures",
            sched.id, sched.consecutive_failures,
        )
        return

    # 4. Fire a fresh round.
    _fire(sched, now)
    stats["fired"] += 1


def _reconcile_previous(sched) -> None:
    """Fold the last fired round's terminal status into the failure streak.

    A ``failed`` previous round increments ``consecutive_failures``; a
    ``completed`` one resets it to 0.  Non-terminal / cancelled / missing
    rounds leave the streak untouched.  Mutates ``sched`` in place; the
    caller persists it.

    Args:
        sched (`ScheduledRound`):
            The schedule whose ``last_round_id`` to reconcile.
    """
    if not sched.last_round_id:
        return

    from .models import ExecutionRound

    prev_status = (
        ExecutionRound.objects
        .filter(id=sched.last_round_id)
        .values_list("status", flat=True)
        .first()
    )
    if prev_status == "failed":
        sched.consecutive_failures += 1
    elif prev_status == "completed":
        sched.consecutive_failures = 0


def _fire(sched, now) -> None:
    """Create + launch a new ExecutionRound for the schedule.

    Mirrors ``ProjectExecuteView.post`` — creates the round, its
    progress tracker, and records ``last_round_id`` before queuing
    ``execute_project_a2a`` after the surrounding transaction commits.
    If broker delivery fails after commit, the round is marked failed and
    the exception is re-raised so dispatcher error statistics stay accurate.

    Args:
        sched (`ScheduledRound`):
            The schedule firing this round.
        now (`datetime`):
            The dispatch cycle's reference time.
    """
    from django.db import transaction
    from orchestration.tasks import execute_project_a2a

    from .models import ExecutionProgress, ExecutionRound

    last_round = (
        ExecutionRound.objects
        .filter(project_id=sched.project_id)
        .order_by("-round_number")
        .first()
    )
    next_round_number = (last_round.round_number + 1) if last_round else 1

    options = {**DEFAULT_OPTIONS, **(sched.options or {})}
    # Provenance marker so fired rounds can later be filtered per-schedule
    # (schedule history UI); ScheduledRound itself only keeps last_round_id.
    options['scheduled_round_id'] = str(sched.id)

    execution_round = ExecutionRound.objects.create(
        tenant=sched.tenant,
        project=sched.project,
        round_number=next_round_number,
        requirement_text=sched.requirement_template,
        options=options,
        status="pending",
        bundle_version=sched.bundle_version or "",
    )

    ExecutionProgress.objects.create(
        execution_round=execution_round,
        current_phase="queued",
        total_requirements=1,
    )

    # _fire runs inside _dispatch_one's transaction: pin the lifecycle to
    # this pending round before the worker is enqueued.
    sched.project.latest_execution_round_id = str(execution_round.id)
    sched.project.save(update_fields=["latest_execution_round_id"])

    def _enqueue_after_commit() -> None:
        try:
            execute_project_a2a.apply_async(args=[str(execution_round.id)])
        except Exception as exc:
            execution_round.fail(
                "Scheduled execution enqueue failed: "
                f"{type(exc).__name__}: {exc}"
            )
            raise

    transaction.on_commit(_enqueue_after_commit)

    sched.last_round_id = str(execution_round.id)
    _advance(sched, now)
    sched.save(update_fields=[
        "last_round_id", "next_run_at", "consecutive_failures", "updated_at",
    ])

    logger.info(
        "[ScheduledRound] %s fired round %s (#%d) for project %s",
        sched.id, execution_round.id, next_round_number, sched.project_id,
    )


def _advance(sched, now) -> None:
    """Advance ``next_run_at`` by one interval from its current value.

    If that would still leave ``next_run_at`` in the past (the dispatcher
    fell behind), it snaps to ``now + interval`` instead so a stalled
    schedule catches up in one hop rather than firing a burst.  Mutates
    ``sched`` in place; the caller persists it.

    Args:
        sched (`ScheduledRound`):
            The schedule whose ``next_run_at`` to advance.
        now (`datetime`):
            The dispatch cycle's reference time.
    """
    from datetime import timedelta

    step = timedelta(minutes=sched.interval_minutes)
    nxt = sched.next_run_at + step
    if nxt <= now:
        nxt = now + step
    sched.next_run_at = nxt
