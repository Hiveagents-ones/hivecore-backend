# -*- coding: utf-8 -*-
"""Tests for the ScheduledRound recurring-round dispatcher (P2).

Covers the dispatch decision tree: due-and-idle fires a round, not-due
is untouched, an in-flight round defers, previous-round outcomes fold
into the failure streak (accumulate / reset / auto-pause), and an
exhausted balance skips without penalty.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest import mock

import pytest
from django.utils import timezone

from execution.scheduled_rounds import dispatch_scheduled_rounds

_APPLY_ASYNC = "orchestration.tasks.execute_project_a2a.apply_async"


def _make_tenant(slug, *, balance="100"):
    from tenants.models import Tenant

    return Tenant.objects.create(
        name="t", slug=slug, wallet_balance=Decimal(balance),
    )


def _make_project(tenant):
    from api.models import Project

    return Project.objects.create(name="p", tenant=tenant)


def _make_schedule(tenant, project, **kwargs):
    from execution.models import ScheduledRound

    defaults = dict(
        name="nightly",
        requirement_template="做个落地页",
        interval_minutes=60,
        enabled=True,
        next_run_at=timezone.now() - timedelta(minutes=1),
    )
    defaults.update(kwargs)
    return ScheduledRound.objects.create(
        tenant=tenant, project=project, **defaults,
    )


def _make_round(tenant, project, number, status):
    from execution.models import ExecutionRound

    return ExecutionRound.objects.create(
        tenant=tenant, project=project, round_number=number,
        requirement_text="r", status=status,
    )


@pytest.mark.django_db(transaction=True)
def test_due_schedule_fires_and_advances():
    from execution.models import ExecutionProgress, ExecutionRound

    t = _make_tenant("sr-fire")
    p = _make_project(t)
    original_next = timezone.now() - timedelta(minutes=1)
    sched = _make_schedule(t, p, next_run_at=original_next)

    with mock.patch(_APPLY_ASYNC) as apply_async:
        stats = dispatch_scheduled_rounds()

    apply_async.assert_called_once()
    assert stats["due"] == 1 and stats["fired"] == 1

    er = ExecutionRound.objects.get(project=p)
    assert er.status == "pending"
    assert er.round_number == 1
    assert er.requirement_text == "做个落地页"
    # Platform defaults merged in (schedule.options was empty).
    assert er.options["max_rounds"] == 2
    assert er.options["parallel"] is True
    assert ExecutionProgress.objects.filter(execution_round=er).exists()

    _, kwargs = apply_async.call_args
    assert kwargs["args"] == [str(er.id)]

    sched.refresh_from_db()
    assert sched.last_round_id == str(er.id)
    assert sched.next_run_at > original_next
    assert sched.enabled is True


@pytest.mark.django_db
def test_schedule_options_override_defaults():
    from execution.models import ExecutionRound

    t = _make_tenant("sr-opts")
    p = _make_project(t)
    _make_schedule(t, p, options={"max_rounds": 5, "pr_mode": True})

    with mock.patch(_APPLY_ASYNC):
        dispatch_scheduled_rounds()

    er = ExecutionRound.objects.get(project=p)
    # Overridden keys win; untouched defaults remain.
    assert er.options["max_rounds"] == 5
    assert er.options["pr_mode"] is True
    assert er.options["parallel"] is True


@pytest.mark.django_db
def test_bundle_version_pin_passthrough():
    from execution.models import ExecutionRound

    t = _make_tenant("sr-bundle")
    p = _make_project(t)
    _make_schedule(t, p, bundle_version="v99-beta")

    with mock.patch(_APPLY_ASYNC):
        dispatch_scheduled_rounds()

    er = ExecutionRound.objects.get(project=p)
    assert er.bundle_version == "v99-beta"


@pytest.mark.django_db
def test_not_due_schedule_untouched():
    from execution.models import ExecutionRound

    t = _make_tenant("sr-notdue")
    p = _make_project(t)
    future = timezone.now() + timedelta(hours=1)
    sched = _make_schedule(t, p, next_run_at=future)

    with mock.patch(_APPLY_ASYNC) as apply_async:
        stats = dispatch_scheduled_rounds()

    apply_async.assert_not_called()
    assert stats["due"] == 0 and stats["fired"] == 0
    assert not ExecutionRound.objects.filter(project=p).exists()

    sched.refresh_from_db()
    assert sched.next_run_at == future


@pytest.mark.django_db
def test_disabled_schedule_ignored():
    from execution.models import ExecutionRound

    t = _make_tenant("sr-disabled")
    p = _make_project(t)
    _make_schedule(t, p, enabled=False)

    with mock.patch(_APPLY_ASYNC) as apply_async:
        stats = dispatch_scheduled_rounds()

    apply_async.assert_not_called()
    assert stats["due"] == 0
    assert not ExecutionRound.objects.filter(project=p).exists()


@pytest.mark.django_db
def test_in_flight_round_skips_but_advances():
    from execution.models import ExecutionRound

    t = _make_tenant("sr-running")
    p = _make_project(t)
    _make_round(t, p, 1, status="running")
    original_next = timezone.now() - timedelta(minutes=1)
    sched = _make_schedule(t, p, next_run_at=original_next)

    with mock.patch(_APPLY_ASYNC) as apply_async:
        stats = dispatch_scheduled_rounds()

    apply_async.assert_not_called()
    assert stats["skipped_running"] == 1 and stats["fired"] == 0
    # No new round — only the pre-existing running one.
    assert ExecutionRound.objects.filter(project=p).count() == 1

    sched.refresh_from_db()
    assert sched.next_run_at > original_next


@pytest.mark.django_db(transaction=True)
def test_failed_previous_increments_failures_then_fires():
    from execution.models import ExecutionRound

    t = _make_tenant("sr-fail1")
    p = _make_project(t)
    prev = _make_round(t, p, 1, status="failed")
    sched = _make_schedule(
        t, p, last_round_id=str(prev.id),
        consecutive_failures=0, max_consecutive_failures=3,
    )

    with mock.patch(_APPLY_ASYNC) as apply_async:
        stats = dispatch_scheduled_rounds()

    apply_async.assert_called_once()
    assert stats["fired"] == 1

    sched.refresh_from_db()
    assert sched.consecutive_failures == 1
    assert sched.enabled is True

    new_round = ExecutionRound.objects.get(project=p, round_number=2)
    assert sched.last_round_id == str(new_round.id)


@pytest.mark.django_db
def test_reaching_max_failures_pauses_without_firing():
    from execution.models import ExecutionRound

    t = _make_tenant("sr-fail2")
    p = _make_project(t)
    prev = _make_round(t, p, 1, status="failed")
    sched = _make_schedule(
        t, p, last_round_id=str(prev.id),
        consecutive_failures=2, max_consecutive_failures=3,
    )

    with mock.patch(_APPLY_ASYNC) as apply_async:
        stats = dispatch_scheduled_rounds()

    apply_async.assert_not_called()
    assert stats["paused"] == 1 and stats["fired"] == 0

    sched.refresh_from_db()
    assert sched.consecutive_failures == 3
    assert sched.enabled is False
    # No new round created — only the pre-existing failed one.
    assert ExecutionRound.objects.filter(project=p).count() == 1


@pytest.mark.django_db(transaction=True)
def test_completed_previous_resets_failure_streak():
    t = _make_tenant("sr-reset")
    p = _make_project(t)
    prev = _make_round(t, p, 1, status="completed")
    sched = _make_schedule(
        t, p, last_round_id=str(prev.id),
        consecutive_failures=2, max_consecutive_failures=3,
    )

    with mock.patch(_APPLY_ASYNC) as apply_async:
        dispatch_scheduled_rounds()

    apply_async.assert_called_once()
    sched.refresh_from_db()
    assert sched.consecutive_failures == 0
    assert sched.enabled is True


@pytest.mark.django_db
def test_insufficient_balance_skips_without_firing():
    from execution.models import ExecutionRound

    t = _make_tenant("sr-nobal")
    p = _make_project(t)
    original_next = timezone.now() - timedelta(minutes=1)
    sched = _make_schedule(t, p, next_run_at=original_next)

    with mock.patch(
        "tenants.guards.check_credits_balance",
        return_value=(False, "余额不足"),
    ), mock.patch(_APPLY_ASYNC) as apply_async:
        stats = dispatch_scheduled_rounds()

    apply_async.assert_not_called()
    assert stats["skipped_no_balance"] == 1 and stats["fired"] == 0
    assert not ExecutionRound.objects.filter(project=p).exists()

    sched.refresh_from_db()
    # Advanced but not penalized — a skipped cycle is not a failure.
    assert sched.next_run_at > original_next
    assert sched.consecutive_failures == 0
