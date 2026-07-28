# -*- coding: utf-8 -*-
"""A2A Celery Tasks — pure lifecycle management.

Celery is responsible ONLY for:
    1. Load ExecutionRound from DB
    2. Build TaskGraph + agent configs (requires Django models)
    3. Launch 1 ECS orchestrator container
    4. Poll container status until completion
    5. Read result from container
    6. Update ExecutionRound in DB

ALL execution logic (DAG execution, acceptance, multi-round retry)
lives inside the container (container_orchestrator.py).
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import time
import traceback

from celery import shared_task

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Independent relay: Redis → Centrifugo bridge (runs as its own Celery task)
# ---------------------------------------------------------------------------

@shared_task(bind=True, max_retries=0, time_limit=21600, soft_time_limit=21300)
def relay_redis_centrifugo_task(self, execution_round_id: str) -> dict:
    """Relay Redis pub/sub events to Centrifugo for a running execution.

    Runs independently from the main execute task so the worker is
    not blocked.  Stops when it receives a ``__relay_stop__`` message
    on the Redis channel, or when the ExecutionRound reaches a terminal
    state, or when the time limit is reached.

    Uses synchronous Redis pubsub (gevent-compatible) instead of asyncio.

    Args:
        execution_round_id: UUID of the execution round to relay.

    Returns:
        dict with relay stats.
    """
    return _relay_until_done_sync(execution_round_id)


def _relay_until_done_sync(execution_round_id: str) -> dict:
    """Synchronous relay (gevent-compatible). No asyncio needed."""
    redis_url = os.environ.get("REDIS_URL", "")
    if not redis_url:
        return {"relayed": 0, "reason": "no_redis"}

    try:
        from observability.centrifugo import get_centrifugo_client
    except ImportError:
        return {"relayed": 0, "reason": "no_centrifugo"}

    client = get_centrifugo_client()
    if not client:
        return {"relayed": 0, "reason": "centrifugo_disabled"}

    from observability.centrifugo import make_channel
    channel = make_channel("execution", execution_round_id)
    relayed = 0

    try:
        import redis as redis_lib
        r = redis_lib.from_url(redis_url)
        pubsub = r.pubsub()
        pubsub.subscribe(channel)
    except Exception as exc:
        logger.warning("Redis subscribe failed for relay: %s", exc)
        return {"relayed": 0, "reason": f"redis_error: {exc}"}

    logger.info("Started sync relay for %s", channel)

    # Immediately publish startup progress
    for startup_msg in [
        {"type": "execution_progress", "phase": "preparing",
         "message": "正在启动执行环境...", "progress_percent": 8},
        {"type": "agent_status", "agent_id": "system", "role": "system",
         "status": "working", "message": "容器初始化中，正在配置运行环境"},
    ]:
        try:
            startup_msg["execution_round_id"] = execution_round_id
            client.publish(channel, startup_msg)
        except Exception:
            pass

    db_check_interval = 30
    last_db_check = time.time()
    _got_first_message = False
    # Incremental LLM chunk billing state. Container publishes cumulative
    # total_cost_usd (CNY, already × markup) via phase=usage_update; we
    # deduct the delta since the last chunk to bill in real time instead
    # of waiting for the round-end settle.
    last_charged_cost = 0.0
    chunk_seq = 0

    try:
        while True:
            msg = pubsub.get_message(
                ignore_subscribe_messages=True,
                timeout=1.0,
            )
            if msg and msg["type"] == "message":
                try:
                    redis_msg = json.loads(msg["data"])
                    event_type = redis_msg.get("type", "")

                    if event_type == "__relay_stop__":
                        logger.info("Relay stop signal received for %s", channel)
                        break

                    event_data = redis_msg.get("data", {})
                    centrifugo_data = {"type": event_type, **event_data}
                    if "execution_round_id" not in centrifugo_data:
                        centrifugo_data["execution_round_id"] = execution_round_id
                    client.publish(channel, centrifugo_data)
                    relayed += 1
                    if not _got_first_message:
                        _got_first_message = True
                        logger.info("Relay got first container message for %s", channel)

                    # Real-time incremental LLM billing on usage_update.
                    if (
                        event_type == "execution_progress"
                        and event_data.get("phase") == "usage_update"
                    ):
                        try:
                            cum_cost = float(
                                event_data.get("total_cost_usd", 0) or 0
                            )
                        except (TypeError, ValueError):
                            cum_cost = 0.0
                        delta = cum_cost - last_charged_cost
                        # $0.001 threshold suppresses float jitter / micro-deducts
                        if delta > 0.001:
                            chunk_seq += 1
                            last_charged_cost = cum_cost
                            try:
                                _deduct_token_chunk_sync(
                                    execution_round_id=execution_round_id,
                                    chunk_seq=chunk_seq,
                                    delta_cost=delta,
                                    cum_tokens=int(
                                        event_data.get("total_tokens", 0) or 0
                                    ),
                                    cum_calls=int(
                                        event_data.get("total_llm_calls", 0)
                                        or 0
                                    ),
                                )
                            except Exception as _dx:
                                logger.warning(
                                    "[token_chunk] deduct failed round=%s seq=%d: %s",
                                    execution_round_id, chunk_seq, _dx,
                                )
                except Exception:
                    pass

            now = time.time()
            if now - last_db_check > db_check_interval:
                last_db_check = now

                if not _got_first_message:
                    try:
                        client.publish(channel, {
                            "type": "execution_progress",
                            "phase": "preparing",
                            "message": "正在等待容器就绪，预计还需 1-2 分钟...",
                            "progress_percent": 10,
                            "execution_round_id": execution_round_id,
                        })
                    except Exception:
                        pass

                try:
                    from execution.models import ExecutionRound
                    er_status = (
                        ExecutionRound.objects
                        .filter(id=execution_round_id)
                        .values_list("status", flat=True)
                        .first()
                    )
                    if er_status in ("completed", "failed", "cancelled"):
                        logger.info("Relay stopping: execution %s is %s", execution_round_id, er_status)
                        break
                except Exception:
                    pass
    except Exception:
        logger.exception("Relay error for %s", channel)
    finally:
        try:
            pubsub.unsubscribe()
            pubsub.close()
        except Exception:
            pass

    logger.info("Relay finished for %s: %d messages relayed", channel, relayed)
    return {"relayed": relayed, "reason": "done"}


async def _relay_until_done(execution_round_id: str) -> dict:
    """Async relay (legacy, kept for reference). Use _relay_until_done_sync instead."""
    redis_url = os.environ.get("REDIS_URL", "")
    if not redis_url:
        return {"relayed": 0, "reason": "no_redis"}

    try:
        from observability.centrifugo import get_centrifugo_client
    except ImportError:
        return {"relayed": 0, "reason": "no_centrifugo"}

    client = get_centrifugo_client()
    if not client:
        return {"relayed": 0, "reason": "centrifugo_disabled"}

    from observability.centrifugo import make_channel
    channel = make_channel("execution", execution_round_id)
    relayed = 0

    try:
        import redis as redis_lib

        r = redis_lib.from_url(redis_url)
        pubsub = r.pubsub()
        pubsub.subscribe(channel)
    except Exception as exc:
        logger.warning("Redis subscribe failed for relay: %s", exc)
        return {"relayed": 0, "reason": f"redis_error: {exc}"}

    logger.info("Started independent relay for %s", channel)

    # Immediately publish startup progress so frontend isn't stuck on "等待中"
    for startup_msg in [
        {"type": "execution_progress", "phase": "preparing",
         "message": "正在启动执行环境...", "progress_percent": 8},
        {"type": "agent_status", "agent_id": "system", "role": "system",
         "status": "working", "message": "容器初始化中，正在配置运行环境"},
    ]:
        try:
            startup_msg["execution_round_id"] = execution_round_id
            client.publish(channel, startup_msg)
        except Exception:
            pass

    db_check_interval = 30  # seconds
    last_db_check = time.time()
    # Track if we've received any real message from the container
    _got_first_message = False

    try:
        while True:
            msg = await asyncio.to_thread(
                pubsub.get_message,
                ignore_subscribe_messages=True,
                timeout=1.0,
            )
            if msg and msg["type"] == "message":
                try:
                    redis_msg = json.loads(msg["data"])
                    event_type = redis_msg.get("type", "")

                    # Stop signal from webhook handler
                    if event_type == "__relay_stop__":
                        logger.info("Relay stop signal received for %s", channel)
                        break

                    event_data = redis_msg.get("data", {})
                    centrifugo_data = {"type": event_type, **event_data}
                    if "execution_round_id" not in centrifugo_data:
                        centrifugo_data["execution_round_id"] = (
                            execution_round_id
                        )
                    client.publish(channel, centrifugo_data)
                    relayed += 1
                    if not _got_first_message:
                        _got_first_message = True
                        logger.info(
                            "Relay got first container message for %s",
                            channel,
                        )
                except Exception:
                    pass

            # Periodically check if execution is done (safety net)
            now = time.time()
            if now - last_db_check > db_check_interval:
                last_db_check = now

                # If no container message yet, push a "still preparing" update
                if not _got_first_message:
                    try:
                        client.publish(channel, {
                            "type": "execution_progress",
                            "phase": "preparing",
                            "message": "正在等待容器就绪，预计还需 1-2 分钟...",
                            "progress_percent": 10,
                            "execution_round_id": execution_round_id,
                        })
                    except Exception:
                        pass

                try:
                    from execution.models import ExecutionRound
                    er_status = (
                        ExecutionRound.objects
                        .filter(id=execution_round_id)
                        .values_list("status", flat=True)
                        .first()
                    )
                    if er_status in ("completed", "failed", "cancelled"):
                        logger.info(
                            "Relay stopping: execution %s is %s",
                            execution_round_id, er_status,
                        )
                        break
                except Exception:
                    pass
    except asyncio.CancelledError:
        pass
    finally:
        try:
            pubsub.unsubscribe()
            pubsub.close()
            r.close()
        except Exception:
            pass
        logger.info(
            "Relay stopped for %s (relayed %d events)", channel, relayed,
        )

    return {"relayed": relayed, "reason": "stopped"}


# ---------------------------------------------------------------------------
# Safety net: periodic check for orphaned executions
# ---------------------------------------------------------------------------

@shared_task(time_limit=120, soft_time_limit=100)
def check_stale_executions() -> dict:
    """Find executions stuck in 'running' and resolve them.

    Handles the case where a container crashes without sending the
    completion callback.  Checks ECI/ECS container status and reads
    the result from cloud storage if available.

    Should be called periodically via Celery Beat (every 5 minutes).

    Returns:
        dict with counts of resolved executions.
    """
    from datetime import timedelta

    from django.utils import timezone

    from execution.models import ExecutionRound
    from .sse_bridge import SSEBridge

    # Only check executions running for more than 10 minutes without
    # a callback — gives containers time to finish normally.
    cutoff = timezone.now() - timedelta(minutes=10)
    stale_rounds = ExecutionRound.objects.filter(
        status="running",
        started_at__lt=cutoff,
    ).select_related("project")

    resolved = 0
    for execution_round in stale_rounds:
        ecs_context = execution_round.ecs_context or {}

        # Skip if callback was already received
        if ecs_context.get("callback_received"):
            continue

        # Skip if no container info
        container_id = ecs_context.get(
            "container_group_id", ecs_context.get("task_arn", ""),
        )
        if not container_id:
            continue

        architecture = ecs_context.get("architecture", "")
        container_done = False

        # Check container status
        try:
            if "eci" in architecture:
                container_done = _check_eci_container_done(container_id)
            elif architecture:
                container_done = _check_ecs_container_done(container_id)
        except Exception as exc:
            logger.debug(
                "Container status check failed for %s: %s",
                container_id, exc,
            )
            continue

        if not container_done:
            continue

        # Container is done but no callback received — handle it
        logger.warning(
            "[StaleExecution] Container %s finished without callback, "
            "resolving execution %s",
            container_id, execution_round.id,
        )

        execution_round_id = str(execution_round.id)
        tenant_id = str(execution_round.tenant_id or "")
        project_id = str(execution_round.project_id)

        result = _read_container_result_cloud(
            tenant_id, project_id, execution_round_id,
        )

        try:
            update_applied = _update_execution_round(
                execution_round,
                result,
            )
            if not update_applied:
                continue
        except Exception as exc:
            logger.error(
                "[StaleExecution] Failed to update round %s: %s",
                execution_round_id, exc,
            )
            if not execution_round.fail(str(exc)[:500]):
                continue

        # Send SSE
        sse = SSEBridge(
            execution_round_id=execution_round_id,
            tenant_id=tenant_id,
            project_id=project_id,
        )
        sse.on_progress(
            phase="completed",
            progress_percent=100,
            message=execution_round.summary or "Execution completed",
        )
        if result.get("success"):
            sse.on_delivery_ready(
                execution_round_id=execution_round_id,
                project_id=project_id,
            )

        # Signal relay to stop
        try:
            import redis as redis_lib
            redis_url = os.environ.get("REDIS_URL", "")
            if redis_url:
                r_conn = redis_lib.from_url(redis_url)
                from observability.centrifugo import make_channel
                r_conn.publish(
                    make_channel("execution", execution_round_id),
                    json.dumps({"type": "__relay_stop__"}),
                )
                r_conn.close()
        except Exception:
            pass

        resolved += 1

    if resolved:
        logger.info("[StaleExecution] Resolved %d stale executions", resolved)

    # ── Orphan sweep (P3-10) ──────────────────────────────────
    # A round older than 3h with status=running that the main loop
    # above did not handle is almost certainly a celery-task orphan:
    # worker got SIGKILL'd mid-poll, ECI may or may not still be
    # alive, DB will never be updated by the dead task. Try one
    # final OSS read; otherwise mark failed so the project isn't
    # stuck in 'running' forever.
    orphan_cutoff = timezone.now() - timedelta(hours=3)
    orphan_rounds = ExecutionRound.objects.filter(
        status="running",
        updated_at__lt=orphan_cutoff,
    ).exclude(
        id__in=[r.id for r in stale_rounds],
    ).select_related("project")

    orphaned = 0
    for execution_round in orphan_rounds:
        execution_round_id = str(execution_round.id)
        tenant_id = str(execution_round.tenant_id or "")
        project_id = str(execution_round.project_id)

        logger.warning(
            "[OrphanSweep] Round %s running >3h with stale updated_at "
            "(%s); attempting OSS recovery",
            execution_round_id, execution_round.updated_at.isoformat(),
        )

        # Try one last OSS read in case the container finished but
        # celery task death prevented the DB update.
        result: dict = {}
        try:
            result = _read_container_result_cloud(
                tenant_id, project_id, execution_round_id,
            ) or {}
        except Exception as exc:
            logger.debug(
                "[OrphanSweep] OSS read failed for %s: %s",
                execution_round_id, exc,
            )

        if result:
            logger.info(
                "[OrphanSweep] Recovered round %s from OSS result",
                execution_round_id,
            )
            try:
                update_applied = _update_execution_round(
                    execution_round,
                    result,
                )
                if not update_applied:
                    continue
            except Exception as exc:
                logger.error(
                    "[OrphanSweep] Update failed for %s: %s",
                    execution_round_id, exc,
                )
                if not execution_round.fail(
                    f"Orphan recovery failed: {exc}"[:500],
                ):
                    continue
        else:
            logger.warning(
                "[OrphanSweep] No OSS result for %s — marking failed "
                "(celery task orphaned)",
                execution_round_id,
            )
            error_message = (
                "Celery task orphaned: round ran >3h with no updates "
                "and no OSS final_result.json. Worker likely killed "
                "mid-poll (SIGKILL during systemd restart)."
            )
            if not execution_round.fail(error_message):
                continue

        orphaned += 1

    if orphaned:
        logger.info(
            "[OrphanSweep] Resolved %d orphaned rounds", orphaned,
        )

    # ── Waiting-round overdraft sweep ──────────────────────────────
    # Billing itself lives in ONE place — bill_running_ecs_containers
    # (+ the terminal settlement in the orchestrator callback), which
    # covers running and waiting_user with the same rate and the same
    # ecs_last_billed_at checkpoint. Waiting has NO wall-clock limit
    # (product decision 2026-07-27): this sweep only enforces the
    # overdraft termination for WAITING rounds — in two phases, so the
    # round's in-flight work is preserved:
    #   Phase 1: publish user_gate_abort; the container's user-gate
    #     watcher rescue-uploads the delivery repos tarball and
    #     persists continuation_s3_key (SaveContinuationKeyView).
    #   Phase 2 (a later sweep): fail the round once the rescue key
    #     landed, or after a 15-min grace window either way.
    # Continuation accepts failed rounds that carry a tarball, so a
    # top-up + 继续迭代 resumes from this round's actual state. A
    # RUNNING round is never killed mid-flight — the launch-time
    # balance gate blocks the next round instead.
    from django.db import transaction as _txn
    from django.utils.dateparse import parse_datetime

    now_ts = timezone.now()
    gate_timed_out = 0  # kept in the result dict: counts overdraft fails
    for execution_round in ExecutionRound.objects.filter(
        status="waiting_user",
    ).select_related("project", "tenant"):
        tenant = execution_round.tenant
        if tenant is None:
            continue
        ctx = dict(execution_round.ecs_context or {})
        tenant.refresh_from_db(fields=["credits_balance"])
        if tenant.credits_balance < 0:
            abort_at_raw = ctx.get("overdraft_abort_at")
            if not abort_at_raw:
                logger.warning(
                    "[UserGateSweep] Round %s overdrawn (%s credits) — "
                    "requesting container rescue upload before failing",
                    execution_round.id, tenant.credits_balance,
                )
                try:
                    from observability.pubsub import publish_event
                    publish_event(
                        tenant_id=str(tenant.id),
                        event_type="user_gate_abort",
                        data={"reason": "overdraft"},
                        project_id=str(execution_round.project_id),
                        execution_round_id=str(execution_round.id),
                    )
                except Exception:
                    logger.exception(
                        "[UserGateSweep] abort publish failed for %s",
                        execution_round.id,
                    )
                with _txn.atomic():
                    fresh = (
                        ExecutionRound.objects
                        .select_for_update()
                        .get(id=execution_round.id)
                    )
                    ctx = dict(fresh.ecs_context or {})
                    ctx["overdraft_abort_at"] = now_ts.isoformat()
                    ExecutionRound.objects.filter(
                        id=execution_round.id,
                    ).update(ecs_context=ctx)
                continue

            rescued = bool(ctx.get("continuation_s3_key"))
            abort_at = parse_datetime(abort_at_raw)
            grace_expired = (
                abort_at is None
                or abort_at < now_ts - timedelta(minutes=15)
            )
            if not rescued and not grace_expired:
                continue  # rescue still in flight — check again next sweep
            logger.warning(
                "[UserGateSweep] Round %s overdrawn — failing out "
                "(rescued=%s)", execution_round.id, rescued,
            )
            execution_round.fail(
                "等待确认期间余额已透支,本轮终止。进行中的工作已保存,"
                "充值后可通过继续迭代恢复。"
                if rescued else
                "等待确认期间余额已透支,本轮终止。充值后可通过继续迭代"
                "恢复项目(将从上一个完成轮继续)。"
            )
            # Terminal settlement: bill the final sub-5-min slice the
            # periodic task will never see (the round just left its
            # status filter). completed_at is set by fail() above.
            try:
                _deduct_ecs_cost(execution_round)
            except Exception:
                logger.exception(
                    "[UserGateSweep] terminal ECS settlement failed "
                    "for %s", execution_round.id,
                )
            gate_timed_out += 1

    if gate_timed_out:
        logger.info(
            "[UserGateSweep] Failed %d overdrawn waiting_user rounds",
            gate_timed_out,
        )

    return {
        "resolved": resolved,
        "checked": len(stale_rounds),
        "orphaned": orphaned,
        "gate_timed_out": gate_timed_out,
    }


def _check_eci_container_done(container_group_id: str) -> bool:
    """Check if an ECI container has reached a terminal state."""
    from alibabacloud_eci20180808.models import (
        DescribeContainerGroupsRequest,
    )
    from .eci_launcher import ECIAgentLauncher

    launcher = ECIAgentLauncher()
    request = DescribeContainerGroupsRequest(
        region_id=launcher.region,
        container_group_ids=json.dumps([container_group_id]),
    )
    desc = launcher.eci.describe_container_groups(request)
    groups = desc.body.container_groups or []
    if not groups:
        return True  # Container not found = already cleaned up
    return groups[0].status in ("Succeeded", "Failed")


def _check_ecs_container_done(task_arn: str) -> bool:
    """Check if an ECS task has reached a terminal state."""
    try:
        from .ecs_launcher import ECSAgentLauncher
        launcher = ECSAgentLauncher()
        status = launcher.get_task_status(task_arn)
        return status in ("STOPPED", "DEPROVISIONING", None)
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Main execution task
# ---------------------------------------------------------------------------

@shared_task(
    bind=True,
    max_retries=1,
    time_limit=300,
    soft_time_limit=270,
    acks_late=True,
    reject_on_worker_lost=True,
)
def execute_project_a2a(self, execution_round_id: str) -> dict:
    """Main A2A execution task — lifecycle management only.

    Args:
        execution_round_id: UUID of the ExecutionRound to execute.

    Returns:
        dict with execution summary.
    """
    # Use gevent-safe asyncio execution when running under gevent pool.
    # Plain asyncio.new_event_loop() silently fails in gevent workers
    # because gevent patches the threading/socket layer but not asyncio.
    try:
        import gevent  # noqa: F401
        # Running under gevent — use gevent's own hub
        from gevent.event import AsyncResult as _GResult

        gr = _GResult()

        def _run():
            loop = asyncio.new_event_loop()
            try:
                result = loop.run_until_complete(
                    _execute_a2a_async(execution_round_id, self)
                )
                gr.set(result)
            except Exception as exc:
                gr.set_exception(exc)
            finally:
                loop.close()

        import threading
        t = threading.Thread(target=_run, daemon=True)
        t.start()
        return gr.get(timeout=290)
    except ImportError:
        # Not running under gevent — use asyncio directly.
        # IMPORTANT: Do NOT call asyncio.set_event_loop() — it pollutes
        # the process-global state.  In prefork workers the same process
        # handles multiple tasks; a closed global loop causes subsequent
        # tasks (and Celery's own Redis I/O) to silently fail, making
        # the worker appear alive but unable to consume new messages.
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(
                _execute_a2a_async(execution_round_id, self)
            )
        finally:
            loop.close()


async def _execute_a2a_async(
    execution_round_id: str, celery_task
) -> dict:
    """Async implementation: plan → launch → wait → update."""
    from django.utils import timezone

    from execution.models import ExecutionRound

    from .sse_bridge import SSEBridge

    # ── 1. Load ────────────────────────────────────────────
    try:
        execution_round = ExecutionRound.objects.select_related(
            "project"
        ).get(id=execution_round_id)
    except ExecutionRound.DoesNotExist:
        logger.error("ExecutionRound %s not found", execution_round_id)
        return {"success": False, "error": "ExecutionRound not found"}

    project = execution_round.project
    tenant_id = str(execution_round.tenant_id)
    project_id = str(project.id)

    # Reset requirements back to active so the container API can fetch
    # them (it filters by status='active').  Do NOT reset 'cancelled' —
    # those were deliberately removed by the user.
    #
    # Continuation rounds keep already-passed requirements as 'passed':
    # their code is restored from the previous round's tarball, so
    # re-activating them made every incremental round re-execute the
    # whole backlog. Project 800 round 5 proved the cost — one new
    # requirement ("change the banner copy") drowned among 18 restored
    # ones, the planner burned its budget on regression work and the
    # actual ask was never implemented. Regression protection does not
    # depend on this reset: it runs off _passed_reqs_snapshot in
    # plan-critique plus the restored acceptance map.
    if project.main_conversation_id:
        from api.models import Requirement
        reset_count = _reset_requirements_for_round(
            project, Requirement, ExecutionRound,
        )
        if reset_count:
            logger.info(
                "Reset %d requirements to active for conv %s",
                reset_count, project.main_conversation_id,
            )

    execution_round.status = "running"
    execution_round.started_at = timezone.now()
    execution_round.execution_phase = "planning"
    execution_round.celery_task_id = celery_task.request.id or ""
    execution_round.save(
        update_fields=[
            "status", "started_at", "execution_phase", "celery_task_id"
        ]
    )

    # Update project status to in_progress + working phase
    project.status = "in_progress"
    project.phase = "working"
    project.latest_execution_round_id = str(execution_round.id)
    project.save(update_fields=["status", "phase", "latest_execution_round_id"])

    # Flip every TeamMember from Await → Working so the RoundTable sidebar
    # shows active state instead of staying gray. Final status is restored
    # in _update_execution_round when the container callback fires.
    try:
        from api.models import TeamMember as _TM
        _TM.objects.filter(
            project_id=project.id,
            status=_TM.MemberStatus.AWAIT,
        ).update(status=_TM.MemberStatus.WORKING)
    except Exception as _exc:
        logger.debug("[round-start] TeamMember status flip failed: %s", _exc)

    sse = SSEBridge(
        execution_round_id=execution_round_id,
        tenant_id=tenant_id,
        project_id=project_id,
    )

    try:
        # ── 2. Build container config ────────────────────
        options = execution_round.options or {}
        use_in_container_planning = options.get(
            "in_container_planning", True
        )

        if use_in_container_planning:
            # New mode: container does its own AA analysis via API
            sse.on_progress(
                phase="planning",
                message="Preparing container (in-container planning)...",
            )

            from django.conf import settings as django_settings

            backend_api_url = os.environ.get(
                "BACKEND_API_URL",
                getattr(django_settings, "BACKEND_PUBLIC_URL", "https://mainapi.yisuitec.com"),
            )
            backend_auth_token = _generate_internal_token(
                execution_round_id, tenant_id
            )

            conversation_id = (
                str(project.main_conversation_id)
                if project.main_conversation_id else ""
            )

            container_config = {
                "execution_round_id": execution_round_id,
                "tenant_id": tenant_id,
                "project_id": project_id,
                "conversation_id": conversation_id,
                "requirement": execution_round.requirement_text or "",
                "backend_api_url": backend_api_url,
                "backend_auth_token": backend_auth_token,
                "llm_config": _get_llm_config(project),
                "acceptance_llm_config": _get_acceptance_llm_config(),
                "consensus_model": os.environ.get(
                    "CONSENSUS_MODEL",
                    os.environ.get("SANDBOX_CLAUDE_CODE_MODEL", ""),
                ),
                # team_members needed by multi-container builder
                # to determine agent sidecar count and roles.
                "team_members": _collect_team_members(project),
                # v126 T11 rollback kill-switch, per-round reachable
                # (the container reads config["disable_plan_critique"]).
                "disable_plan_critique": bool(
                    options.get("disable_plan_critique", False)
                ),
            }
        else:
            # Legacy mode: Celery builds the graph
            sse.on_progress(
                phase="planning", message="Building task graph...",
            )

            graph_data, agent_configs = await _build_graph_and_configs(
                project, execution_round
            )

            total_nodes = len(graph_data.get("nodes", []))
            sse.on_progress(
                phase="planning",
                message=(
                    f"Task graph built: {total_nodes} task(s), "
                    f"{len(agent_configs)} agent(s)"
                ),
                total_tasks=total_nodes,
            )

            llm_config = _get_llm_config(project)

            conversation_id = (
                str(project.main_conversation_id)
                if project.main_conversation_id else ""
            )

            container_config = {
                "graph_data": graph_data,
                "agent_configs": agent_configs,
                "llm_config": llm_config,
                "acceptance_llm_config": _get_acceptance_llm_config(),
                "consensus_model": os.environ.get(
                    "CONSENSUS_MODEL",
                    os.environ.get("SANDBOX_CLAUDE_CODE_MODEL", ""),
                ),
                "execution_round_id": execution_round_id,
                "tenant_id": tenant_id,
                "project_id": project_id,
                "conversation_id": conversation_id,
                "requirement": execution_round.requirement_text or "",
                "max_rounds": options.get("max_rounds", 99),
                "skip_acceptance": options.get("skip_validation", False),
                "project_files": _collect_project_files(project),
                "design_sessions": _collect_design_sessions(project),
                "artifact_type": (
                    getattr(project, "artifact_type", "") or ""
                ),
                "deployment_topology": (
                    getattr(project, "deployment_topology", "") or ""
                ),
                "deliverables": (
                    getattr(project, "deliverables", []) or []
                ),
                "team_members": _collect_team_members(project),
                "requirements_data": _collect_requirements_data(project),
            }

            execution_round.task_graph_state = graph_data

        # ── 3a-cont (P0). Cross-round continuation ────────────
        # If the project already has a completed delivery, inject the
        # continuation payload so the container restores it and enters
        # incremental mode instead of rebuilding from scratch.
        try:
            from orchestration._continuation import (
                build_continuation_payload,
            )

            _continuation = build_continuation_payload(project_id)
        except Exception:
            logger.exception(
                "continuation payload build failed — greenfield round"
            )
            _continuation = None
        if _continuation:
            # Offload the (potentially huge) payload to OSS — a fat
            # config blows the ECI create request past the gateway URI
            # limit (HTTP 414 with 240-artifact payloads).
            from orchestration._continuation import (
                offload_continuation_payload,
            )

            container_config["continuation"] = offload_continuation_payload(
                _continuation, execution_round_id,
            )
            logger.info(
                "Continuation enabled from round %s (round_number=%s)",
                _continuation.get("source_round_id"),
                _continuation.get("source_round_number"),
            )

        # ── 3b. Auto-split requirements into departments ──────
        # Runs LLM domain analysis and persists Department records.
        # On failure, falls back to flat execution (no departments).
        try:
            requirements_data = container_config.get(
                "requirements_data", _collect_requirements_data(project),
            )
            team_members_data = container_config.get(
                "team_members", [],
            )
            if requirements_data and team_members_data:
                from orchestration.domain_splitter import (
                    split_into_departments,
                    persist_departments,
                )

                import anthropic

                llm_cfg = container_config.get("llm_config", {})
                _split_client = anthropic.AsyncAnthropic(
                    api_key=llm_cfg.get("anthropic_api_key", ""),
                    base_url=llm_cfg.get("anthropic_base_url", ""),
                )
                # llm_cfg["model"] (project-level override) wins over the
                # process-wide CONSENSUS_MODEL env var. Otherwise a
                # per-project switch (e.g. P323 -> vapeur sonnet-4-6) sends
                # the env's qwen3.5-plus model id to the project's endpoint
                # and gets 403 permission_error from providers that don't
                # know that model id.
                _split_model = (
                    llm_cfg.get("model")
                    or container_config.get("consensus_model", "")
                )
                if _split_client and _split_model:
                    split_result = await split_into_departments(
                        requirements_data,
                        team_members_data,
                        llm_client=_split_client,
                        model=_split_model,
                    )
                    persist_departments(project, split_result)
                    container_config["departments"] = _build_dept_config(
                        split_result,
                    )
                    logger.info(
                        "Auto-split: %d departments for project %s",
                        len(split_result["departments"]),
                        project_id,
                    )
        except Exception:
            logger.warning(
                "Auto-split failed, falling back to flat execution",
                exc_info=True,
            )

        execution_round.execution_phase = "launching"
        execution_round.save(
            update_fields=["execution_phase"]
            + (["task_graph_state"] if not use_in_container_planning else [])
        )

        # 把 round_number 塞进 container_config,_launch_orchestrator_eci
        # 用它给 skill_invocation token 绑 (project_id, round_seq, agent_id)。
        # 两个 container_config 分支(in-container-planning / legacy)都不包含
        # round_number,这里统一补一刀。
        container_config["round_number"] = int(
            getattr(execution_round, "round_number", 0) or 0
        )

        # ── 4. Launch container ─────────────────────────────
        # Container calls back via webhook when done — no polling needed.
        cloud_provider = os.environ.get("CLOUD_PROVIDER", "aws")

        if cloud_provider == "aws":
            sse.on_progress(
                phase="launching",
                message="Starting orchestrator container...",
            )

            from .ecs_launcher import ECSAgentLauncher

            launcher = ECSAgentLauncher()
            container = await _launch_orchestrator_container(
                launcher, container_config, execution_round_id, tenant_id
            )

            if not container:
                raise RuntimeError("Failed to launch orchestrator container")

            execution_round.ecs_context = {
                "task_arn": container.task_arn,
                "container_group_id": container.task_arn,
                "architecture": "a2a-single-container",
                "total_vcpu": getattr(container, "total_vcpu", 4.0) or 4.0,
                "total_memory_gb": (
                    getattr(container, "total_memory_gb", 16.0) or 16.0
                ),
            }
        else:
            # Aliyun: launch orchestrator via ECI
            sse.on_progress(
                phase="launching",
                message="Starting orchestrator container (ECI)...",
            )

            container = await _launch_orchestrator_eci(
                container_config, execution_round_id, tenant_id
            )

            if not container:
                raise RuntimeError("Failed to launch ECI orchestrator container")

            execution_round.ecs_context = {
                "task_arn": container.container_group_id,
                "container_group_id": container.container_group_id,
                "architecture": container.architecture,
                "total_vcpu": container.total_vcpu,
                "total_memory_gb": container.total_memory_gb,
            }

        # ── 5. Save state and return ─────────────────────────
        # Container will callback via /orchestrator-callback/ when done.
        # 此处只表示"ECI 容器已起、orchestrator 即将接管",不代表已经进入业务执行。
        # 真正的 phase="executing" 由容器内 container_orchestrator 在共识结束、
        # 任务图开始执行时推送。前端 EXECUTION_PHASES 把 "executing" 当作"切办公室"
        # 的信号 —— 若此处直接推 executing,用户刚进会议室就被弹走,看不到圆桌共识。
        execution_round.execution_phase = "ecs_started"
        execution_round.save(
            update_fields=["ecs_context", "execution_phase"]
            + (["task_graph_state"] if not use_in_container_planning
               and hasattr(execution_round, '_task_graph_dirty') else [])
        )

        try:
            from execution.models import ExecutionProgress
            ExecutionProgress.objects.filter(
                execution_round=execution_round,
            ).update(current_phase="ecs_started", progress_percent=5)
        except Exception:
            pass

        # Start Redis→Centrifugo relay as independent Celery task
        relay_redis_centrifugo_task.delay(execution_round_id)

        sse.on_progress(
            phase="ecs_started",
            message="Container launched, agents working...",
            progress_percent=5,
        )

        logger.info(
            "Container launched for %s, returning immediately "
            "(callback will handle completion)",
            execution_round_id,
        )

        return {
            "success": True,
            "summary": "Container launched, awaiting callback",
            "launched": True,
        }

    except Exception as exc:
        logger.exception("A2A execution failed: %s", execution_round_id)
        execution_round.status = "failed"
        execution_round.error_message = (
            f"{type(exc).__name__}: {str(exc)[:500]}"
        )
        execution_round.execution_phase = "failed"
        execution_round.completed_at = timezone.now()
        execution_round.save()

        sse.on_progress(
            phase="failed",
            message=f"Execution failed: {str(exc)[:200]}",
        )

        return {
            "success": False,
            "error": str(exc),
            "traceback": traceback.format_exc()[:2000],
        }


# ---------------------------------------------------------------------------
# Container lifecycle
# ---------------------------------------------------------------------------


def _get_acr_temp_token() -> dict | None:
    """Get temporary ACR credentials for ECI image pulling."""
    instance_id = os.environ.get("ACR_INSTANCE_ID", "")
    if not instance_id:
        return None
    try:
        from alibabacloud_cr20181201.client import Client
        from alibabacloud_tea_openapi.models import Config

        config = Config(
            access_key_id=os.getenv("ALIBABA_CLOUD_ACCESS_KEY_ID", ""),
            access_key_secret=os.getenv("ALIBABA_CLOUD_ACCESS_KEY_SECRET", ""),
            region_id=os.environ.get("ECI_REGION", "cn-hangzhou"),
        )
        client = Client(config)
        from alibabacloud_cr20181201.models import (
            GetAuthorizationTokenRequest,
        )
        request = GetAuthorizationTokenRequest(instance_id=instance_id)
        response = client.get_authorization_token(request)
        return {
            "username": response.body.temp_username,
            "password": response.body.authorization_token,
        }
    except Exception as e:
        logger.warning("ACR token fetch failed: %s", e)
        return None


def _build_persona_env_pairs(
    agent_personas: list[tuple[str, str]],
) -> dict[str, dict[str, str]]:
    """Resolve per-agent persona env vars for ECI sidecar containers.

    Each ``(agent_runtime_id, persona_id)`` tuple becomes a mapping of
    two env entries the sidecar's ``start.sh`` reads:

        AGENT_PERSONA_ID   — kept verbatim (used by claude_runner to gate
                             the ``--agent active-persona`` CLI flag).
        AGENT_PERSONA_BODY — markdown body resolved via
                             :func:`orchestration.persona_registry.resolve_persona`,
                             written to ``~/.claude/agents/active-persona.md``.

    Unknown persona_ids (not in PersonaProfile + not in legacy dict)
    resolve to an empty body — the sidecar then skips writing the file
    and Claude falls back to its default system prompt.

    Args:
        agent_personas (`list[tuple[str, str]]`):
            ``(agent_runtime_id, persona_id)`` pairs. ``runtime_id`` is
            the unique ``AGENT_ID`` env value (e.g. ``Agent-12-1-abc123``).

    Returns:
        `dict[str, dict[str, str]]`:
            ``{runtime_id: {AGENT_PERSONA_ID: <id>, AGENT_PERSONA_BODY: <body>}}``.
            Caller merges each per-agent dict into that agent's container env.
    """
    from orchestration.persona_registry import resolve_persona

    out: dict[str, dict[str, str]] = {}
    for runtime_id, persona_id in agent_personas:
        body = resolve_persona(persona_id) if persona_id else ''
        out[runtime_id] = {
            'AGENT_PERSONA_ID': persona_id or '',
            'AGENT_PERSONA_BODY': body,
        }
    return out


async def _launch_orchestrator_eci(
    config: dict, execution_round_id: str, tenant_id: str,
):
    """Launch orchestrator as an Aliyun ECI ContainerGroup.

    Mirrors ``_launch_orchestrator_container`` but uses ECI instead of ECS.
    Config is passed via base64 env var (or OSS for large payloads).
    """
    from .eci_launcher import ECIAgentLauncher, AgentInstance

    launcher = ECIAgentLauncher()

    # Mint per-agent skill-invocation tokens on the host. The ECI
    # container has no Django (and must not — see feedback_no_specialization),
    # so it cannot call ``api._skill_invocation_auth.mint_token`` which
    # signs with Django ``SECRET_KEY``. Pre-sign here and ship the
    # ``{agent_id: token}`` dict in the orchestrator config; the in-
    # container Stop-hook bootstrap (container_orchestrator.py T7') reads
    # the dict and writes ``skill_invocation_meta.json`` per agent.
    # Without this, every round logged
    # ``ModuleNotFoundError: No module named 'django'`` and Stop hook
    # callbacks were disabled — DB ``total_tokens``/``cost_usd`` stayed at
    # 0 (SSE usage was still pushed but never persisted).
    try:
        from api._skill_invocation_auth import mint_token as _mint_sit
        _team_members = config.get("team_members") or []
        _agent_configs_for_sit = config.get("agent_configs") or [
            {"agent_id": _tm.get("agent_id")} for _tm in _team_members
        ]
        _round_seq = int(
            config.get("round_number")
            or config.get("round_seq")
            or 0
        )
        _project_id_for_sit = str(config.get("project_id") or "")
        _sit_tokens: dict[str, str] = {}
        for _cfg in _agent_configs_for_sit:
            _aid = (_cfg or {}).get("agent_id") or ""
            if not _aid or _aid in _sit_tokens:
                continue
            try:
                _sit_tokens[_aid] = _mint_sit(
                    project_id=_project_id_for_sit,
                    round_seq=_round_seq,
                    agent_id=_aid,
                    ttl_seconds=7200,
                )
            except Exception:
                logger.exception(
                    "[SIT] mint failed for agent_id=%s", _aid
                )
        config["skill_invocation_tokens"] = _sit_tokens
        config["skill_invocation_url"] = (
            (config.get("backend_api_url") or "https://mainapi.yisuitec.com")
            .rstrip("/")
            + "/api/v1/skill-invocations/"
        )
        logger.info(
            "[SIT] minted %d token(s) for round=%s",
            len(_sit_tokens), execution_round_id,
        )
    except Exception:
        logger.exception("[SIT] failed to prepare skill-invocation tokens")
        config.setdefault("skill_invocation_tokens", {})
        config.setdefault("skill_invocation_url", "")

    config_json = json.dumps(config, default=str)
    config_b64 = base64.b64encode(config_json.encode("utf-8")).decode("ascii")

    redis_url = os.environ.get("REDIS_URL", "")
    centrifugo_url = os.environ.get("CENTRIFUGO_URL", "")
    centrifugo_key = os.environ.get("CENTRIFUGO_API_KEY", "")

    # Channel prefix MUST be passed to the ECI container so that
    # ``observability.centrifugo.make_channel`` produces the same channel
    # names on both ends — orchestrator publishes to
    # ``staging.execution:<id>`` and the backend relay subscribes the
    # same channel. Without this, the orchestrator falls back to an
    # empty prefix (Django settings cannot be loaded inside the ECI
    # container), publishes to ``execution:<id>``, and the relay never
    # receives anything.
    from django.conf import settings as _dj_settings
    centrifugo_channel_prefix = getattr(
        _dj_settings, "CENTRIFUGO_CHANNEL_PREFIX", "",
    )

    cloud_provider = os.environ.get("CLOUD_PROVIDER", "aws")

    env_pairs: list[tuple[str, str]] = [
        ("CLOUD_PROVIDER", cloud_provider),
        ("REDIS_URL", redis_url),
        ("EXECUTION_ROUND_ID", execution_round_id),
        ("TENANT_ID", tenant_id),
        ("ORCHESTRATOR_CONFIG_B64", config_b64),
        ("CENTRIFUGO_URL", centrifugo_url),
        ("CENTRIFUGO_API_KEY", centrifugo_key),
        ("CENTRIFUGO_CHANNEL_PREFIX", centrifugo_channel_prefix),
        # AGENT_LLM_* — required by orchestration/_coupling_estimator
        # inside the ECI container (used by trigger_skill_creation,
        # critic-in-sidecar, etc.). Without these the orchestrator
        # silently degrades: skill creation crashes -> _approved_skills
        # stays empty -> agents launch as bare shells with no skill
        # mount, and stage-2's "skills-on-demand" never engages.
        ("AGENT_LLM_PROVIDER", os.environ.get("AGENT_LLM_PROVIDER", "")),
        ("AGENT_LLM_API_KEY", os.environ.get("AGENT_LLM_API_KEY", "")),
        ("AGENT_LLM_BASE_URL", os.environ.get("AGENT_LLM_BASE_URL", "")),
        ("AGENT_LLM_MODEL", os.environ.get("AGENT_LLM_MODEL", "")),
        # SKILLS_CREATOR_LLM_* — optional override for skill creation +
        # post-eval. GLM-4.7 (the typical AGENT_LLM_MODEL) mangles tool
        # input serialization, so staging pins this to qwen3.5-plus on
        # dashscope which has clean native tool-use. Leave unset to fall
        # back to AGENT_LLM_*.
        (
            "SKILLS_CREATOR_LLM_PROVIDER",
            os.environ.get("SKILLS_CREATOR_LLM_PROVIDER", ""),
        ),
        (
            "SKILLS_CREATOR_LLM_API_KEY",
            os.environ.get("SKILLS_CREATOR_LLM_API_KEY", ""),
        ),
        (
            "SKILLS_CREATOR_LLM_BASE_URL",
            os.environ.get("SKILLS_CREATOR_LLM_BASE_URL", ""),
        ),
        (
            "SKILLS_CREATOR_LLM_MODEL",
            os.environ.get("SKILLS_CREATOR_LLM_MODEL", ""),
        ),
        ("METASO_API_KEY", os.environ.get("METASO_API_KEY", "")),
        ("SMITHERY_API_KEY", os.environ.get("SMITHERY_API_KEY", "")),
        ("KEEP_ALIVE", os.environ.get("KEEP_ALIVE", "")),
    ]

    # Hot-code bundle: overlay code at container start (skip image rebuild).
    # Resolved via DB-backed BundleRelease registry so fire-and-forget tests
    # can pin beta bundles per-round without touching systemd env files.
    # Falls back to legacy CODE_BUNDLE_URL env var / dotenv if DB empty.
    from .bundle_resolver import resolve_bundle_url
    code_bundle_url = resolve_bundle_url(execution_round_id)
    if not code_bundle_url:
        try:
            from dotenv import dotenv_values
            env_vals = dotenv_values("/opt/hivecore-backend/.env")
            code_bundle_url = env_vals.get("CODE_BUNDLE_URL", "")
        except Exception:
            pass
    if code_bundle_url:
        # Generate a pre-signed URL so ECI containers can download
        # from private OSS without credentials.
        signed_url = code_bundle_url
        # Sign the bundle URL for private OSS access.  Supports both
        # full URLs (https://bucket.oss-cn-*.com/key) and bare OSS
        # keys (code-bundles/orchestrator-v42.23.tar.gz).
        _is_oss_url = "oss-cn-" in code_bundle_url
        _is_bare_key = (
            not code_bundle_url.startswith("http")
            and "/" in code_bundle_url
        )
        if (_is_oss_url or _is_bare_key) and cloud_provider == "aliyun":
            try:
                from orchestration._oss_signing import sign_get_url
                # Extract object key: bare key as-is, URL after .com/
                key = (
                    code_bundle_url
                    if _is_bare_key
                    else code_bundle_url.split(".com/", 1)[-1]
                )
                signed_url = sign_get_url(key, expires_seconds=7200)
                logger.info("Code bundle signed URL generated (%s)", key)
            except Exception as exc:
                logger.warning(
                    "Failed to sign code bundle URL: %s", exc,
                )
        env_pairs.append(("CODE_BUNDLE_URL", signed_url))

    # Pass cloud storage credentials for artifact upload
    if cloud_provider == "aliyun":
        env_pairs.extend([
            ("OSS_BUCKET_NAME", os.environ.get("OSS_BUCKET_NAME", "pro-hive")),
            ("OSS_ENDPOINT", os.environ.get("OSS_ENDPOINT", "https://oss-cn-hangzhou.aliyuncs.com")),
            ("ALIBABA_CLOUD_ACCESS_KEY_ID", os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_ID", "")),
            ("ALIBABA_CLOUD_ACCESS_KEY_SECRET", os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_SECRET", "")),
        ])
    else:
        env_pairs.append(
            ("S3_BUCKET", os.environ.get("S3_BUCKET", "hivecore-media-1766251565")),
        )

    # Pass MCP config
    mcp_config_json = _build_mcp_config(execution_round_id)
    if mcp_config_json:
        env_pairs.append(("MCP_CONFIG", mcp_config_json))

    # Pass backend API URL and auth token
    backend_api_url = config.get("backend_api_url", "")
    backend_auth_token = config.get("backend_auth_token", "")
    if backend_api_url:
        env_pairs.append(("BACKEND_API_URL", backend_api_url))
    if backend_auth_token:
        env_pairs.append(("BACKEND_AUTH_TOKEN", backend_auth_token))

    # Composer feature flag passthrough (skills-first migration phase 0-2).
    # Without this, ECI containers don't inherit the staging/rollout flag
    # set in /etc/hivecore-celery-extra.env on the celery host.
    for _composer_k in (
        "COMPOSER_BACKED_TEMPLATE",
        "COMPOSER_BACKED_TEMPLATE_PROJECTS",
        "COMPOSER_BACKED_TEAMSELECT",
        "COMPOSER_BACKED_TEAMSELECT_PROJECTS",
    ):
        _v = os.environ.get(_composer_k, "")
        if _v:
            env_pairs.append((_composer_k, _v))

    env_dict = dict(env_pairs)

    # If config too large for env var (>6KB), upload to OSS
    oss_config_key = ""
    if len(config_b64) > 6000:
        try:
            from backend.cloud_storage import upload_object
            oss_config_key = (
                f"orchestrator-configs/{execution_round_id}/config.json"
            )
            upload_object(
                oss_config_key,
                config_json.encode("utf-8"),
                content_type="application/json",
            )
            # Replace inline config with OSS reference
            env_pairs = [
                (k, v) for k, v in env_pairs
                if k != "ORCHESTRATOR_CONFIG_B64"
            ]
            env_pairs.append(("CONFIG_S3_KEY", oss_config_key))
            env_pairs.append(("S3_BUCKET", os.environ.get(
                "OSS_BUCKET_NAME", "pro-hive"
            )))
            logger.info(
                "Config uploaded to OSS: %s (%d bytes)",
                oss_config_key, len(config_json),
            )
        except Exception as e:
            logger.warning("Failed to upload config to OSS: %s", e)

    # Build ECI container
    from alibabacloud_eci20180808.models import (
        CreateContainerGroupRequest,
        CreateContainerGroupRequestContainer,
        CreateContainerGroupRequestTag,
    )
    from .multi_container import build_multi_container_group

    orchestrator_image = os.environ.get(
        "ECI_ORCHESTRATOR_IMAGE",
        "hivecore-registry.cn-hangzhou.cr.aliyuncs.com/hivecore/orchestrator:latest",
    )

    # ACR image credential for private registry
    acr_registry_host = orchestrator_image.split("/")[0]
    image_registry_credential = None
    try:
        acr_token = _get_acr_temp_token()
        if acr_token:
            from alibabacloud_eci20180808.models import (
                CreateContainerGroupRequestImageRegistryCredential as ImageCred,
            )
            image_registry_credential = [ImageCred(
                server=acr_registry_host,
                user_name=acr_token["username"],
                password=acr_token["password"],
            )]
    except Exception as e:
        logger.warning("Failed to get ACR token: %s", e)

    # agent_configs may come from legacy Celery-side graph building,
    # or from team_members in the in-container-planning path.
    agent_configs_list = config.get("agent_configs", [])
    if not agent_configs_list:
        # In-container planning: derive agent list from team_members
        agent_configs_list = [
            {
                "agent_id": tm["agent_id"],
                "role": tm.get("role", "developer"),
                "template": tm.get("template", ""),
                # P-G.1: persona — user-selected during 装配阶段,injected
                # as AGENT_PERSONA env into sidecar.  Empty string when
                # legacy V1 team_member (no persona field).
                # Note: _collect_team_members stores the short persona_id
                # under "persona_id" and the resolved body under "persona".
                # Use persona_id here so _build_persona_env_pairs can
                # resolve the body (it expects the short id, not body text).
                "persona": tm.get("persona_id", "") or tm.get("persona", ""),
            }
            for tm in config.get("team_members", [])
            if tm.get("agent_id")
        ]
    # P-G aspect 装配阶段 2: resolve each agent's persona body so
    # multi_container._build_agent_container can inject AGENT_PERSONA_ID
    # + AGENT_PERSONA_BODY env vars. The body is needed at env-injection
    # time (sidecar can't query Django DB).
    try:
        _persona_env_map = _build_persona_env_pairs([
            (cfg.get("agent_id", ""), cfg.get("persona", ""))
            for cfg in agent_configs_list
        ])
        for cfg in agent_configs_list:
            _aid = cfg.get("agent_id", "")
            _envs = _persona_env_map.get(_aid, {})
            cfg["persona_body"] = _envs.get("AGENT_PERSONA_BODY", "")
    except Exception:
        logger.exception("[persona] failed to resolve persona bodies; agents launch without persona")
        for cfg in agent_configs_list:
            cfg.setdefault("persona_body", "")

    use_sidecar = bool(agent_configs_list) and config.get(
        "use_sidecar_agents", True,
    )

    vswitch_id = launcher.vswitch_ids[0] if launcher.vswitch_ids else ""

    if use_sidecar:
        # Agent containers use the same image as orchestrator by default
        # (single image = version consistency + shared CODE_BUNDLE_URL).
        # Override with ECI_AGENT_IMAGE env var only if a dedicated
        # lighter agent image is available.
        agent_image = os.environ.get("ECI_AGENT_IMAGE", "")
        agent_base_env = _build_agent_base_env(
            env_dict, config.get("llm_config", {}) or {},
        )

        mc = build_multi_container_group(
            agent_configs=agent_configs_list,
            orchestrator_image=orchestrator_image,
            agent_image=agent_image,
            orchestrator_env=env_dict,
            agent_base_env=agent_base_env,
        )
        logger.info(
            "Multi-container mode: %d agent sidecars, %d volumes",
            len(agent_configs_list),
            len(mc["volumes"]),
        )
        request = CreateContainerGroupRequest(
            region_id=launcher.region,
            container_group_name=f"hivecore-orch-{execution_round_id[:8]}",
            container=mc["containers"],
            volume=mc["volumes"],
            security_group_id=launcher.security_group_id,
            v_switch_id=vswitch_id,
            # v107 A — OnFailure: non-zero exits (e.g. ExitCode 137
            # when agent's `find /proc + kill` loop kills container
            # pid 1) get auto-restarted by ECI.  Normal completion
            # (exit 0) still terminates.  See memory:
            # hook_preventive_vs_corrective.md for rationale.
            restart_policy="OnFailure",
            auto_create_eip=False,  # Use VPC NAT Gateway for outbound
            tag=[
                CreateContainerGroupRequestTag(key="execution_id", value=execution_round_id),
                CreateContainerGroupRequestTag(key="tenant_id", value=tenant_id),
                CreateContainerGroupRequestTag(key="role", value="orchestrator"),
            ],
            image_registry_credential=image_registry_credential,
        )
    else:
        container = CreateContainerGroupRequestContainer(
            name="orchestrator",
            image=orchestrator_image,
            image_pull_policy="Always",
            environment_var=launcher._env_list(env_pairs),
            cpu=4.0,
            memory=16.0,
        )

        request = CreateContainerGroupRequest(
            region_id=launcher.region,
            container_group_name=f"hivecore-orch-{execution_round_id[:8]}",
            container=[container],
            security_group_id=launcher.security_group_id,
            v_switch_id=vswitch_id,
            # v107 A — OnFailure: non-zero exits (e.g. ExitCode 137
            # when agent's `find /proc + kill` loop kills container
            # pid 1) get auto-restarted by ECI.  Normal completion
            # (exit 0) still terminates.  See memory:
            # hook_preventive_vs_corrective.md for rationale.
            restart_policy="OnFailure",
            auto_create_eip=False,  # Use VPC NAT Gateway for outbound
            tag=[
                CreateContainerGroupRequestTag(key="execution_id", value=execution_round_id),
                CreateContainerGroupRequestTag(key="tenant_id", value=tenant_id),
                CreateContainerGroupRequestTag(key="role", value="orchestrator"),
            ],
            image_registry_credential=image_registry_credential,
        )

    try:
        response = await asyncio.to_thread(
            launcher.eci.create_container_group, request
        )
        container_group_id = response.body.container_group_id
        if not container_group_id:
            logger.error("ECI CreateContainerGroup returned no ID")
            return None

        if use_sidecar:
            _total_vcpu = float(mc["total_vcpu"])
            _total_memory_gb = float(mc["total_memory_gb"])
        else:
            _total_vcpu = 4.0
            _total_memory_gb = 16.0

        instance = AgentInstance(
            agent_id="orchestrator",
            role="orchestrator",
            container_group_id=container_group_id,
            architecture=(
                "a2a-multi-container-eci" if use_sidecar
                else "a2a-single-container-eci"
            ),
            total_vcpu=_total_vcpu,
            total_memory_gb=_total_memory_gb,
        )
        logger.info(
            "ECI orchestrator created: %s (%.1f vCPU + %.1f GB)",
            container_group_id, _total_vcpu, _total_memory_gb,
        )
        return instance

    except Exception:
        logger.exception("Failed to create ECI orchestrator")
        return None


def _v115_check_crash_loop(execution_round_id: str) -> bool:
    """v115-4c + v116-1b: Check orchestrator ECI for crash-loop.

    v116-1b extends trigger: any non-zero exit + RestartCount>=3 now
    fires fuse (not just token expiration); catches disk full, OOM,
    port bind failures equally.

    Args:
        execution_round_id (`str`):
            The UUID of the ExecutionRound whose ECI container to check.

    Returns:
        `bool`:
            True if crash-loop was detected and action taken.
            False otherwise (healthy, or unable to check).
    """
    try:
        from alibabacloud_eci20180808.models import (
            DescribeContainerGroupsRequest,
            DescribeContainerGroupsRequestTag,
            DeleteContainerGroupRequest,
        )
    except ImportError:
        logger.debug("[v115-4c] alibabacloud_eci SDK not installed, skip")
        return False

    try:
        from .eci_launcher import ECIAgentLauncher
        launcher = ECIAgentLauncher()
        req = DescribeContainerGroupsRequest(
            region_id=launcher.region,
            tag=[
                DescribeContainerGroupsRequestTag(
                    key="execution_id",
                    value=execution_round_id,
                ),
            ],
        )
        resp = launcher.eci.describe_container_groups(req)
        groups = getattr(resp.body, "container_groups", None) or []
        if not groups:
            return False
        g = groups[0]
        for c in (getattr(g, "containers", None) or []):
            if getattr(c, "name", "") != "orchestrator":
                continue
            restart_count = getattr(c, "restart_count", 0) or 0
            # v116-1b: read prev_exit from previous_state; any non-zero
            # exit code (disk full, OOM, port bind, token expiry, etc.)
            # combined with restart_count >= 3 triggers fuse.
            prev_state = getattr(c, "previous_state", None)
            prev_exit = None
            if prev_state is not None:
                prev_exit = getattr(prev_state, "exit_code", None)
            is_abnormal = (prev_exit is not None and prev_exit != 0)
            if restart_count >= 3 and is_abnormal:
                logger.error(
                    "[v116-1b] round %s orchestrator crash-loop "
                    "(restart_count=%d, prev_exit=%s), aborting",
                    execution_round_id, restart_count, prev_exit,
                )
                # Mark round status=aborted in DB
                try:
                    from execution.models import ExecutionRound
                    r = ExecutionRound.objects.get(id=execution_round_id)
                    r.status = "aborted"
                    r.save(update_fields=["status"])
                except Exception as _de:
                    logger.warning("[v116-1b] DB update failed: %s", _de)
                # Delete ECI to free resources
                try:
                    del_req = DeleteContainerGroupRequest(
                        region_id=launcher.region,
                        container_group_id=g.container_group_id,
                    )
                    launcher.eci.delete_container_group(del_req)
                    logger.info(
                        "[v116-1b] deleted ECI %s", g.container_group_id,
                    )
                except Exception as _de2:
                    logger.warning("[v116-1b] ECI delete failed: %s", _de2)
                return True
        return False
    except Exception as _e:
        logger.warning("[v115-4c] fuse check failed: %s", _e)
        return False


async def _wait_for_eci_container(
    container, tenant_id: str, project_id: str, execution_round_id: str,
) -> dict:
    """Poll ECI ContainerGroup status until it stops, then read result.

    While polling, a background task relays Redis pub/sub events from
    the container to Centrifugo.
    """
    from .eci_launcher import ECIAgentLauncher
    from alibabacloud_eci20180808.models import (
        DescribeContainerGroupsRequest,
        DeleteContainerGroupRequest,
    )

    launcher = ECIAgentLauncher()

    # Shared activity tracker — relay updates this on every Redis
    # message; polling loop uses it to detect inactivity.
    activity = {"last_activity": time.time()}

    relay = asyncio.create_task(
        _relay_redis_to_centrifugo(execution_round_id, activity)
    )

    poll_interval = 15
    exit_code = None
    final_status = ""
    preview_keepalive = False
    poll_count = 0
    # [v165] rolling orchestrator-log snapshot index. Snapshotting the
    # tail every ~5min (before early lines scroll out of ECI's 1 MiB
    # window) is what lets the completion merge recover R2/R3 logs.
    _log_snapshot_idx = 0
    _eci_id = getattr(container, "container_group_id", None)

    try:
        while True:
            poll_count += 1
            # Every ~5min (20 polls × 15s) capture a rolling log snapshot.
            if poll_count % 20 == 0 and _eci_id:
                _log_snapshot_idx += 1
                await asyncio.to_thread(
                    _v165_snapshot_orchestrator_log,
                    execution_round_id, tenant_id, project_id,
                    _eci_id, _log_snapshot_idx,
                )
            try:
                request = DescribeContainerGroupsRequest(
                    region_id=launcher.region,
                    container_group_ids=json.dumps(
                        [container.container_group_id]
                    ),
                )
                desc = await asyncio.to_thread(
                    launcher.eci.describe_container_groups, request
                )
                groups = desc.body.container_groups or []
                if groups:
                    group = groups[0]
                    final_status = group.status

                    if final_status in ("Succeeded", "Failed"):
                        # Get exit code from container status
                        containers = getattr(group, "containers", []) or []
                        if containers:
                            prev_state = getattr(
                                containers[0], "previous_state", None
                            )
                            current_state = getattr(
                                containers[0], "current_state", None
                            )
                            state = current_state or prev_state
                            if state:
                                exit_code = getattr(
                                    state, "exit_code", None
                                )

                        logger.info(
                            "ECI orchestrator %s: exit=%s",
                            final_status, exit_code,
                        )
                        break

                    # Container Running — it's alive, keep waiting.
                    # Update activity tracker so inactivity is only
                    # measured from when the container actually stops
                    # producing any sign of life (Running IS a sign).
                    activity["last_activity"] = time.time()

                    # Check if orchestrator finished but is in preview
                    # keepalive (container stays Running, result already
                    # uploaded to OSS with preview_ready=True).
                    if poll_count % 10 == 0 and poll_count >= 20:
                        try:
                            cloud_result = _read_container_result_cloud(
                                tenant_id, project_id, execution_round_id
                            )
                            if (
                                cloud_result.get("success") is True
                                and cloud_result.get("preview_ready") is True
                            ):
                                logger.info(
                                    "ECI container in preview keepalive "
                                    "(result with preview_ready found in OSS)"
                                )
                                preview_keepalive = True
                                break
                        except Exception:
                            pass

                    # v115-4c: detect crash-loop and fuse
                    if poll_count % 5 == 0:
                        fused = await asyncio.to_thread(
                            _v115_check_crash_loop, execution_round_id
                        )
                        if fused:
                            logger.error(
                                "[v115-4c] fuse tripped for round %s, "
                                "exiting poll loop",
                                execution_round_id,
                            )
                            return {"success": False, "summary": "v115-4c: orchestrator crash-loop aborted"}

                else:
                    # Container group not found (already deleted?)
                    logger.warning("ECI container group not found")
                    break

            except Exception:
                logger.debug("DescribeContainerGroups error, retrying...")

            await asyncio.sleep(poll_interval)
    finally:
        relay.cancel()
        try:
            await relay
        except asyncio.CancelledError:
            pass

    # Read result from cloud storage (final_result.json uploaded by container)
    result = _read_container_result_cloud(
        tenant_id, project_id, execution_round_id
    )

    if exit_code is not None and exit_code != 0:
        result.setdefault("success", False)
        if not result.get("summary"):
            result["summary"] = f"ECI orchestrator exited with code {exit_code}"

    if preview_keepalive:
        # Container is serving a preview — do NOT delete it.
        # It will be cleaned up by cleanup_expired_previews or
        # stop_preview_task when the user stops the preview.
        logger.info(
            "ECI container in preview keepalive, not deleting: %s",
            container.container_group_id,
        )
    else:
        # Clean up ECI container group
        try:
            del_req = DeleteContainerGroupRequest(
                region_id=launcher.region,
                container_group_id=container.container_group_id,
            )
            await asyncio.to_thread(
                launcher.eci.delete_container_group, del_req
            )
            logger.info("ECI orchestrator deleted: %s", container.container_group_id)
        except Exception:
            logger.warning(
                "Failed to delete ECI container: %s",
                container.container_group_id,
            )

    return result


def _read_container_result_cloud(
    tenant_id: str, project_id: str, execution_round_id: str,
) -> dict:
    """Read orchestrator final_result.json from cloud storage (S3 or OSS)."""
    key = (
        f"deliveries/{tenant_id}/{project_id}/"
        f"{execution_round_id}/final_result.json"
    )
    provider = os.environ.get("CLOUD_PROVIDER", "aws")

    try:
        if provider == "aliyun":
            import oss2
            ak = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_ID", "")
            sk = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_SECRET", "")
            endpoint = os.environ.get("OSS_ENDPOINT", "https://oss-cn-hangzhou.aliyuncs.com")
            bucket_name = os.environ.get("OSS_BUCKET_NAME", "pro-hive")
            auth = oss2.Auth(ak, sk)
            bucket = oss2.Bucket(auth, endpoint, bucket_name)
            obj = bucket.get_object(key)
            data = obj.read().decode("utf-8")
            return json.loads(data)
        else:
            import boto3
            s3 = boto3.client("s3")
            bucket = os.environ.get("S3_BUCKET", "hivecore-media-1766251565")
            obj = s3.get_object(Bucket=bucket, Key=key)
            data = obj["Body"].read().decode("utf-8")
            return json.loads(data)
    except Exception as e:
        logger.warning("Failed to read container result from storage: %s", e)
    return {"success": False, "summary": "No result found from orchestrator"}


async def _launch_orchestrator_container(
    launcher, config: dict, execution_round_id: str, tenant_id: str,
):
    """Launch a single ECS container with orchestrator config.

    Config is uploaded to S3 and the S3 key is passed as an env var.
    Falls back to inline base64 if the payload is small enough.
    """
    from .ecs_launcher import AgentInstance

    config_json = json.dumps(config, default=str)
    config_b64 = base64.b64encode(config_json.encode("utf-8")).decode("ascii")

    redis_url = os.environ.get("REDIS_URL", "")
    centrifugo_url = os.environ.get("CENTRIFUGO_URL", "")
    centrifugo_key = os.environ.get("CENTRIFUGO_API_KEY", "")

    instance = AgentInstance(
        agent_id="orchestrator",
        role="orchestrator",
    )

    # Upload config to S3 if too large for ECS container overrides (8KB limit)
    s3_config_key = ""
    s3_bucket = os.environ.get("S3_BUCKET", "hivecore-media-1766251565")
    if len(config_b64) > 6000:
        import boto3
        s3_client = boto3.client("s3", region_name=os.environ.get(
            "AWS_DEFAULT_REGION", "ap-northeast-1"))
        s3_config_key = (
            f"orchestrator-configs/{execution_round_id}/config.json"
        )
        await asyncio.to_thread(
            s3_client.put_object,
            Bucket=s3_bucket,
            Key=s3_config_key,
            Body=config_json.encode("utf-8"),
            ContentType="application/json",
        )
        logger.info(
            "Config uploaded to S3: s3://%s/%s (%d bytes)",
            s3_bucket, s3_config_key, len(config_json),
        )

    # Build MCP config for agent tools (Metaso search + MiniMax multimodal)
    mcp_config_json = _build_mcp_config(execution_round_id)

    # Build environment overrides
    env_overrides = [
        {"name": "REDIS_URL", "value": redis_url},
        {"name": "EXECUTION_ROUND_ID", "value": execution_round_id},
        {"name": "TENANT_ID", "value": tenant_id},
    ]
    if mcp_config_json:
        env_overrides.append(
            {"name": "MCP_CONFIG", "value": mcp_config_json}
        )
    # Pass Metaso API key for in-container knowledge building
    metaso_api_key = os.environ.get("METASO_API_KEY", "")
    if metaso_api_key:
        env_overrides.append(
            {"name": "METASO_API_KEY", "value": metaso_api_key}
        )
    if s3_config_key:
        env_overrides.append(
            {"name": "CONFIG_S3_KEY", "value": s3_config_key}
        )
        env_overrides.append(
            {"name": "S3_BUCKET", "value": s3_bucket}
        )
    else:
        env_overrides.append(
            {"name": "ORCHESTRATOR_CONFIG_B64", "value": config_b64}
        )
    # Pass Smithery API key for in-container MCP auto-discovery
    smithery_api_key = os.environ.get("SMITHERY_API_KEY", "")
    if smithery_api_key:
        env_overrides.append(
            {"name": "SMITHERY_API_KEY", "value": smithery_api_key}
        )
    # Pass backend API URL and auth token for in-container API calls
    backend_api_url = config.get("backend_api_url", "")
    backend_auth_token = config.get("backend_auth_token", "")
    if backend_api_url:
        env_overrides.append(
            {"name": "BACKEND_API_URL", "value": backend_api_url}
        )
    if backend_auth_token:
        env_overrides.append(
            {"name": "BACKEND_AUTH_TOKEN", "value": backend_auth_token}
        )
    if centrifugo_url:
        env_overrides.append(
            {"name": "CENTRIFUGO_URL", "value": centrifugo_url}
        )
    if centrifugo_key:
        env_overrides.append(
            {"name": "CENTRIFUGO_API_KEY", "value": centrifugo_key}
        )
    # Pass channel prefix so non-prod environments get isolated
    # Centrifugo namespaces (e.g. ``staging.execution:<id>``).
    from django.conf import settings as _dj_settings
    _centrifugo_prefix = getattr(
        _dj_settings, "CENTRIFUGO_CHANNEL_PREFIX", "",
    )
    if _centrifugo_prefix:
        env_overrides.append(
            {"name": "CENTRIFUGO_CHANNEL_PREFIX", "value": _centrifugo_prefix}
        )

    try:
        response = await asyncio.to_thread(
            launcher.ecs.run_task,
            cluster=launcher.cluster,
            taskDefinition=os.environ.get(
                "ECS_ORCHESTRATOR_TASK_DEF", "hivecore-orchestrator"
            ),
            launchType="FARGATE",
            count=1,
            networkConfiguration={
                "awsvpcConfiguration": {
                    "subnets": launcher.subnets,
                    "securityGroups": launcher.security_groups,
                    "assignPublicIp": "ENABLED",
                }
            },
            overrides={
                "containerOverrides": [
                    {
                        "name": "orchestrator",
                        "environment": env_overrides,
                    }
                ],
            },
            tags=[
                {"key": "execution_id", "value": execution_round_id},
                {"key": "tenant_id", "value": tenant_id},
                {"key": "role", "value": "orchestrator"},
            ],
        )

        tasks = response.get("tasks", [])
        if not tasks:
            failures = response.get("failures", [])
            reason = failures[0]["reason"] if failures else "Unknown"
            logger.error("Orchestrator launch failed: %s", reason)
            return None

        instance.task_arn = tasks[0]["taskArn"]
        instance.status = "pending"
        logger.info(
            "Orchestrator container launched: %s", instance.task_arn
        )
        return instance

    except Exception:
        logger.exception("Failed to launch orchestrator container")
        return None


async def _relay_redis_to_centrifugo(
    execution_round_id: str,
    activity_tracker: dict | None = None,
) -> None:
    """Subscribe to Redis execution channel and forward events to Centrifugo.

    The ECS container publishes events to Redis only (it has no direct
    access to the Centrifugo internal API).  This coroutine bridges the
    gap by subscribing to the same Redis pub/sub channel and relaying
    every message to Centrifugo so the frontend receives real-time
    updates over WebSocket.

    Args:
        execution_round_id: The execution round to subscribe to.
        activity_tracker: Optional shared dict with ``last_activity``
            float timestamp.  Updated on every received Redis message
            so the polling loop can detect container inactivity.

    Runs as a background ``asyncio.Task`` during ``_wait_for_container``
    and is cancelled once the container stops.
    """
    redis_url = os.environ.get("REDIS_URL", "")
    if not redis_url:
        return

    try:
        from observability.centrifugo import get_centrifugo_client
    except ImportError:
        return

    client = get_centrifugo_client()
    if not client:
        return

    from observability.centrifugo import make_channel
    channel = make_channel("execution", execution_round_id)

    try:
        import redis as redis_lib

        r = redis_lib.from_url(redis_url)
        pubsub = r.pubsub()
        pubsub.subscribe(channel)
    except Exception as exc:
        logger.warning("Redis subscribe failed for relay: %s", exc)
        return

    logger.info("Started Redis→Centrifugo relay for %s", channel)
    # 累计已扣的 cost (用于增量扣费 — 容器推的是累计值,不是 delta)
    last_charged_cost = 0.0
    chunk_seq = 0
    try:
        while True:
            msg = await asyncio.to_thread(
                pubsub.get_message,
                ignore_subscribe_messages=True,
                timeout=1.0,
            )
            if msg and msg["type"] == "message":
                if activity_tracker is not None:
                    activity_tracker["last_activity"] = time.time()
                try:
                    redis_msg = json.loads(msg["data"])
                    event_type = redis_msg.get("type", "")
                    event_data = redis_msg.get("data", {})
                    centrifugo_data = {"type": event_type, **event_data}
                    if "execution_round_id" not in centrifugo_data:
                        centrifugo_data["execution_round_id"] = (
                            execution_round_id
                        )
                    client.publish(channel, centrifugo_data)

                    # 实时增量扣费:容器每次 _accumulate_usage 都会推
                    # phase=usage_update 携带累计 total_cost_usd。计算
                    # delta 后异步 deduct,不阻塞 relay。
                    if (
                        event_type == "execution_progress"
                        and event_data.get("phase") == "usage_update"
                    ):
                        try:
                            cum_cost = float(
                                event_data.get("total_cost_usd", 0) or 0
                            )
                        except (TypeError, ValueError):
                            cum_cost = 0.0
                        delta = cum_cost - last_charged_cost
                        # 阈值 $0.001 防止 float 抖动 + 频繁微扣费
                        if delta > 0.001:
                            chunk_seq += 1
                            last_charged_cost = cum_cost
                            asyncio.create_task(
                                _deduct_token_chunk(
                                    execution_round_id=execution_round_id,
                                    chunk_seq=chunk_seq,
                                    delta_cost=delta,
                                    cum_tokens=int(
                                        event_data.get("total_tokens", 0) or 0
                                    ),
                                    cum_calls=int(
                                        event_data.get("total_llm_calls", 0) or 0
                                    ),
                                )
                            )
                except Exception:
                    pass  # best-effort, never block the relay loop
    except asyncio.CancelledError:
        pass
    finally:
        try:
            pubsub.unsubscribe()
            pubsub.close()
            r.close()
        except Exception:
            pass
        logger.info("Stopped Redis→Centrifugo relay for %s", channel)


def _deduct_token_chunk_sync(
    *,
    execution_round_id: str,
    chunk_seq: int,
    delta_cost: float,
    cum_tokens: int,
    cum_calls: int,
) -> None:
    """Deduct an incremental LLM token cost from tenant wallet (sync).

    Called from ``_relay_until_done_sync`` (gevent-compatible celery
    task) when a ``usage_update`` event arrives. Idempotent via
    ``UsageRecord.span_id = round_{id}_chunk_{seq}``.
    """
    from decimal import Decimal

    from django.utils import timezone

    from execution.models import ExecutionRound
    from observability.models import UsageRecord
    from tenants.wallet import deduct_for_usage

    try:
        er = ExecutionRound.objects.select_related(
            "tenant", "project",
        ).get(id=execution_round_id)
    except ExecutionRound.DoesNotExist:
        return
    if not er.tenant_id:
        return

    span_id = f"round_{er.id}_chunk_{chunk_seq}"
    usage_record, created = UsageRecord.objects.get_or_create(
        span_id=span_id,
        defaults={
            "tenant": er.tenant,
            "project": er.project,
            "timestamp": timezone.now(),
            "agentscope_project_id": str(er.project_id or ""),
            "agentscope_agent_id": "orchestrator",
            "agent_name": "ClaudeCode (chunk)",
            "model_name": "unknown",
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": cum_tokens,
            "cost_usd": delta_cost,
            "duration_ms": 0,
        },
    )
    if not created:
        return
    deduct_for_usage(
        tenant=er.tenant,
        amount=Decimal(str(delta_cost)),
        usage_record=usage_record,
        execution_round=er,
        description=(
            f"LLM round={er.id} chunk={chunk_seq} "
            f"cum_tokens={cum_tokens} cum_calls={cum_calls}"
        ),
    )


def _record_agent_usage(execution_round, agent_no: str, usage: dict) -> None:
    """Ingest per-agent token usage reported via A2A response metadata.

    Persists a display-only ``UsageRecord`` for the given agent's task run.
    This is separate from the wallet-deducting chunk records written by
    ``_deduct_token_chunk_sync`` (span prefix ``_chunk_``) — per-agent
    records use span prefix ``_agent_`` and never call
    ``deduct_for_usage``, since billing already happens via the chunk
    stream. Idempotent via
    ``UsageRecord.span_id = round_{id}_agent_{agent_no}_{task_seq}``.

    Args:
        execution_round (`ExecutionRound`):
            The execution round this usage belongs to.
        agent_no (`str`):
            Runtime agent identifier (e.g. ``"agent-795-2"``), used to
            look up the agent's display name via ``TeamMember`` and to
            build the idempotency key.
        usage (`dict`):
            Usage payload from the sidecar A2A response metadata. May
            contain ``input_tokens``, ``output_tokens``,
            ``total_cost_usd`` and ``task_seq``. NOTE: despite the field
            name, ``total_cost_usd`` (and the ``UsageRecord.cost_usd``
            column it is written into) carries CNY (¥), already ×markup —
            same convention as the chunk-billing comment at
            ``orchestration/tasks.py:100-101``. Not a field rename, just
            documenting existing behavior.

    Returns:
        `None`
    """
    from django.utils import timezone

    from api.models import TeamMember
    from observability.models import UsageRecord

    er = execution_round
    if not er.tenant_id:
        return

    task_seq = usage.get("task_seq", 0)
    span_id = f"round_{er.id}_agent_{agent_no}_{task_seq}"

    agent_name = agent_no
    member = TeamMember.objects.filter(
        project_id=er.project_id, agent_no=agent_no,
    ).first()
    if member is not None and member.agent_name:
        agent_name = member.agent_name

    input_tokens = usage.get("input_tokens", 0) or 0
    output_tokens = usage.get("output_tokens", 0) or 0
    total_tokens = usage.get("total_tokens") or (input_tokens + output_tokens)
    cost_usd = usage.get("total_cost_usd", 0) or 0

    UsageRecord.objects.get_or_create(
        span_id=span_id,
        defaults={
            "tenant": er.tenant,
            "project": er.project,
            "timestamp": timezone.now(),
            "agentscope_project_id": str(er.project_id or ""),
            "agentscope_agent_id": agent_no,
            "agent_name": agent_name,
            "model_name": "unknown",
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
            "cost_usd": cost_usd,
            "duration_ms": 0,
        },
    )


async def _deduct_token_chunk(
    *,
    execution_round_id: str,
    chunk_seq: int,
    delta_cost: float,
    cum_tokens: int,
    cum_calls: int,
) -> None:
    """Deduct an incremental LLM token cost from tenant wallet.

    Called from the SSE relay loop when a ``usage_update`` event arrives.
    Idempotent via ``UsageRecord.span_id = round_{id}_chunk_{seq}``.
    """
    from asgiref.sync import sync_to_async

    @sync_to_async
    def _do_deduct() -> None:
        from decimal import Decimal

        from execution.models import ExecutionRound
        from observability.models import UsageRecord
        from tenants.wallet import deduct_for_usage

        try:
            er = ExecutionRound.objects.select_related(
                "tenant", "project",
            ).get(id=execution_round_id)
        except ExecutionRound.DoesNotExist:
            return
        if not er.tenant_id:
            return

        span_id = f"round_{er.id}_chunk_{chunk_seq}"
        usage_record, created = UsageRecord.objects.get_or_create(
            span_id=span_id,
            defaults={
                "tenant": er.tenant,
                "project": er.project,
                "timestamp": timezone.now(),
                "agentscope_project_id": str(er.project_id or ""),
                "agentscope_agent_id": "orchestrator",
                "agent_name": "ClaudeCode (chunk)",
                "model_name": "unknown",
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": cum_tokens,
                "cost_usd": delta_cost,
                "duration_ms": 0,
            },
        )
        if not created:
            return
        try:
            deduct_for_usage(
                tenant=er.tenant,
                amount=Decimal(str(delta_cost)),
                usage_record=usage_record,
                execution_round=er,
                description=(
                    f"LLM round={er.id} chunk={chunk_seq} "
                    f"cum_tokens={cum_tokens} cum_calls={cum_calls}"
                ),
            )
        except Exception as e:
            logger.warning(
                "[token_chunk] deduct failed: round=%s chunk=%d err=%s",
                er.id, chunk_seq, e,
            )

    try:
        await _do_deduct()
    except Exception as e:
        logger.warning("[token_chunk] async wrapper failed: %s", e)


async def _wait_for_container(
    launcher, container,
    tenant_id: str, project_id: str, execution_round_id: str,
) -> dict:
    """Poll ECS task status until container stops, then read result.

    While polling, a background task relays Redis pub/sub events from
    the container to Centrifugo so the frontend receives real-time
    updates without the container needing direct Centrifugo access.
    """
    # Bridge container Redis events → Centrifugo for real-time frontend.
    # Shared activity tracker for inactivity detection.
    activity = {"last_activity": time.time()}
    relay = asyncio.create_task(
        _relay_redis_to_centrifugo(execution_round_id, activity)
    )

    poll_interval = 15
    exit_code = None

    try:
        while True:
            try:
                desc = await asyncio.to_thread(
                    launcher.ecs.describe_tasks,
                    cluster=launcher.cluster,
                    tasks=[container.task_arn],
                )
                tasks = desc.get("tasks", [])
                if tasks:
                    task = tasks[0]
                    status = task.get("lastStatus", "")
                    if status == "STOPPED":
                        containers = task.get("containers", [])
                        if containers:
                            exit_code = containers[0].get("exitCode")
                        logger.info(
                            "Orchestrator stopped: exit=%s, reason=%s",
                            exit_code,
                            task.get("stoppedReason", ""),
                        )
                        break

                    # Container RUNNING — it's alive, keep waiting
                    activity["last_activity"] = time.time()
                else:
                    logger.warning("ECS task not found")
                    break
            except Exception:
                logger.debug("describe_tasks error, retrying...")

            await asyncio.sleep(poll_interval)
    finally:
        relay.cancel()
        try:
            await relay
        except asyncio.CancelledError:
            pass

    # Read result from S3
    result = _read_container_result(
        container, tenant_id, project_id, execution_round_id
    )

    if exit_code is not None and exit_code != 0:
        result.setdefault("success", False)
        if not result.get("summary"):
            result["summary"] = f"Container exited with code {exit_code}"

    return result


def _read_container_result(
    container, tenant_id: str, project_id: str, execution_round_id: str,
) -> dict:
    """Read the container's final_result.json from S3.

    Args:
        container: AgentInstance with task_arn.
        tenant_id: Tenant UUID string.
        project_id: Project ID string.
        execution_round_id: ExecutionRound UUID string.

    Returns:
        Result dict from the container.
    """
    import boto3

    bucket = os.environ.get("S3_BUCKET", "hivecore-media-1766251565")
    key = (
        f"deliveries/{tenant_id}/{project_id}/"
        f"{execution_round_id}/final_result.json"
    )

    try:
        s3 = boto3.client("s3")
        obj = s3.get_object(Bucket=bucket, Key=key)
        data = json.loads(obj["Body"].read().decode("utf-8"))
        logger.info("Read container result from s3://%s/%s", bucket, key)
        return data
    except Exception as exc:
        logger.warning(
            "Failed to read container result from S3 (%s): %s", key, exc
        )
        return {
            "success": False,
            "summary": "Container completed but final_result.json unavailable in S3",
            "acceptance": {},
            "total_rounds": 0,
        }


# [v165] Aliyun ECI ``DescribeContainerLog`` has a hard server-side
# ``LimitBytes`` cap of 1 MiB and truncates from the FRONT (k8s CRI
# semantics), so a single post-hoc call only ever returns the last 1 MiB
# of the orchestrator log — earlier rounds (R2/R3) are lost.  Passing a
# 10 MB limit_bytes did nothing; the API silently clamped it to 1 MiB.
# The fix is to snapshot the tail periodically DURING the round (before
# early lines scroll out of the 1 MiB window) and merge the overlapping
# snapshots at completion into a single complete log.
_ECI_LOG_LIMIT_BYTES = 1_048_576


def _orchestrator_log_key(
    tenant_id: str,
    project_id: str,
    execution_round_id: str,
    part_index: int | None = None,
) -> str:
    """Build the OSS object key for an archived orchestrator log.

    Args:
        tenant_id (`str`):
            Tenant UUID.
        project_id (`str`):
            Project UUID.
        execution_round_id (`str`):
            ExecutionRound UUID.
        part_index (`int | None`, optional):
            Rolling snapshot index. When ``None`` the canonical
            (merged / final) key is returned; otherwise a
            ``.partNNN.log.gz`` key is returned.

    Returns:
        `str`:
            The OSS object key.
    """
    base = (
        f"deliveries/{tenant_id}/{project_id}/"
        f"{execution_round_id}/logs/orchestrator-{execution_round_id}"
    )
    if part_index is None:
        return f"{base}.log.gz"
    return f"{base}.part{part_index:03d}.log.gz"


def _merge_log_snapshots(snapshots: list[str]) -> str:
    """Merge overlapping timestamp-prefixed ECI log snapshots.

    Each snapshot is the tail of the same container log captured at a
    different time (``timestamps=True`` prefixes every line with an
    RFC3339Nano timestamp).  Because consecutive tail snapshots overlap,
    lines are de-duplicated by exact text and ordered by their leading
    timestamp so the merged output is one continuous, gap-free log.

    Lines without a parseable leading timestamp keep their first-seen
    relative order by sorting on the raw prefix, which is stable enough
    for post-mortem reading.

    Args:
        snapshots (`list[str]`):
            Tail snapshots in capture order (oldest capture first).

    Returns:
        `str`:
            The merged, de-duplicated, timestamp-ordered log text.
    """
    seen: set[str] = set()
    entries: list[tuple[str, int, str]] = []
    order = 0
    for snap in snapshots:
        for line in (snap or "").splitlines():
            if not line or line in seen:
                continue
            seen.add(line)
            ts = line.split(" ", 1)[0]
            entries.append((ts, order, line))
            order += 1
    entries.sort(key=lambda e: (e[0], e[1]))
    return "\n".join(line for _, _, line in entries)


def _eci_log_client():
    """Build an ECI client for log fetching, or ``None`` if unavailable.

    Returns:
        `tuple[object, str] | None`:
            ``(client, region)`` on success, else ``None`` (missing SDK,
            creds, or not on aliyun).
    """
    if os.environ.get("CLOUD_PROVIDER", "aws") != "aliyun":
        return None
    try:
        from alibabacloud_eci20180808.client import Client as EciClient
        from alibabacloud_tea_openapi.models import Config as OpenApiConfig
    except ImportError:
        return None
    ak = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_ID", "")
    sk = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_SECRET", "")
    if not ak or not sk:
        return None
    region = os.environ.get("ECI_REGION", "cn-hangzhou")
    config = OpenApiConfig(
        access_key_id=ak,
        access_key_secret=sk,
        region_id=region,
        endpoint=f"eci.{region}.aliyuncs.com",
    )
    return EciClient(config), region


def _fetch_orchestrator_log(eci_id: str) -> str:
    """Fetch the tail (up to 1 MiB) of the orchestrator container log.

    Args:
        eci_id (`str`):
            ECI container_group_id.

    Returns:
        `str`:
            Timestamp-prefixed log text, or ``""`` on any failure.
    """
    built = _eci_log_client()
    if not built:
        return ""
    from alibabacloud_eci20180808.models import DescribeContainerLogRequest
    eci_client, region = built
    req = DescribeContainerLogRequest(
        region_id=region,
        container_group_id=eci_id,
        container_name="orchestrator",
        limit_bytes=_ECI_LOG_LIMIT_BYTES,
        timestamps=True,
    )
    resp = eci_client.describe_container_log(req)
    return getattr(resp.body, "content", "") or ""


def _oss_bucket():
    """Build an OSS bucket handle, or ``None`` if unavailable.

    Returns:
        `oss2.Bucket | None`:
            The bucket handle, or ``None`` when the SDK/creds are missing.
    """
    try:
        import oss2
    except ImportError:
        return None
    ak = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_ID", "")
    sk = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_SECRET", "")
    if not ak or not sk:
        return None
    bucket_name = os.environ.get("OSS_BUCKET_NAME", "pro-hive")
    endpoint = os.environ.get(
        "OSS_ENDPOINT", "https://oss-cn-hangzhou.aliyuncs.com",
    )
    return oss2.Bucket(oss2.Auth(ak, sk), endpoint, bucket_name)


def _v165_snapshot_orchestrator_log(
    execution_round_id: str,
    tenant_id: str,
    project_id: str,
    eci_id: str | None,
    part_index: int,
) -> bool:
    """Upload one rolling tail snapshot of the orchestrator log to OSS.

    Called periodically during a round.  Each snapshot is uploaded as an
    independent ``.partNNN.log.gz`` object so that already-uploaded parts
    survive a mid-round kill of the worker.

    Args:
        execution_round_id (`str`):
            ExecutionRound UUID.
        tenant_id (`str`):
            Tenant UUID.
        project_id (`str`):
            Project UUID.
        eci_id (`str | None`):
            ECI container_group_id. If falsy, returns False.
        part_index (`int`):
            Monotonic snapshot index for this round.

    Returns:
        `bool`:
            True if a non-empty snapshot was uploaded.
    """
    import gzip as _gzip
    try:
        if not eci_id:
            return False
        content = _fetch_orchestrator_log(eci_id)
        if not content:
            return False
        bucket = _oss_bucket()
        if bucket is None:
            return False
        key = _orchestrator_log_key(
            tenant_id, project_id, execution_round_id, part_index,
        )
        bucket.put_object(
            key, _gzip.compress(content.encode("utf-8", errors="replace")),
        )
        logger.info(
            "[v165] snapshot part %d (%d raw bytes) → oss://.../%s",
            part_index, len(content), key,
        )
        return True
    except Exception as exc:
        logger.warning("[v165] snapshot part %d failed: %s", part_index, exc)
        return False


def _v116_archive_orchestrator_log(
    execution_round_id: str,
    tenant_id: str,
    project_id: str,
    eci_id: str | None = None,
) -> bool:
    """v116-5b: archive orchestrator ECI log to OSS on round completion.

    ECI log has ~12h rolling window; archive to OSS for post-mortem.
    Stores gzip-compressed log at:
      deliveries/<tenant_id>/<project_id>/<round_id>/logs/orchestrator-<round_id>.log.gz

    [v165] The canonical ``.log.gz`` is now the MERGE of every rolling
    ``.partNNN.log.gz`` snapshot taken during the round plus a final
    tail fetch, so it is no longer capped at the ECI 1 MiB tail window
    (which previously dropped R2/R3).

    Args:
        execution_round_id (`str`):
            UUID of the ExecutionRound.
        tenant_id (`str`):
            Tenant UUID.
        project_id (`str`):
            Project UUID.
        eci_id (`str | None`, optional):
            ECI container_group_id. If None, function returns False.

    Returns:
        `bool`:
            True if archived successfully.
    """
    import gzip as _gzip
    try:
        if not eci_id:
            logger.debug("[v116-5b] no eci_id for round %s, skip archive", execution_round_id)
            return False
        if os.environ.get("CLOUD_PROVIDER", "aws") != "aliyun":
            logger.debug("[v116-5b] not aliyun, skip log archive")
            return False

        bucket = _oss_bucket()
        if bucket is None:
            logger.debug("[v116-5b] no OSS bucket, skip archive")
            return False

        # 1. Collect every rolling snapshot part uploaded during the round.
        prefix = (
            f"deliveries/{tenant_id}/{project_id}/"
            f"{execution_round_id}/logs/orchestrator-{execution_round_id}.part"
        )
        snapshots: list[str] = []
        try:
            import oss2
            for obj in oss2.ObjectIterator(bucket, prefix=prefix):
                raw = bucket.get_object(obj.key).read()
                snapshots.append(
                    _gzip.decompress(raw).decode("utf-8", errors="replace"),
                )
        except Exception as _le:
            logger.warning("[v165] listing rolling parts failed: %s", _le)

        # 2. Final tail fetch — captures anything since the last snapshot.
        final_tail = _fetch_orchestrator_log(eci_id)
        if final_tail:
            snapshots.append(final_tail)

        if not snapshots:
            logger.debug("[v116-5b] no log content for eci %s, skip", eci_id)
            return False

        # 3. Merge overlapping snapshots into one complete, ordered log.
        merged = _merge_log_snapshots(snapshots)
        gz = _gzip.compress(merged.encode("utf-8", errors="replace"))
        key = _orchestrator_log_key(
            tenant_id, project_id, execution_round_id,
        )
        bucket.put_object(key, gz)
        logger.info(
            "[v116-5b] archived merged orchestrator log "
            "(%d parts, %d bytes raw, %d bytes gz) → oss://.../%s",
            len(snapshots), len(merged), len(gz), key,
        )
        return True

    except Exception as exc:
        logger.warning("[v116-5b] archive failed: %s", exc)
        return False


def _update_execution_round(execution_round, result: dict) -> bool:
    """Apply a container result only if the round is still non-terminal.

    The row lock serializes this completion path with ``ExecutionRound.cancel``
    and keeps settlement and artifact side effects behind the same terminal
    state decision. A stale callback therefore cannot resurrect a cancelled
    round or continue billing it.
    """
    from django.db import transaction

    from execution.models import ExecutionRound

    with transaction.atomic():
        current = (
            ExecutionRound.objects.select_for_update()
            .select_related("project", "tenant")
            .get(pk=execution_round.pk)
        )
        if current.status in ExecutionRound.TERMINAL_STATUSES:
            execution_round.refresh_from_db()
            return False
        _apply_execution_round_result(current, result)

    execution_round.refresh_from_db()
    return True


def _apply_execution_round_result(execution_round, result: dict) -> None:
    """Update ExecutionRound and Project with the container's result.

    Handles:
    1. ExecutionRound status/acceptance/summary
    2. ExecutionArtifact DB records for delivered files
    3. Project phase transition to 'delivery'
    4. Project execution_snapshot + latest_execution_round_id
    """
    from django.utils import timezone

    acceptance = result.get("acceptance", {})

    if not result.get("success"):
        execution_round.status = "failed"
        execution_round.error_message = result.get("summary", "")[:500]
    else:
        execution_round.status = "completed"

    execution_round.acceptance_map = acceptance
    execution_round.summary = result.get("summary", "")
    execution_round.completed_at = timezone.now()
    execution_round.execution_phase = "completed"

    # Flip TeamMember.status from Working → Complete/Error so the
    # RoundTable sidebar reflects the final outcome instead of staying
    # stuck on Working forever.
    try:
        from api.models import TeamMember as _TM
        terminal_status = (
            _TM.MemberStatus.COMPLETE
            if result.get("success")
            else _TM.MemberStatus.ERROR
        )
        _TM.objects.filter(
            project_id=execution_round.project_id,
        ).exclude(
            status=_TM.MemberStatus.AWAIT,  # never-started members stay Await
        ).update(status=terminal_status)
    except Exception as _exc:
        logger.debug("[round-end] TeamMember status flip failed: %s", _exc)

    # SSE: tell any connected RoundTable clients the round is done.
    try:
        from observability.pubsub import publish_round_completed as _prc
        _prc(
            execution_round_id=str(execution_round.id),
            tenant_id=str(execution_round.tenant_id) if execution_round.tenant_id else "",
            round_number=getattr(execution_round, "round_number", 1),
            status="completed" if result.get("success") else "failed",
            total_requirements=getattr(execution_round, "total_requirements", 0),
            passed_requirements=getattr(execution_round, "passed_requirements", 0),
            failed_requirements=getattr(execution_round, "failed_requirements", 0),
            summary=result.get("summary", "") or "",
        )
    except Exception as _exc:
        logger.debug("[round-end] publish_round_completed failed: %s", _exc)

    total_rounds = result.get("total_rounds", 1)
    execution_round.total_inner_rounds = total_rounds

    # Extract token usage from container result
    usage = result.get("usage", {})
    input_tokens = 0
    output_tokens = 0
    total_tokens = 0
    cost = 0
    llm_calls = 0
    if usage:
        input_tokens = int(usage.get("input_tokens", 0))
        output_tokens = int(usage.get("output_tokens", 0))
        total_tokens = input_tokens + output_tokens
        if total_tokens:
            execution_round.total_tokens = total_tokens
        cost = usage.get("total_cost_usd", 0)
        if cost:
            execution_round.total_cost_usd = cost
        llm_calls = int(usage.get("num_turns", 0) or usage.get("llm_calls", 0))
        if llm_calls:
            execution_round.total_llm_calls = llm_calls

    execution_round.save()

    # 末态校对: SSE relay 增量扣费已经在跑了 (_deduct_token_chunk),
    # 这里只补 SSE 漏帧 + 最后一帧没到的差额。
    # round_{id}_settle 是终态 settlement 记录,与 round_{id}_chunk_N 互不冲突。
    if usage and cost and execution_round.tenant_id:
        try:
            from decimal import Decimal
            from django.db.models import Sum

            from observability.models import UsageRecord
            from tenants.wallet import deduct_for_usage

            already = UsageRecord.objects.filter(
                span_id__startswith=f"round_{execution_round.id}_chunk_",
            ).aggregate(s=Sum("cost_usd"))["s"] or 0
            already_f = float(already)
            remaining = float(cost) - already_f

            # 最后一帧通常 < $0.01,$0.001 阈值忽略浮点抖动
            if remaining > 0.001:
                usage_record, created = UsageRecord.objects.get_or_create(
                    span_id=f"round_{execution_round.id}_settle",
                    defaults={
                        "tenant": execution_round.tenant,
                        "project": execution_round.project,
                        "timestamp": timezone.now(),
                        "agentscope_project_id": str(
                            execution_round.project_id or ""
                        ),
                        "agentscope_agent_id": "orchestrator",
                        "agent_name": "ClaudeCode (settle)",
                        "model_name": str(usage.get("model", "") or "unknown"),
                        "input_tokens": input_tokens,
                        "output_tokens": output_tokens,
                        "total_tokens": total_tokens,
                        "cost_usd": remaining,
                        "duration_ms": 0,
                    },
                )
                if created:
                    deduct_for_usage(
                        tenant=execution_round.tenant,
                        amount=Decimal(str(remaining)),
                        usage_record=usage_record,
                        execution_round=execution_round,
                        description=(
                            f"LLM round={execution_round.id} settle "
                            f"(total ${cost:.4f}, already ${already_f:.4f})"
                        ),
                    )
                    logger.info(
                        "[_update_execution_round] Settled LLM remainder: "
                        "round=%s remaining=$%.4f (total=$%.4f, already=$%.4f)",
                        execution_round.id, remaining, float(cost), already_f,
                    )
            else:
                logger.info(
                    "[_update_execution_round] No remainder: round=%s "
                    "total=$%.4f already=$%.4f",
                    execution_round.id, float(cost), already_f,
                )
        except Exception as e:
            logger.warning(
                "[_update_execution_round] LLM settlement failed: %s", e,
            )

    # v116-5b: archive orchestrator log to OSS for post-mortem
    try:
        ecs_ctx = getattr(execution_round, "ecs_context", None) or {}
        eci_id = ecs_ctx.get("container_group_id") or ecs_ctx.get("task_arn")
        _v116_archive_orchestrator_log(
            execution_round_id=str(execution_round.id),
            tenant_id=str(execution_round.tenant_id or ""),
            project_id=str(execution_round.project_id),
            eci_id=eci_id,
        )
    except Exception as _arch_e:
        logger.warning("[v116-5b] archive hook err: %s", _arch_e)

    # ── Deduct ECS container cost from tenant wallet ────
    _deduct_ecs_cost(execution_round)

    # ── Persist final progress to ExecutionProgress model ────
    _update_execution_progress(execution_round, result)

    # ── Acceptance report artifact ────
    _save_acceptance_report_artifact(execution_round, acceptance)

    # ── Update Requirement status based on per_requirement results ────
    _update_requirement_statuses(execution_round, acceptance)

    # ── Delivery: create artifact records + update project ────
    # Save artifacts even on failure so users can inspect generated code
    file_details = result.get("file_details", [])
    if file_details:
        _save_delivery_artifacts(execution_round, file_details)

    # ── Persist patch S3 key (A3 container output) for later retrieval ────
    patch_s3_key = result.get("patch_s3_key")
    if patch_s3_key:
        ecs_context = execution_round.ecs_context or {}
        ecs_context["patch_s3_key"] = patch_s3_key
        execution_round.ecs_context = ecs_context
        execution_round.save(update_fields=["ecs_context"])

    # ── Persist continuation bundle key (P0 cross-round continuation) ──
    continuation_s3_key = result.get("continuation_s3_key")
    if continuation_s3_key:
        ecs_context = execution_round.ecs_context or {}
        ecs_context["continuation_s3_key"] = continuation_s3_key
        execution_round.ecs_context = ecs_context
        execution_round.save(update_fields=["ecs_context"])

    # ── Per-agent usage (A5): container has no DB access, so it only
    # accumulates entries into round_result["agent_usage"]; ingest them
    # into UsageRecord here, per-entry so one bad entry doesn't drop the
    # rest ────
    for _entry in (result.get("agent_usage", []) or []):
        try:
            _record_agent_usage(
                execution_round, _entry.get("agent_no", ""), _entry,
            )
        except Exception as _usage_e:
            logger.warning(
                "[_update_execution_round] per-agent usage ingest failed "
                "for entry %s: %s", _entry, _usage_e,
            )

    if result.get("success"):
        _update_project_delivery(execution_round, result)

        # ── Trigger async delivery analysis (LLM-based) ────
        _trigger_delivery_analysis(execution_round)

        # ── Trigger preview decision (analyze artifacts, create PreviewSession) ──
        # If the container already started a preview service (indicated by
        # preview_ready=True in the result), skip the decision task — the
        # container has already notified the backend via container-ready.
        if result.get("preview_ready"):
            logger.info(
                "Preview already active (container-side), skipping "
                "preview_decision_task for round %s",
                execution_round.id,
            )
        else:
            try:
                from execution.preview_tasks import preview_decision_task
                preview_decision_task.delay(str(execution_round.id))
                logger.info(
                    "Triggered preview_decision_task for round %s",
                    execution_round.id,
                )
            except Exception as exc:
                logger.warning("Failed to trigger preview_decision_task: %s", exc)

        # ── Writeback enriched SKILL.md to TeamMember.base_skills_md ──
        _writeback_agent_skills(result, execution_round)


def _writeback_agent_skills(result: dict, execution_round) -> None:
    """Write enriched SKILL.md back to TeamMember.base_skills_md on success.

    Called only when acceptance status is "passed". Each agent's SKILL.md
    is collected by the container and included in the result dict.

    Phase 6: writes to TeamMember directly (project-scoped lookup by
    agent_no), no longer touches the Agent table. The optional embedding
    refresh still runs when a legacy Agent FK exists, so catalog-backed
    rows keep their vector index up to date — new per-project rows
    (FK=None) just skip the embed step.

    Args:
        result: Container execution result dict.
        execution_round: ExecutionRound whose project owns the team.
    """
    agent_skills = result.get("agent_skills", {})
    if not agent_skills:
        return

    from api.models import TeamMember

    project_id = execution_round.project_id
    members = list(
        TeamMember.objects.filter(project_id=project_id)
        .select_related("agent")
    )

    for agent_no, skill_md in agent_skills.items():
        tm = next(
            (m for m in members if (m.agent_no or "") == agent_no), None,
        )
        if tm is None:
            logger.debug(
                "TeamMember %s not found in project %s for skill writeback",
                agent_no, project_id,
            )
            continue
        try:
            tm.base_skills_md = skill_md
            tm.save(update_fields=["base_skills_md"])
            logger.info(
                "Wrote back SKILL.md to TeamMember %s (%d chars)",
                agent_no, len(skill_md),
            )
            # Re-embed the legacy Agent row when one still exists so the
            # catalog vector index reflects accumulated knowledge.
            # Per-project rows (tm.agent_id None) skip — they aren't
            # part of the similarity-search corpus.
            if tm.agent_id:
                try:
                    from execution.services.agent_embedding import (
                        trigger_embed_agent,
                    )
                    trigger_embed_agent(tm.agent)
                except Exception as embed_exc:
                    logger.debug(
                        "Re-embed after writeback failed: %s", embed_exc,
                    )
        except Exception as exc:
            logger.warning(
                "Failed to writeback SKILL.md for %s: %s", agent_no, exc,
            )


def _update_requirement_statuses(execution_round, acceptance: dict) -> None:
    """Update Requirement.status and ExecutionRound requirement counts.

    Also enriches ``acceptance["per_requirement"]`` with the original
    requirement content so the frontend can display it.

    Args:
        execution_round: ExecutionRound model instance.
        acceptance: Acceptance result dict with per_requirement map.
    """
    per_req = acceptance.get("per_requirement", {})
    if not per_req:
        return

    # ── Update ExecutionRound counts from per_requirement ────
    total = len(per_req)
    passed = sum(
        1 for r in per_req.values()
        if isinstance(r, dict) and r.get("passed")
    )
    execution_round.total_requirements = total
    execution_round.passed_requirements = passed
    execution_round.failed_requirements = total - passed
    execution_round.save(
        update_fields=[
            "total_requirements",
            "passed_requirements",
            "failed_requirements",
        ],
    )

    from api.models import Requirement

    project = execution_round.project
    if not project or not project.main_conversation_id:
        return

    try:
        requirements = Requirement.objects.filter(
            conversation_id=project.main_conversation_id,
        )
        # Build id→content lookup for enrichment
        req_content_map: dict[str, str] = {}
        updated = 0
        # v112: backend 把一个 requirement 拆为 req-X.a / req-X.b sub-id 后，
        # per_req 的 key 可能是 sub-id。Requirement DB 仍以 parent id
        # (req-X) 为准，所以需要把 sub-id 结果聚合回 parent：
        #   - 所有 sub passed  → parent passed
        #   - 任一 sub failed → parent failed
        # 支持同时存在 parent id + sub-id 的兼容形态。
        for req in requirements:
            req_key = f"req-{req.id}"
            req_content_map[req_key] = req.content
            sub_prefix = req_key + "."
            sub_results = [
                per_req[k]
                for k in per_req.keys()
                if (k == req_key or k.startswith(sub_prefix))
                and isinstance(per_req[k], dict)
            ]
            if not sub_results:
                continue
            any_failed = any(r.get("passed") is False for r in sub_results)
            all_passed = all(r.get("passed") for r in sub_results)
            if any_failed:
                new_status = "failed"
            elif all_passed:
                new_status = "passed"
            else:
                # Mixed / missing data — treat as failed to surface issue
                new_status = "failed"
            if req.status != new_status:
                req.status = new_status
                req.save(update_fields=["status"])
                updated += 1

        # Enrich per_requirement with original content
        for rid, rdata in per_req.items():
            if isinstance(rdata, dict) and rid in req_content_map:
                rdata["content"] = req_content_map[rid]

        # Persist enriched acceptance_map back to DB
        execution_round.acceptance_map = acceptance
        execution_round.save(update_fields=["acceptance_map"])

        if updated:
            logger.info(
                "Updated %d requirement statuses for project %s",
                updated, project.id,
            )
    except Exception as exc:
        logger.warning("Failed to update requirement statuses: %s", exc)


def _reset_requirements_for_round(project, requirement_model, round_model):
    """Re-activate the requirements this round should actually work on.

    First rounds (and any project without a completed round behind it)
    resurrect both ``passed`` and ``failed`` requirements — nothing is
    restored into the workspace, so everything must be built.

    Continuation rounds resurrect ``failed`` only: passed work already
    exists in the restored repos, and re-activating it makes the planner
    treat the entire delivered backlog as fresh work, starving the
    round's actual new requirement (project 800 round 5).

    Args:
        project (`api.models.Project`):
            Project owning the conversation whose requirements are reset.
        requirement_model (`type`):
            The ``Requirement`` model class (passed in to keep this
            module import-light).
        round_model (`type`):
            The ``ExecutionRound`` model class.

    Returns:
        `int`:
            Number of requirement rows re-activated.
    """
    from execution.requirement_scope import requirement_scope_statuses

    is_continuation = round_model.objects.filter(
        project=project,
        status="completed",
    ).exists()
    scope_statuses = requirement_scope_statuses(
        project,
        requirement_model,
        round_model,
    )
    rows = requirement_model.objects.filter(
        conversation_id=project.main_conversation_id,
    )
    reset = rows.filter(status__in=scope_statuses).exclude(
        status="active",
    ).update(status="active")

    if is_continuation and "passed" in scope_statuses:
        logger.warning(
            "[requirements] continuation work set was empty for project "
            "%s — fell back to full reset (%d rows)", project.id, reset,
        )
    else:
        logger.info(
            "[requirements] reset scope=%s (continuation=%s) for project "
            "%s — %d rows",
            scope_statuses,
            is_continuation,
            project.id,
            reset,
        )
    return reset


def _deduct_ecs_cost(execution_round) -> None:
    """Deduct ECS Fargate container cost from the tenant's wallet.

    Supports incremental billing: only charges for the period since
    ``ecs_last_billed_at`` (or ``started_at`` on first bill).
    Called both at container completion and by the periodic billing task.
    """
    from decimal import Decimal

    from django.conf import settings as django_settings
    from django.utils import timezone

    if not execution_round.started_at:
        return

    # Determine the unbilled window
    billing_start = execution_round.ecs_last_billed_at or execution_round.started_at
    billing_end = execution_round.completed_at or timezone.now()
    unbilled_seconds = (billing_end - billing_start).total_seconds()

    if unbilled_seconds <= 0:
        return

    # Resolve actual ContainerGroup shape recorded at launch time.
    # Falls back to single-container default for legacy rounds whose
    # ecs_context predates the vcpu/memory_gb fields.
    _ecs_ctx = execution_round.ecs_context or {}
    total_vcpu = float(_ecs_ctx.get("total_vcpu") or 4.0)
    total_memory_gb = float(_ecs_ctx.get("total_memory_gb") or 16.0)

    # Calculate cost
    override = getattr(django_settings, "ECS_COST_PER_HOUR_CNY", Decimal("0"))
    if override and override > 0:
        cost_cny = float(override) * unbilled_seconds / 3600
    else:
        from agentscope.observability._pricing import calculate_ecs_cost

        cost_cny = calculate_ecs_cost(
            unbilled_seconds, total_vcpu, total_memory_gb,
        )

    if cost_cny <= 0:
        return

    try:
        from tenants.wallet import deduct_for_usage

        cost_decimal = Decimal(str(round(cost_cny, 6)))
        minutes = round(unbilled_seconds / 60, 1)

        deduct_for_usage(
            tenant=execution_round.tenant,
            amount=cost_decimal,
            execution_round=execution_round,
            description=(
                f"ECI container: {minutes}min, "
                f"{total_vcpu:.0f}vCPU+{total_memory_gb:.0f}GB, "
                f"¥{cost_decimal:.4f}"
            ),
        )

        # Advance billing checkpoint
        execution_round.ecs_last_billed_at = billing_end
        execution_round.save(update_fields=["ecs_last_billed_at"])

        logger.info(
            "ECS cost deducted for execution %s: ¥%.4f (%s min)",
            execution_round.id, cost_cny, minutes,
        )
    except Exception:
        logger.exception(
            "Failed to deduct ECS cost for execution %s",
            execution_round.id,
        )


def _save_acceptance_report_artifact(execution_round, acceptance: dict) -> None:
    """Create ExecutionArtifact for the acceptance report if uploaded to S3.

    The container uploads a Markdown report to S3 and stores the key in
    ``acceptance["report_s3_key"]``.  This function creates a DB record
    so the serializer can find it via ``file_path__startswith='reports/acceptance_report_'``.
    """
    report_s3_key = acceptance.get("report_s3_key", "")
    if not report_s3_key:
        return

    from execution.models import ExecutionArtifact

    # file_path must start with "reports/acceptance_report_" to match serializer
    file_path = report_s3_key.split("/reports/")[-1] if "/reports/" in report_s3_key else ""
    if not file_path:
        file_path = f"reports/acceptance_report_{acceptance.get('status', 'unknown')}.md"
    else:
        file_path = f"reports/{file_path}"

    try:
        ExecutionArtifact.objects.update_or_create(
            execution_round=execution_round,
            file_path=file_path,
            defaults={
                "tenant": execution_round.tenant,
                "artifact_type": "document",
                "file_name": os.path.basename(file_path),
                "language": "markdown",
                "content": "",
                "s3_key": report_s3_key,
            },
        )
        logger.info(
            "Acceptance report artifact created: %s (s3: %s)",
            file_path, report_s3_key,
        )
    except Exception as exc:
        logger.warning("Failed to create acceptance report artifact: %s", exc)


def _trigger_delivery_analysis(execution_round) -> None:
    """Mark manifest as analyzing and dispatch async Celery task."""
    try:
        execution_round.delivery_manifest = {
            "version": 1,
            "status": "analyzing",
        }
        execution_round.save(update_fields=["delivery_manifest"])

        analyze_delivery.delay(str(execution_round.id))
        logger.info(
            "Triggered delivery analysis for round %s", execution_round.id
        )
    except Exception as exc:
        logger.warning(
            "Failed to trigger delivery analysis for round %s: %s",
            execution_round.id, exc,
        )


def _update_execution_progress(execution_round, result: dict) -> None:
    """Update ExecutionProgress model with final state.

    The SSE view uses ExecutionProgress as a polling fallback when Redis
    is unavailable. This ensures the DB reflects the final state.
    """
    from execution.models import ExecutionProgress

    try:
        progress, _ = ExecutionProgress.objects.get_or_create(
            execution_round=execution_round,
        )
        status = "completed" if result.get("success") else "failed"
        file_details = result.get("file_details", [])

        progress.current_phase = status
        # Keep existing progress on failure (don't reset to 0), set 100 on success
        progress.progress_percent = 100 if result.get("success") else max(progress.progress_percent, 1)
        progress.completed_tasks = len(file_details)
        progress.total_tasks = len(file_details)
        progress.last_event = f"execution_{status}"
        progress.last_event_data = {
            "status": status,
            "summary": result.get("summary", "")[:500],
            "total_rounds": result.get("total_rounds", 1),
        }
        progress.save()
    except Exception as exc:
        logger.warning("Failed to update ExecutionProgress: %s", exc)


def _save_delivery_artifacts(
    execution_round, file_details: list[dict],
) -> None:
    """Create ExecutionArtifact DB records for files uploaded by container.

    Args:
        execution_round: ExecutionRound model instance.
        file_details: List of dicts with keys: path, s3_key,
            size_bytes, content_hash.
    """
    from execution.models import ExecutionArtifact

    created_count = 0
    for fd in file_details:
        file_path = fd.get("path", "")
        if not file_path:
            continue

        artifact_type = _infer_artifact_type(file_path)
        language = _infer_language(file_path)
        file_name = os.path.basename(file_path)

        try:
            ExecutionArtifact.objects.update_or_create(
                execution_round=execution_round,
                file_path=file_path,
                defaults={
                    "tenant": execution_round.tenant,
                    "artifact_type": artifact_type,
                    "file_name": file_name,
                    "language": language,
                    "content": "",  # content is in S3
                    "content_hash": fd.get("content_hash", ""),
                    "size_bytes": fd.get("size_bytes", 0),
                    "s3_key": fd.get("s3_key", ""),
                    "change_type": fd.get("change_type", ""),
                    "additions": fd.get("additions", 0),
                    "deletions": fd.get("deletions", 0),
                    "author_agent_name": fd.get("author_agent_name", ""),
                },
            )
            created_count += 1
        except Exception as exc:
            logger.warning(
                "Failed to create artifact for %s: %s", file_path, exc
            )

    logger.info(
        "Created %d artifact record(s) for execution %s",
        created_count, execution_round.id,
    )


def _update_project_delivery(execution_round, result: dict) -> None:
    """Update Project phase and snapshot after successful execution.

    Args:
        execution_round: ExecutionRound model instance (with project).
        result: Container result dict.
    """
    project = execution_round.project
    if not project:
        return

    project.status = "completed"
    project.phase = "delivery"
    project.latest_execution_round_id = str(execution_round.id)

    acceptance = result.get("acceptance", {})
    file_details = result.get("file_details", [])
    outputs_summary = result.get("outputs_summary", [])

    project.execution_snapshot = {
        "execution_round_id": str(execution_round.id),
        "total_rounds": result.get("total_rounds", 1),
        "acceptance_score": acceptance.get("score", 0),
        "acceptance_status": acceptance.get("status", "unknown"),
        "file_count": len(file_details),
        "summary": result.get("summary", ""),
        "outputs_summary": outputs_summary,
        "completed_at": execution_round.completed_at.isoformat()
        if execution_round.completed_at else "",
    }

    project.save(
        update_fields=[
            "status", "phase", "latest_execution_round_id",
            "execution_snapshot",
        ]
    )
    logger.info(
        "Project %s transitioned to delivery phase", project.id
    )


def _infer_artifact_type(file_path: str) -> str:
    """Infer artifact type from file extension."""
    ext = os.path.splitext(file_path)[1].lower()
    name = os.path.basename(file_path).lower()

    if any(t in name for t in ("test", "spec", "_test.", ".test.")):
        return "test"
    if ext in (".css", ".scss", ".sass", ".less", ".styl"):
        return "style"
    if ext in (".json", ".yaml", ".yml", ".toml", ".ini", ".env"):
        return "config"
    if ext in (".md", ".txt", ".rst", ".adoc"):
        return "document"
    if ext in (".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".webp"):
        return "asset"
    if ext in (
        ".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".go",
        ".rs", ".rb", ".php", ".swift", ".kt", ".c", ".cpp",
        ".h", ".cs", ".sh", ".sql", ".html", ".vue",
    ):
        return "code"
    return "other"


def _infer_language(file_path: str) -> str:
    """Infer programming language from file extension."""
    ext = os.path.splitext(file_path)[1].lower()
    lang_map = {
        ".py": "python", ".js": "javascript", ".ts": "typescript",
        ".tsx": "typescript", ".jsx": "javascript", ".java": "java",
        ".go": "go", ".rs": "rust", ".rb": "ruby", ".php": "php",
        ".swift": "swift", ".kt": "kotlin", ".c": "c", ".cpp": "cpp",
        ".h": "c", ".cs": "csharp", ".sh": "shell", ".sql": "sql",
        ".html": "html", ".css": "css", ".scss": "scss",
        ".json": "json", ".yaml": "yaml", ".yml": "yaml",
        ".md": "markdown", ".vue": "vue",
    }
    return lang_map.get(ext, "")


# ---------------------------------------------------------------------------
# Delivery analysis
# ---------------------------------------------------------------------------


@shared_task(time_limit=120, soft_time_limit=100)
def analyze_delivery(execution_round_id: str) -> dict:
    """Analyze execution artifacts and generate user-facing delivery manifest.

    Called asynchronously after execution completes. Uses LLM to analyze
    all generated artifacts and produce a two-layer delivery manifest
    (deliverables → items).

    Args:
        execution_round_id (`str`):
            UUID of the completed ExecutionRound.

    Returns:
        `dict`:
            Result with status and deliverable count.
    """
    from execution.delivery_analyzer import DeliveryAnalyzer
    from execution.models import ExecutionRound

    try:
        execution_round = ExecutionRound.objects.select_related(
            "project",
        ).get(id=execution_round_id)
    except ExecutionRound.DoesNotExist:
        logger.warning(
            "[analyze_delivery] ExecutionRound %s not found",
            execution_round_id,
        )
        return {"status": "not_found"}

    try:
        analyzer = DeliveryAnalyzer()
        manifest = analyzer.analyze(execution_round)

        execution_round.delivery_manifest = manifest
        execution_round.save(update_fields=["delivery_manifest"])

        # Notify frontend via SSE
        _notify_delivery_analyzed(execution_round, manifest)

        return {
            "status": manifest.get("status", "unknown"),
            "deliverable_count": len(manifest.get("deliverables", [])),
        }

    except Exception as exc:
        logger.exception(
            "[analyze_delivery] Failed for round %s: %s",
            execution_round_id, exc,
        )
        # Save failed status so frontend can degrade gracefully
        execution_round.delivery_manifest = {
            "version": 1,
            "status": "failed",
            "failure_reason": "analysis_error",
            "failure_detail": str(exc)[:500],
            "deliverables": [],
        }
        execution_round.save(update_fields=["delivery_manifest"])
        return {"status": "failed", "error": str(exc)[:200]}


def _notify_delivery_analyzed(execution_round, manifest: dict) -> None:
    """Send SSE event to notify frontend that delivery analysis is done."""
    try:
        from observability.pubsub import publish_event

        publish_event(
            tenant_id=str(execution_round.tenant_id),
            event_type="delivery_manifest_ready",
            data={
                "execution_round_id": str(execution_round.id),
                "project_id": str(execution_round.project_id),
                "status": manifest.get("status", "unknown"),
                "deliverable_count": len(manifest.get("deliverables", [])),
            },
            execution_round_id=str(execution_round.id),
            project_id=str(execution_round.project_id),
        )
    except Exception as exc:
        logger.warning(
            "[analyze_delivery] SSE notification failed: %s", exc
        )


# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------


@shared_task(time_limit=120, soft_time_limit=100)
def cleanup_ecs_agents(execution_round_id: str) -> dict:
    """Clean up any remaining ECS tasks for an execution round."""
    from execution.models import ExecutionRound

    from .ecs_launcher import ECSAgentLauncher

    try:
        er = ExecutionRound.objects.get(id=execution_round_id)
    except ExecutionRound.DoesNotExist:
        return {"stopped": 0}

    ecs_context = er.ecs_context or {}
    task_arn = ecs_context.get("task_arn", "")
    if not task_arn:
        agents = ecs_context.get("agents", [])
        if not agents:
            return {"stopped": 0}
        task_arns = [
            a.get("task_arn", "") for a in agents if a.get("task_arn")
        ]
    else:
        task_arns = [task_arn]

    launcher = ECSAgentLauncher()
    stopped = 0
    for arn in task_arns:
        try:
            launcher.ecs.stop_task(
                cluster=launcher.cluster,
                task=arn,
                reason="Cleanup: execution complete",
            )
            stopped += 1
        except Exception:
            pass

    logger.info(
        "Cleanup: stopped %d task(s) for %s", stopped, execution_round_id
    )
    return {"stopped": stopped}


# ---------------------------------------------------------------------------
# Planning helpers (require Django models — must stay in Celery)
# ---------------------------------------------------------------------------


async def _build_graph_and_configs(
    project, execution_round
) -> tuple[dict, list[dict]]:
    """Build TaskGraph and extract agent configurations.

    The orchestrator's candidate pool includes both built-in agents
    and Metaso agents registered from TeamMembers (done inside
    ``build_task_graph_from_requirement`` via
    ``TaskGraphAdapter.register_team_members_as_candidates``).

    After the task graph is built, ``assigned_agent_ids`` on each node
    reference the actual ``agent_no`` of the selected candidate — which
    may be a Metaso agent like ``metaso_abc123``.  We look these IDs up
    in the candidate pool and in the DB to build rich agent configs
    instead of relying on hardcoded prompts.
    """
    from execution.hivecore_runner import (
        build_task_graph_from_requirement,
        initialize_hivecore_components_for_task,
        initialize_llm_for_task,
    )

    llm = initialize_llm_for_task()

    components = await initialize_hivecore_components_for_task(
        project=project,
        execution_round=execution_round,
        llm=llm,
    )

    requirement = execution_round.requirement_text or ""
    graph_data = build_task_graph_from_requirement(
        orchestrator=components["orchestrator"],
        task_graph_builder=components["task_graph_builder"],
        project=project,
        requirement=requirement,
    )

    # Build lookup: agent_id -> AgentProfile (from orchestrator candidates)
    orchestrator = components["orchestrator"]
    candidate_map: dict[str, object] = {
        c.agent_id: c for c in getattr(orchestrator, "_candidates", [])
    }

    # Build lookup: agent_no -> DB Agent (for Metaso profile_json)
    db_agent_map = _build_db_agent_map(project)

    # Extract unique agent configs from task graph nodes
    seen: dict[str, dict] = {}
    for node in graph_data.get("nodes", []):
        meta = node.get("metadata", {}) or {}
        agent_ids = (
            node.get("assigned_agent_ids")
            or node.get("agent_ids")
            or []
        )
        for aid in agent_ids:
            if aid in seen:
                continue

            if meta.get("is_scaffold"):
                seen[aid] = {
                    "agent_id": aid,
                    "role": "scaffold",
                    "system_prompt": _get_scaffold_prompt(requirement),
                }
                continue

            # Try candidate pool first, then DB, then fallback
            seen[aid] = _build_agent_config(
                aid, requirement, candidate_map, db_agent_map,
            )

    agent_configs = list(seen.values())

    if not agent_configs:
        agent_configs = [
            {
                "agent_id": "agent-general",
                "role": "developer",
                "system_prompt": "You are a full-stack developer.",
            }
        ]

    return graph_data, agent_configs


def _build_db_agent_map(project) -> dict:
    """Build agent_no -> profile-dict lookup from project TeamMembers.

    Phase 4 migration: source from TeamMember flat fields rather than
    joining through the (now-nullable) Agent FK. Each entry mirrors
    the Agent attributes that ``_build_agent_config`` reads —
    ``id`` / ``name`` / ``duty`` / ``template`` / ``source_type`` /
    ``tags`` / ``domains`` / ``profile_json`` — so the consumer doesn't
    care whether the source row is an Agent or a TeamMember.
    """
    result: dict[str, dict] = {}
    try:
        for tm in project.team_members.select_related("agent").all():
            # FK fallback for rows that bypassed confirm_team's shadow
            # write (legacy / tests / scripts).
            a = tm.agent
            key = tm.agent_no or (a.agent_no if a else "") or ""
            if not key:
                continue
            result[key] = {
                "id": tm.agent_id,  # legacy field; may be None post-Phase-5
                "name": tm.agent_name or (a.name if a else "") or "",
                "duty": tm.duty or (a.duty if a else "") or "",
                "template": tm.template or (getattr(a, "template", "") if a else "") or "",
                "source_type": tm.source_type or (a.source_type if a else "") or "",
                "tags": list(tm.tags or (a.tags if a else None) or []),
                "domains": list(tm.domains or (a.domains if a else None) or []),
                "profile_json": dict(tm.profile_json or (a.profile_json if a else None) or {}),
            }
    except Exception as e:
        logger.warning("Failed to build DB agent map: %s", e)
    return result


def _build_agent_config(
    agent_id: str,
    requirement: str,
    candidate_map: dict,
    db_agent_map: dict,
) -> dict:
    """Build a single agent config from the best available source.

    Priority:
    1. DB Agent with profile_json (Metaso agents have LLM-crafted prompts)
    2. Orchestrator candidate metadata (has duty/detail from agent market)
    3. Hardcoded fallback via _agent_id_to_role / _get_agent_prompt
    """
    config: dict = {"agent_id": agent_id}

    db_agent = db_agent_map.get(agent_id)
    candidate = candidate_map.get(agent_id)

    # --- From TeamMember-derived profile dict (Phase 4) ---
    if db_agent:
        # ``db_agent`` is now a dict built by _build_db_agent_map from
        # TeamMember flat fields. Same field names as the legacy Agent
        # attributes, just dict access.
        profile = db_agent.get("profile_json") or {}
        config["db_agent_id"] = db_agent.get("id")
        config["source_type"] = db_agent.get("source_type") or "predefined"
        config["tags"] = db_agent.get("tags") or []
        config["domains"] = db_agent.get("domains") or []
        config["role"] = db_agent.get("duty") or _agent_id_to_role(agent_id)
        config["template"] = db_agent.get("template") or ""

        # Metaso agents: use their LLM-generated system_prompt
        metaso_prompt = profile.get("system_prompt", "")
        if db_agent.get("source_type") == "metaso" and metaso_prompt:
            search_query = profile.get("search_query", "")
            if search_query:
                config["search_query"] = search_query
            config["system_prompt"] = metaso_prompt
            logger.info(
                "Agent config for '%s': using Metaso profile from TM %s (%s)",
                agent_id, db_agent.get("id"), db_agent.get("name"),
            )
            return config

    # --- From orchestrator candidate metadata ---
    if candidate:
        meta = getattr(candidate, "metadata", {}) or {}
        config.setdefault("role", meta.get("duty") or _agent_id_to_role(agent_id))
        detail = meta.get("detail", "")
        if detail:
            config["system_prompt"] = detail
            return config

    # --- Fallback: hardcoded role-based prompt ---
    role = config.get("role") or _agent_id_to_role(agent_id)
    config["role"] = role
    config["system_prompt"] = _get_agent_prompt(role, requirement)
    return config


def _build_agent_base_env(
    env_dict: dict,
    llm_config: dict,
) -> dict[str, str]:
    """Build the base env vars shared by all agent sidecar containers.

    Per-project LLM overrides: when ``Project.llm_config`` provides
    values, they take precedence over the worker-process env.  Without
    this, a project switching to e.g. vapeur claude-sonnet-4-6 gets the
    right anthropic_*_url/key (via ORCHESTRATOR_CONFIG_B64) but agent
    containers still receive backend env's
    SANDBOX_CLAUDE_CODE_MODEL=qwen3.5-plus and SANDBOX_ANTHROPIC_*, so
    claude-code CLI sends model=qwen3.5-plus to vapeur and gets 403
    permission_error for every call (silently 0-char output).

    Args:
        env_dict (`dict`):
            The orchestrator container's env var map (already includes
            CODE_BUNDLE_URL / MCP_CONFIG when configured).
        llm_config (`dict`):
            Per-project LLM override config (``Project.llm_config``).

    Returns:
        `dict[str, str]`:
            Env vars to inject into every agent sidecar container.
    """
    agent_base_env = {
        "ANTHROPIC_API_KEY": (
            llm_config.get("anthropic_api_key")
            or env_dict.get("ANTHROPIC_API_KEY")
            or os.environ.get("ANTHROPIC_API_KEY", "")
        ),
        "ANTHROPIC_BASE_URL": (
            llm_config.get("anthropic_base_url")
            or env_dict.get("ANTHROPIC_BASE_URL")
            or os.environ.get("ANTHROPIC_BASE_URL", "")
        ),
        "ANTHROPIC_AUTH_TOKEN": (
            llm_config.get("anthropic_auth_token")
            or env_dict.get("ANTHROPIC_AUTH_TOKEN")
            or os.environ.get("ANTHROPIC_AUTH_TOKEN", "")
        ),
    }
    agent_base_env["CLAUDE_CODE_MODEL"] = (
        llm_config.get("model")
        or os.environ.get("SANDBOX_CLAUDE_CODE_MODEL", "")
    )
    agent_base_env["CLAUDE_CODE_MAX_TURNS"] = "0"
    agent_base_env["CLAUDE_CODE_TASK_TIMEOUT"] = os.environ.get(
        "CLAUDE_CODE_TASK_TIMEOUT", "",
    )
    agent_base_env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    # Sidecars validate deterministic confirmation tokens against their
    # own round id; omitting this would make the binding optional.
    if env_dict.get("EXECUTION_ROUND_ID"):
        agent_base_env["EXECUTION_ROUND_ID"] = env_dict[
            "EXECUTION_ROUND_ID"
        ]
    # Cap Node.js heap to 4 GB so bundler runs (vite/webpack/rollup)
    # don't swing wildly into OOM; leaves the rest of the 8 GiB for
    # native fs/io and child processes. Language-agnostic: Python/
    # Go/etc. ignore this env var.
    agent_base_env["NODE_OPTIONS"] = "--max-old-space-size=4096"
    # Share CODE_BUNDLE_URL so agent containers can hot-update too
    if env_dict.get("CODE_BUNDLE_URL"):
        agent_base_env["CODE_BUNDLE_URL"] = env_dict["CODE_BUNDLE_URL"]
    # MCP servers (multimodal image/video/audio, metaso search) must
    # reach agent sidecars, not just the orchestrator: the sidecar's
    # ClaudeRunner._build_mcp_config reads MCP_CONFIG from its own
    # container env and merges it into --mcp-config for every task
    # run.  Without this, agents see no mcp__multimodal__* tools and
    # fall back to placeholder assets.
    if env_dict.get("MCP_CONFIG"):
        agent_base_env["MCP_CONFIG"] = env_dict["MCP_CONFIG"]
    return agent_base_env


def _build_mcp_config(execution_round_id: str = "") -> str:
    """Build MCP server config JSON for the container.

    Currently includes the Metaso search MCP server and the MiniMax
    multimodal MCP server (image/video/audio generation).  The returned
    JSON string is written to ``/home/node/.claude/settings.json`` by
    ``start.sh`` so that all Claude Code agents inside the container
    can use these tools.

    Args:
        execution_round_id: UUID of the ExecutionRound.  Required for
            generating the HMAC token used by the multimodal MCP server.

    Returns:
        JSON string of the MCP config, or empty string if no servers.
    """
    mcp_servers: dict = {}

    metaso_api_key = os.environ.get("METASO_API_KEY", "")
    if metaso_api_key:
        mcp_servers["mcp-metaso"] = {
            "command": "python3",
            "args": ["-m", "mcp_metaso", "server"],
            "env": {"METASO_API_KEY": metaso_api_key},
        }

    # MiniMax multimodal MCP (text_to_image, generate_video, text_to_audio, etc.)
    if execution_round_id:
        from execution.mcp_token import generate_mcp_token

        token = generate_mcp_token(execution_round_id)
        from django.conf import settings as django_settings

        backend_url = os.environ.get(
            "BACKEND_URL",
            getattr(django_settings, "BACKEND_PUBLIC_URL", "https://mainapi.yisuitec.com"),
        )
        mcp_servers["multimodal"] = {
            "type": "http",
            "url": f"{backend_url}/mcp?token={token}",
        }

    if not mcp_servers:
        return ""

    return json.dumps({"mcpServers": mcp_servers}, ensure_ascii=False)


def _agent_id_to_role(agent_id: str) -> str:
    """Convert an agent ID to a role name."""
    role = agent_id.lower()
    for suffix in ("_agent", "-agent", "_specialist", "-specialist"):
        role = role.replace(suffix, "")
    role = role.rstrip("_-0123456789")
    return role or "developer"


def _get_scaffold_prompt(requirement: str) -> str:
    """Generate a system prompt for the scaffold agent."""
    return (
        "You are a project planner. Your job is to analyze the "
        "requirements and output a **collaboration specification** "
        "in plain text.\n\n"
        "IMPORTANT: Do NOT produce final deliverables yourself. Your "
        "output is a text document that will be forwarded to other "
        "agents as their working guide. Each agent works on its own "
        "git branch and can see your committed files on the main "
        "branch, plus your text output.\n\n"
        "Your specification must include:\n"
        "1. Requirement analysis — project type and key decisions\n"
        "2. Deliverable structure — overall layout of the final output\n"
        "3. Task assignment — which agent produces which parts, with "
        "NO overlaps between agents\n"
        "4. Collaboration conventions — interfaces, naming, style, and "
        "constraints that all agents must follow\n\n"
        "Be precise and actionable. Other agents will follow your spec "
        "to produce their parts independently."
    )


def _get_agent_prompt(role: str, requirement: str) -> str:
    """Generate a system prompt for an agent based on its role."""
    role_prompts = {
        "backend": (
            "You are a backend engineer. Write clean, well-tested code "
            "using Python, Django, or FastAPI. Focus on API design, "
            "database models, and business logic."
        ),
        "frontend": (
            "You are a frontend engineer. Write clean TypeScript/React "
            "code with modern best practices. Focus on UI components, "
            "state management, and responsive design."
        ),
        "qa": (
            "You are a QA engineer. Write comprehensive tests, review "
            "code quality, and validate requirements are met."
        ),
        "devops": (
            "You are a DevOps engineer. Write Dockerfiles, CI/CD "
            "pipelines, and infrastructure-as-code."
        ),
    }
    return role_prompts.get(role, f"You are a {role} developer.")


def _collect_team_members(project) -> list[dict]:
    """Collect team member metadata for container context.

    Returns:
        List of dicts with agent info from the project's TeamMembers.
    """
    result = []
    try:
        for tm in project.team_members.select_related("agent").all():
            # Phase 4: read flat fields off TeamMember; fall through to
            # the Agent FK for legacy rows that pre-date confirm_team's
            # shadow-write (and for tests / scripts that bypass
            # confirm_team and create TeamMember directly).
            if not tm.agent_no and not tm.agent_id:
                continue
            # P-G.1: TeamMember.persona is a short id (max 64 chars);
            # resolve to full markdown text here so multi_container's
            # AGENT_PERSONA env carries content the sidecar can render
            # directly (executor._build_prompt prepends "## Persona\n\n"
            # to whatever text we set).
            from orchestration.persona_registry import resolve_persona

            _persona_id = getattr(tm, "persona", "") or ""
            _persona_text = resolve_persona(_persona_id)

            # FK fallback: pull from tm.agent.X when the flat field is
            # empty (legacy rows / direct ORM creates).
            a = tm.agent  # may be None
            _agent_no = tm.agent_no or (a.agent_no if a else "") or ""
            _agent_name = tm.agent_name or (a.name if a else "") or ""
            _duty = tm.duty or (a.duty if a else "") or ""
            _template = tm.template or (getattr(a, "template", "") if a else "") or ""
            _source_type = tm.source_type or (a.source_type if a else "") or "predefined"
            _tags = list(tm.tags or (a.tags if a else None) or [])
            _domains = list(tm.domains or (a.domains if a else None) or [])
            _profile_json = dict(tm.profile_json or (a.profile_json if a else None) or {})

            entry = {
                "agent_id": _agent_no or str(tm.agent_id or tm.id),
                "db_agent_id": tm.agent_id,  # may be None post-Phase-5
                "name": _agent_name,
                "role": tm.role or _duty,
                "template": _template,
                # P-G.1: persona text (resolved from id via persona_registry).
                # Empty string when user has not chosen one in 装配 UI yet,
                # or when the registry no longer ships the id.
                "persona": _persona_text,
                "persona_id": _persona_id,  # used by _launch_orchestrator_eci to inject AGENT_PERSONA_ID/_BODY
                "source_type": _source_type,
                "tags": _tags,
                "domains": _domains,
            }
            if _source_type == "metaso" and _profile_json:
                entry["profile"] = _profile_json
            # Phase 6: base_skills_md mirrored onto TeamMember. Fall
            # back to the FK only for legacy rows where 0062 backfill
            # was a no-op (e.g. tm.base_skills_md was already set).
            base_skills_md = (
                tm.base_skills_md
                or (getattr(tm.agent, "base_skills_md", "") if tm.agent_id else "")
            )
            if base_skills_md:
                entry["base_skills_md"] = base_skills_md
            result.append(entry)
    except Exception as e:
        logger.warning("Failed to collect team members: %s", e)
    return result


def _build_dept_config(split_result: dict) -> dict:
    """Convert domain splitter output to container config format.

    Adds auto-generated dept_manager_id and qa_agent_id for each department.
    Also adds a total_qa_agent_id.

    Args:
        split_result (`dict`):
            Output from domain_splitter.split_into_departments().
            Contains 'departments' list and 'cross_domain_deps' list.

    Returns:
        `dict`:
            Dict with 'departments' (enriched), 'cross_domain_deps', and
            'total_qa_agent_id'.
    """
    import re

    departments = []
    for dept in split_result.get("departments", []):
        dept_name = dept["name"]
        # Create safe slug from name for IDs
        safe_name = dept_name.replace(" ", "-").lower()
        # Remove non-ascii / non-word characters for ID safety
        safe_name = re.sub(r"[^\w-]", "", safe_name) or f"dept-{len(departments)}"

        enriched = {
            **dept,
            "dept_manager_id": f"dept-mgr-{safe_name}",
            "qa_agent_id": f"qa-dept-{safe_name}",
        }
        departments.append(enriched)

    return {
        "departments": departments,
        "cross_domain_deps": split_result.get("cross_domain_deps", []),
        "total_qa_agent_id": "qa-total",
    }


def _collect_requirements_data(project) -> list[dict]:
    """Collect structured requirements for topology visualization."""
    result: list[dict] = []
    try:
        conv = getattr(project, "main_conversation", None)
        if not conv:
            return result
        for req in conv.requirements.prefetch_related(
            "delivery_standards"
        ).order_by("created_at"):
            ds_list = [
                {"content": ds.content}
                for ds in req.delivery_standards.order_by("order")
            ]
            result.append({
                "id": req.id,
                "type": req.type,
                "content": req.content,
                "delivery_standards": ds_list,
            })
    except Exception as e:
        logger.warning("Failed to collect requirements data: %s", e)
    return result


def _collect_project_files(project) -> list[dict]:
    """Collect user-uploaded files associated with this project.

    Two sources are merged:

    1. ``File`` records bound to the project (workspace uploads) with
       content_status='ready' or 'uploaded'.
    2. Files attached to messages in the project's main conversation
       (chat uploads).  These are linked via ``MessageAttachment`` and
       typically have ``project=None``; binary files (images) often
       carry ``content_status='failed'`` because text extraction does
       not apply, yet the raw url/s3_key is downloadable — so they are
       gated on having a URL instead of on extraction status.  Round
       797 regression: user product photos silently never reached
       ``/workspace/shared/references/`` and agents fabricated
       replacement products.

    Returns:
        List of dicts with file metadata and S3 URL for container
        download.
    """
    from api.models import File

    files = list(
        File.objects.filter(
            project=project,
            content_status__in=["ready", "uploaded"],
        ).order_by("-created_at")[:50]  # cap to avoid huge payloads
    )

    conversation = project.main_conversation
    if conversation is not None:
        seen_ids = {f.id for f in files}
        chat_files = (
            File.objects.filter(
                message_attachments__message__conversation=conversation,
            )
            .exclude(url="", s3_key="")
            .order_by("-created_at")
            .distinct()[:50]
        )
        for f in chat_files:
            if f.id not in seen_ids:
                seen_ids.add(f.id)
                files.append(f)

    result = []
    for f in files[:50]:
        entry: dict = {
            "name": f.name,
            "file_type": f.file_type,
            "url": f.url or "",
            "size": f.size,
        }
        # Include extracted text / summary if available
        if f.extracted_text:
            entry["extracted_text"] = f.extracted_text[:5000]
        if f.content_summary:
            entry["content_summary"] = f.content_summary[:2000]
        result.append(entry)

    return result


def _collect_design_sessions(project) -> list[dict]:
    """Collect design session prototypes for this project.

    Waits for sessions that are still generating (up to 120s) so containers
    have complete prototypes available.

    Returns:
        List of dicts with design session metadata and S3 keys
        for the EPGZ files.
    """
    import time

    from api.models import DesignSession

    sessions = list(
        DesignSession.objects.filter(
            project=project,
            status__in=["active", "completed", "generating", "background", "stopped"],
        ).order_by("-updated_at")[:10]
    )

    # Wait for any in-progress sessions to finish (poll every 5s, max 120s)
    in_progress_ids = [
        s.id for s in sessions if s.status in ("generating", "background", "active")
    ]
    if in_progress_ids:
        logger.info(
            "[design_collect] Waiting for %d in-progress sessions: %s",
            len(in_progress_ids),
            in_progress_ids,
        )
        deadline = time.time() + 120
        while time.time() < deadline and in_progress_ids:
            time.sleep(5)
            still_running = list(
                DesignSession.objects.filter(
                    id__in=in_progress_ids,
                    status__in=["generating", "background", "active"],
                ).values_list("id", flat=True)
            )
            in_progress_ids = still_running
        if in_progress_ids:
            logger.warning(
                "[design_collect] Timed out waiting for sessions: %s",
                in_progress_ids,
            )
        # Re-fetch to get updated status
        sessions = list(
            DesignSession.objects.filter(
                project=project,
                status__in=["active", "completed", "generating", "background", "stopped"],
            ).order_by("-updated_at")[:10]
        )

    result = []
    for s in sessions:
        # Skip stopped sessions without EPGZ (incomplete prototype is useless)
        if s.status == "stopped" and not s.epgz_s3_key:
            continue

        state = s.current_state or {}
        pages = state.get("pages", [])
        entry: dict = {
            "session_id": str(s.id),
            "status": s.status,
            "is_partial": s.status in ("stopped", "generating", "background"),
            "epgz_s3_key": s.epgz_s3_key or "",
            "page_count": len(pages),
            "page_names": [p.get("name", "") for p in pages[:20]],
        }
        # Include a compact state summary for agent context
        summary = s.get_state_summary()
        if summary:
            entry["state_summary"] = summary

        # Collect image element URLs so agents can use AI-generated images
        elements = state.get("elements", {})
        image_assets = []
        for eid, elem in elements.items():
            if elem.get("type") == "image" and elem.get("imageUrl"):
                image_assets.append({
                    "element_id": eid,
                    "url": elem["imageUrl"],
                    "placeholder": elem.get("placeholder", "")[:100],
                    "width": elem.get("w"),
                    "height": elem.get("h"),
                })
        if image_assets:
            entry["image_assets"] = image_assets

        result.append(entry)

    return result


def _generate_internal_token(
    execution_round_id: str, tenant_id: str
) -> str:
    """Generate a short-lived internal service token for container→API auth.

    Uses Django's signing framework to create a signed, time-limited token
    that the container can use to authenticate API requests.

    Args:
        execution_round_id: The execution round UUID.
        tenant_id: The tenant UUID.

    Returns:
        Signed token string.
    """
    from django.core import signing

    payload = {
        "type": "internal_service",
        "execution_round_id": execution_round_id,
        "tenant_id": tenant_id,
    }
    # Token valid for 2 hours (containers shouldn't run longer)
    return signing.dumps(payload, salt="hivecore-internal-api")


def _get_acceptance_llm_config() -> dict:
    """Get LLM config for acceptance validation (e.g. SiliconFlow Kimi).

    Falls back to sandbox config if acceptance-specific secret is not set.
    """
    try:
        from agentscope.scripts._llm_config import get_acceptance_llm_config
        raw = get_acceptance_llm_config()
    except Exception:
        logger.warning("Failed to load acceptance LLM config")
        return {}

    config = {}
    if raw.get("ANTHROPIC_API_KEY"):
        config["anthropic_api_key"] = raw["ANTHROPIC_API_KEY"]
    if raw.get("ANTHROPIC_BASE_URL"):
        config["anthropic_base_url"] = raw["ANTHROPIC_BASE_URL"]
    if raw.get("ANTHROPIC_AUTH_TOKEN"):
        config["anthropic_auth_token"] = raw["ANTHROPIC_AUTH_TOKEN"]
    if raw.get("CLAUDE_CODE_MODEL"):
        config["model"] = raw["CLAUDE_CODE_MODEL"]
    if raw.get("SCORING_MODEL"):
        config["scoring_model"] = raw["SCORING_MODEL"]
    return config


def _get_llm_config(project) -> dict:
    """Extract LLM configuration for agent containers.

    Priority: project-level config > AWS Secret (sandbox-llm) > env vars.

    The project-level override supports two shapes:

    1. **Single profile** — dict with ``base_url`` / ``api_key`` / ``model``:

        .. code-block:: python

            {"base_url": "...", "api_key": "...", "model": "deepseek-v4-pro"}

    2. **Multi-profile** — ``{"active": "<name>", "profiles": {<name>: {...}}}``.
       The active profile is resolved and its fields used. Inactive profiles
       are preserved in DB, so switching is just changing the ``active`` key
       — no config loss, no need to re-paste API keys.
    """
    config = {}

    # 1. Project-level override (if the model has this field)
    project_config = getattr(project, "llm_config", None) or {}
    if isinstance(project_config, dict):
        # Multi-profile shape: pick the active one.
        if (
            "profiles" in project_config
            and isinstance(project_config.get("profiles"), dict)
        ):
            active_name = project_config.get("active", "")
            profile = (
                project_config["profiles"].get(active_name, {})
                if active_name
                else {}
            )
        else:
            # Single-profile shape (legacy / simple use)
            profile = project_config

        if isinstance(profile, dict):
            if profile.get("api_key"):
                config["anthropic_api_key"] = profile["api_key"]
            if profile.get("base_url"):
                config["anthropic_base_url"] = profile["base_url"]
            if profile.get("model"):
                config["model"] = profile["model"]
            # Optional: separate auth_token for providers that use it
            # (e.g. DashScope uses both API_KEY and AUTH_TOKEN).
            if profile.get("auth_token"):
                config["anthropic_auth_token"] = profile["auth_token"]

    if config:
        return config

    # 2. AWS Secret (same source as ECS sandbox containers)
    try:
        from agentscope.scripts._llm_config import get_sandbox_llm_config
        sandbox = get_sandbox_llm_config()
        if sandbox.get("ANTHROPIC_API_KEY"):
            config["anthropic_api_key"] = sandbox["ANTHROPIC_API_KEY"]
        if sandbox.get("ANTHROPIC_BASE_URL"):
            config["anthropic_base_url"] = sandbox["ANTHROPIC_BASE_URL"]
        if sandbox.get("ANTHROPIC_AUTH_TOKEN"):
            config["anthropic_auth_token"] = sandbox["ANTHROPIC_AUTH_TOKEN"]
        # Container-specific model override (LLMConfig 'container_agent'
        # row > CONTAINER_AGENT_MODEL env > sandbox CLAUDE_CODE_MODEL).
        from agentscope.scripts._llm_config import _load_db_config

        container_db = _load_db_config("container_agent") or {}
        container_model = (
            container_db.get("model")
            or os.environ.get("CONTAINER_AGENT_MODEL", "")
        )
        if container_model:
            config["model"] = container_model
        elif sandbox.get("CLAUDE_CODE_MODEL"):
            config["model"] = sandbox["CLAUDE_CODE_MODEL"]
    except Exception:
        logger.warning("Failed to load sandbox LLM config, falling back to env vars")

    # 3. Env var fallback
    if "anthropic_api_key" not in config:
        config["anthropic_api_key"] = os.environ.get(
            "ANTHROPIC_API_KEY", ""
        )
    if "anthropic_base_url" not in config:
        base_url = os.environ.get("ANTHROPIC_BASE_URL", "")
        if base_url:
            config["anthropic_base_url"] = base_url
    if "model" not in config:
        model = os.environ.get(
            "CLAUDE_CODE_MODEL",
            os.environ.get("ZHIPU_ANTHROPIC_MODEL", ""),
        )
        if model:
            config["model"] = model

    auth_token = os.environ.get("ANTHROPIC_AUTH_TOKEN", "")
    if auth_token and "anthropic_auth_token" not in config:
        config["anthropic_auth_token"] = auth_token

    return config


# ---------------------------------------------------------------------------
# Periodic ECS billing
# ---------------------------------------------------------------------------


@shared_task(bind=True, max_retries=0, time_limit=120)
def bill_running_ecs_containers(self) -> dict:
    """Periodic task: bill all running ECS containers incrementally.

    Finds ExecutionRounds with active containers (running status, has
    ecs_context) and deducts cost for the period since last billing.

    Returns:
        dict with billing summary.
    """
    from execution.models import ExecutionRound

    # waiting_user rounds bill identically: container time is container
    # time whether the agent is working or parked on a confirmation —
    # one function, one rate, one checkpoint (ecs_last_billed_at), so
    # the running ⇄ waiting transitions can never double-charge.
    active_rounds = ExecutionRound.objects.select_related("tenant").filter(
        status__in=("running", "waiting_user"),
        ecs_context__isnull=False,
        started_at__isnull=False,
    )

    billed = 0
    errors = 0
    for er in active_rounds:
        try:
            _deduct_ecs_cost(er)
            billed += 1
        except Exception:
            logger.exception(
                "Periodic ECS billing failed for execution %s", er.id,
            )
            errors += 1

    if billed or errors:
        logger.info(
            "Periodic ECS billing: %d billed, %d errors", billed, errors,
        )

    return {"billed": billed, "errors": errors}


# ---------------------------------------------------------------------------
# Phase B Track C: skill quality evaluation (Section 6.4)
# ---------------------------------------------------------------------------

@shared_task(bind=True, max_retries=3, default_retry_delay=60, time_limit=120, soft_time_limit=100)
def evaluate_skill_release_task(self, skill_release_id: int):
    """Run LLM-as-judge quality evaluation and promote tier if passing.

    Idempotent: skips if SkillRelease.tier is no longer experimental.
    """
    import logging
    from django.utils import timezone
    from execution.models import SkillRelease
    from orchestration.composer.skill_judge import run_quality_judge_sync

    logger = logging.getLogger(__name__)

    try:
        rel = SkillRelease.objects.get(id=skill_release_id)
    except SkillRelease.DoesNotExist:
        logger.warning('[evaluate-skill] %s not found, skipping', skill_release_id)
        return

    if rel.tier != SkillRelease.Tier.EXPERIMENTAL:
        logger.info(
            '[evaluate-skill] %s already %s, skip', rel.name, rel.tier,
        )
        return

    try:
        score, reason = run_quality_judge_sync(rel)
    except Exception as exc:  # noqa: BLE001
        logger.warning('[evaluate-skill] judge errored on %s: %s', rel.name, exc)
        raise self.retry(exc=exc)

    rel.quality_score = score
    rel.evaluated_at = timezone.now()
    if score >= 0.6:
        rel.evaluation_failure = ''
        rel.save(update_fields=['quality_score', 'evaluated_at', 'evaluation_failure'])
        rel.promote(to_tier=SkillRelease.Tier.BETA)
        logger.info(
            '[evaluate-skill] %s promoted to beta (score=%.2f)', rel.name, score,
        )
    else:
        rel.evaluation_failure = reason
        rel.save(update_fields=['quality_score', 'evaluated_at', 'evaluation_failure'])
        logger.info(
            '[evaluate-skill] %s failed: score=%.2f reason=%s',
            rel.name, score, reason,
        )


@shared_task(
    bind=True,
    max_retries=2,
    default_retry_delay=120,
    time_limit=600,
    soft_time_limit=500,
)
def run_skill_test_task(self, session_id: str, scenario_count: int = 3):
    """Run multi-scenario test for a SkillCreatorSession's draft (G2).

    Steps:
        1. Resolves the session's draft → creates a temp SkillRelease
           (or reuses if already published).
        2. Auto-generates ``scenario_count`` scenarios via LLM.
        3. Runs multi-scenario test (3 attempts each).
        4. Writes aggregated report to ``session.test_run_summary``.
        5. Transitions ``session.status`` to ``TEST_DONE``.

    Args:
        session_id (`str`):
            UUID of the :class:`SkillCreatorSession` to test.
        scenario_count (`int`, optional):
            Number of scenarios to auto-generate (defaults to 3).
    """
    from execution.models import SkillCreatorSession, SkillRelease
    from orchestration._coupling_estimator import _llm_client_and_model
    from orchestration.composer.skill_scenario_test import (
        auto_generate_scenarios_for_skill,
        run_multi_scenario_test,
    )

    try:
        session = SkillCreatorSession.objects.get(id=session_id)
    except SkillCreatorSession.DoesNotExist:
        logger.warning('[run-skill-test] session %s not found', session_id)
        return

    if session.status not in (
        SkillCreatorSession.Status.TESTING,
        SkillCreatorSession.Status.DRAFT_READY,
    ):
        logger.info(
            '[run-skill-test] session %s in status %s — skip',
            session_id, session.status,
        )
        return

    # Create a draft SkillRelease for testing (experimental tier)
    md = session.draft_metadata or {}
    skill_name = md.get('name')
    if not skill_name or not session.draft_skill_md_body:
        logger.warning('[run-skill-test] session %s draft incomplete', session_id)
        return

    rel, _ = SkillRelease.objects.get_or_create(
        name=skill_name,
        version=f'wizard-{str(session_id)[:8]}',
        defaults={
            'oss_key': f'skills/{skill_name}/wizard-{str(session_id)[:8]}.tar.gz',
            'hivecore_type': md.get('hivecore_type', 'knowledge'),
            'hivecore_tier': 'workshop',
            'for_templates': md.get('for_templates') or [],
            'description': session.draft_skill_md_body,
            'description_short': md.get('description_short', ''),
            'is_current': False,  # not published yet
            'is_public': False,
            'tier': 'experimental',
            'author_user': session.user,
            'created_by_tenant': session.tenant,
        },
    )

    try:
        client, model = _llm_client_and_model()
        scenarios = auto_generate_scenarios_for_skill(
            rel, llm_client=client, llm_model=model, count=scenario_count,
        )
        report = run_multi_scenario_test(
            skill_release=rel, scenarios=scenarios,
            llm_client=client, llm_model=model,
        )
        session.test_run_summary = report
        session.status = SkillCreatorSession.Status.TEST_DONE
        session.save(update_fields=['test_run_summary', 'status'])
        logger.info(
            '[run-skill-test] %s done, pass_rate=%.2f',
            session_id, report.get('pass_rate', 0),
        )
    except Exception as exc:
        logger.exception('[run-skill-test] failed for %s', session_id)
        raise self.retry(exc=exc)


@shared_task(bind=True, time_limit=1800, soft_time_limit=1600)
def daily_skill_evaluation_task(self, target_date: str | None = None):
    """Daily rollup of skill adoption records into ``SkillDailyMetric``.

    Roadmap §3.3 G3 cold-start D4. Aggregates the previous day's
    :class:`execution.models.SkillAdoptionRecord` rows per skill into
    :class:`execution.models.SkillDailyMetric` so the creator dashboard +
    Library API can answer "how was this skill used yesterday" without
    hitting the raw adoption table.

    Args:
        target_date (`str | None`, optional):
            ISO date (``YYYY-MM-DD``) to aggregate. Defaults to *yesterday*
            in the worker's local timezone.

    Returns:
        `dict`:
            ``{'date': <iso>, 'skills_processed': <int>}``.

    # TODO(daily-judge): call the LLM batch judge here to populate
    # ``llm_quality_score`` + ``common_failure_modes`` once that judge
    # exists. For now we just aggregate invocation/helpful counts.
    """
    from datetime import date, timedelta

    from execution.models import SkillAdoptionRecord, SkillDailyMetric

    if target_date is None:
        target = date.today() - timedelta(days=1)
    else:
        target = date.fromisoformat(target_date)

    adoption_by_skill: dict[int, list] = {}
    for rec in SkillAdoptionRecord.objects.filter(
        recorded_at__date=target,
    ).select_related('skill_release', 'project').iterator():
        adoption_by_skill.setdefault(rec.skill_release_id, []).append(rec)

    if not adoption_by_skill:
        logger.info(
            '[daily-skill-eval] no adoption records for %s', target,
        )
        return {'date': target.isoformat(), 'skills_processed': 0}

    processed = 0
    for skill_id, records in adoption_by_skill.items():
        invocation_count = sum(r.invocation_count for r in records)
        helpful_count = sum(1 for r in records if r.was_helpful)

        # Wave 2 Task 2: credits_earned + unique_users
        # credits_earned = price_credits (from SkillRelease) × Σ invocation_count
        # skill_release is already select-related on every record in this group.
        skill = records[0].skill_release
        credits_earned = (skill.price_credits or 0) * invocation_count

        # unique_users = distinct Project.tenant_id across records for this day.
        # Uses tenant_id (FK _id accessor) to match the Wave 2 Task 1 backfill
        # which also used project.tenant_id (api.Project has no owner FK).
        unique_tenant_ids = {
            r.project.tenant_id for r in records if r.project_id
        }
        unique_users = len(unique_tenant_ids)

        # Roadmap §3.3 G3 daily-judge: pull recent SkillTestRun outputs
        # (max 5) for this skill and run the batch judge to populate
        # ``llm_quality_score`` + ``common_failure_modes``. If no test
        # runs exist yet, leave score NULL.
        defaults = {
            'invocation_count': invocation_count,
            'helpful_count': helpful_count,
            'credits_earned': credits_earned,
            'unique_users': unique_users,
        }
        try:
            from datetime import timedelta as _td
            from execution.models import SkillTestRun
            from orchestration.composer.skill_judge import run_batch_judge_sync

            sample_runs = list(
                SkillTestRun.objects
                .filter(
                    scenario__skill_release_id=skill_id,
                    status=SkillTestRun.Status.COMPLETED,
                    completed_at__gte=target - _td(days=7),
                )
                .select_related('scenario')
                .order_by('-completed_at')[:5]
            )
            if sample_runs:
                samples = [
                    {
                        'scenario_name': r.scenario.scenario_name,
                        'attempt_index': r.attempt_index,
                        'output': r.output or '',
                    }
                    for r in sample_runs
                ]
                rel = sample_runs[0].scenario.skill_release
                verdict = run_batch_judge_sync(
                    skill_release=rel, sample_outputs=samples,
                )
                if verdict.get('overall_score') is not None:
                    defaults['llm_quality_score'] = verdict['overall_score']
                if verdict.get('failure_modes'):
                    defaults['common_failure_modes'] = verdict['failure_modes']
        except Exception as judge_exc:  # noqa: BLE001 — keep aggregation moving
            logger.warning(
                '[daily-skill-eval] batch judge failed for skill_id=%s: %s',
                skill_id, judge_exc,
            )

        SkillDailyMetric.objects.update_or_create(
            skill_release_id=skill_id, date=target,
            defaults=defaults,
        )
        processed += 1

    logger.info(
        '[daily-skill-eval] %s: processed %d skills', target, processed,
    )
    return {'date': target.isoformat(), 'skills_processed': processed}


# ---------------------------------------------------------------------------
# unified_skill_pipeline (P-G.5 Stage 3) — runs the official skill-creator
# skill via a Claude Code subprocess in the preview-build worker.
# ---------------------------------------------------------------------------


# Re-exported for patching from tests (orchestration.tasks.run_preview_pipeline)
def run_preview_pipeline(*args, **kwargs):
    """Thin shim — defers import so the worker doesn't load OSS/subprocess
    dependencies at module import time."""
    from orchestration.preview_builder.pipeline import run_pipeline
    return run_pipeline(*args, **kwargs)


@shared_task(
    bind=True,
    name='orchestration.unified_skill_pipeline',
    queue='preview-build',
    autoretry_for=(),  # no auto retry — too expensive to retry blindly
    time_limit=900,
    soft_time_limit=850,
)
def unified_skill_pipeline(
    self,
    *,
    mode: str,
    skill_release_id: str | None = None,
    session_id: str | None = None,
    tenant_id: str,
    reason: str = '',
    centrifugo_channel: str | None = None,
    reuse_feedback: bool = False,
) -> dict:
    """Run one preview/eval pipeline. See preview_builder.pipeline.

    Args:
        mode (`str`):
            Pipeline mode — ``'create'``, ``'evaluate'``, or ``'reuse'``.
        skill_release_id (`str | None`, optional):
            Target SkillRelease UUID. Required for ``evaluate`` / ``reuse``.
        session_id (`str | None`, optional):
            SkillCreatorSession UUID. Required for ``create``.
        tenant_id (`str`):
            Tenant identifier threaded through to the pipeline.
        reason (`str`, optional):
            Human-readable reason for this run (logged, not acted on).
        centrifugo_channel (`str | None`, optional):
            SSE channel name for real-time progress events.
        reuse_feedback (`bool`, optional):
            When ``True``, reuse the last-session feedback instead of
            regenerating it from scratch.

    Returns:
        `dict`:
            Result dict from ``run_pipeline`` (contains at minimum
            ``status`` and ``preview_html_url``).
    """
    return run_preview_pipeline(
        mode=mode,
        skill_release_id=skill_release_id,
        session_id=session_id,
        tenant_id=tenant_id,
        reason=reason,
        centrifugo_channel=centrifugo_channel,
        reuse_feedback=reuse_feedback,
    )
