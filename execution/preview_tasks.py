# -*- coding: utf-8 -*-
"""Celery tasks for preview functionality.

This module contains tasks for:
1. Deciding whether to start a preview after execution
2. Starting preview services in containers
3. Stopping preview services
4. Cleaning up expired previews
"""
import asyncio
import logging
from datetime import timedelta

from celery import shared_task

logger = logging.getLogger(__name__)


def _run_async(coro):
    """Run an async function in sync context."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    # asyncio.run cannot be nested in a loop running in this thread. Run the
    # coroutine in a worker thread with its own explicit loop instead.
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor() as executor:
        future = executor.submit(asyncio.run, coro)
        return future.result()


@shared_task(bind=True, max_retries=2, default_retry_delay=10)
def preview_decision_task(self, execution_round_id: str) -> dict:
    """Decide whether to start a preview after execution completes.

    This task is triggered after execution completion to:
    1. Analyze execution artifacts
    2. Determine if preview is needed (via LLM)
    3. Trigger preview startup if needed
    4. Or stop the container if no preview is needed

    Args:
        execution_round_id: UUID of the completed execution round

    Returns:
        dict: Decision result with needs_preview, reason, preview_type
    """
    from execution.models import ExecutionRound, ExecutionArtifact
    from execution.preview_service import PreviewDecisionService, PreviewConfig

    logger.info(f"[PreviewDecision] Analyzing execution {execution_round_id}")

    try:
        # Load execution round
        execution_round = ExecutionRound.objects.select_related("tenant").get(id=execution_round_id)
        artifacts = list(ExecutionArtifact.objects.filter(execution_round=execution_round))

        logger.info(f"[PreviewDecision] Found {len(artifacts)} artifacts")

        # Analyze with LLM
        service = PreviewDecisionService()
        decision = _run_async(
            service.should_start_preview(
                artifacts=artifacts,
                ecs_context=execution_round.ecs_context,
            )
        )

        logger.info(
            f"[PreviewDecision] Decision: needs_preview={decision.needs_preview}, "
            f"type={decision.preview_type}, reason={decision.reason}"
        )

        if decision.needs_preview:
            # Trigger preview startup
            start_preview_in_container.delay(
                execution_round_id=execution_round_id,
                config={
                    "install_command": decision.config.install_command,
                    "build_command": decision.config.build_command,
                    "start_command": decision.config.start_command,
                    "port": decision.config.port,
                    "healthcheck_path": decision.config.healthcheck_path,
                },
                preview_type=decision.preview_type,
            )
        else:
            # No preview needed, stop the container and clear ecs_context
            task_arn = execution_round.ecs_context.get("task_arn") if execution_round.ecs_context else None
            if task_arn:
                stop_ecs_container_task.delay(task_arn, "No preview needed")

            # Clear ecs_context since container is being stopped
            execution_round.ecs_context = None
            execution_round.save(update_fields=["ecs_context", "updated_at"])
            logger.info(f"[PreviewDecision] Cleared ecs_context for round {execution_round_id}")

        return {
            "needs_preview": decision.needs_preview,
            "reason": decision.reason,
            "preview_type": decision.preview_type,
        }

    except ExecutionRound.DoesNotExist:
        logger.error(f"[PreviewDecision] ExecutionRound not found: {execution_round_id}")
        return {"error": "ExecutionRound not found"}

    except Exception as e:
        logger.error(f"[PreviewDecision] Error: {e}")
        raise self.retry(exc=e)


@shared_task(bind=True, max_retries=2, default_retry_delay=30)
def start_preview_in_container(
    self,
    execution_round_id: str,
    config: dict,
    preview_type: str,
) -> dict:
    """Start preview service in the existing ECS container via ClaudeCode.

    This task submits a preview startup task to the Redis queue and returns
    immediately. The actual startup is handled by ClaudeCode in the container,
    and completion is notified via callback.

    Args:
        execution_round_id: UUID of the execution round
        config: Preview configuration from AI analysis
        preview_type: Type of preview (frontend, backend, fullstack)

    Returns:
        dict: Result with status (submitted) and task_id
    """
    from execution.models import ExecutionRound, PreviewSession
    from execution.preview_service import PreviewStartupService, PreviewConfig

    logger.info(f"[StartPreview] Starting preview for {execution_round_id}")

    try:
        # Load execution round
        execution_round = ExecutionRound.objects.select_related("tenant", "project").get(id=execution_round_id)

        # Guard: skip non-web deliverables (pure documents / static scripts).
        # See execution._preview_guard for the deny-list rule.
        from execution._preview_guard import project_needs_web_preview
        project = getattr(execution_round, "project", None)
        if not project_needs_web_preview(project):
            logger.info(
                "[StartPreview] Project %s (artifact_type=%r topology=%r) "
                "does not need a web preview — stopping container.",
                getattr(project, "id", None),
                getattr(project, "artifact_type", ""),
                getattr(project, "deployment_topology", ""),
            )
            task_arn = (execution_round.ecs_context or {}).get("task_arn")
            if task_arn:
                stop_ecs_container_task.delay(task_arn, "Project does not need web preview")
                execution_round.ecs_context = None
                execution_round.save(update_fields=["ecs_context", "updated_at"])
            return {"status": "skipped", "reason": "project does not need web preview"}

        # Check if preview session already exists
        session = None
        try:
            session = execution_round.preview_session
            if session.status == "running":
                logger.warning(f"[StartPreview] Preview already running: {session.preview_hash}")
                return {"status": "already_exists", "preview_url": session.preview_url}
            elif session.status == "building":
                # Another task is already building, skip
                logger.warning(f"[StartPreview] Preview already building: {session.preview_hash}")
                return {"status": "already_building", "preview_hash": session.preview_hash}
            else:
                # Session exists but in error/stopped state, reuse it
                logger.info(f"[StartPreview] Reusing existing session {session.preview_hash} (was {session.status})")
                session.status = "building"
                session.status_message = ""
                session.preview_config = config
                session.preview_type = preview_type
                session.exposed_port = config.get("port", 3000)
                session.build_logs = ""
                session.save()
        except PreviewSession.DoesNotExist:
            # Create new preview session
            session = PreviewSession.objects.create(
                tenant=execution_round.tenant,
                execution_round=execution_round,
                preview_config=config,
                preview_type=preview_type,
                exposed_port=config.get("port", 3000),
                status="building",
            )
            logger.info(f"[StartPreview] Created session: {session.preview_hash}")

        # Pre-fill container IP for immediate preview URL generation
        ecs_context = execution_round.ecs_context or {}
        if ecs_context.get("task_arn"):
            try:
                startup_service = PreviewStartupService()
                ips = _run_async(startup_service._get_container_ips(ecs_context["task_arn"]))
                session.container_ip = ips.get("public_ip") or ips.get("private_ip")
                session.save(update_fields=["container_ip"])
                logger.info(f"[StartPreview] Pre-filled container IP: {session.container_ip}")
            except Exception as e:
                logger.warning(f"[StartPreview] Could not pre-fill container IP: {e}")

        # Build PreviewConfig
        preview_config = PreviewConfig(
            install_command=config.get("install_command"),
            build_command=config.get("build_command"),
            start_command=config.get("start_command", "python -m http.server 3000"),
            port=config.get("port", 3000),
            healthcheck_path=config.get("healthcheck_path", "/"),
        )

        # Submit async preview task (returns immediately, does not block)
        startup_service = PreviewStartupService()
        result = _run_async(
            startup_service.start_preview_async(
                session=session,
                ecs_context=ecs_context,
                config=preview_config,
                project_id=str(execution_round.project_id),
            )
        )

        logger.info(
            f"[StartPreview] Task submitted: {result.get('task_id')}, "
            f"queue: {result.get('queue')}"
        )

        # Worker released immediately, actual startup happens in container
        return {
            "status": "submitted",
            "task_id": result.get("task_id"),
            "preview_hash": session.preview_hash,
            "message": "Preview startup task submitted to container",
        }

    except ExecutionRound.DoesNotExist:
        logger.error(f"[StartPreview] ExecutionRound not found: {execution_round_id}")
        return {"error": "ExecutionRound not found"}

    except Exception as e:
        logger.error(f"[StartPreview] Error: {e}")

        # Update session status to error
        try:
            session = ExecutionRound.objects.get(id=execution_round_id).preview_session
            session.mark_error(str(e))
        except Exception:
            pass

        raise self.retry(exc=e)


@shared_task(bind=True, max_retries=1)
def stop_preview_task(self, session_id: str) -> dict:
    """Stop a preview service and clean up resources.

    Args:
        session_id: UUID of the PreviewSession

    Returns:
        dict: Result with status
    """
    from django.db import transaction
    from execution.models import PreviewSession
    from execution.preview_service import stop_ecs_container

    logger.info(f"[StopPreview] Stopping preview session {session_id}")

    try:
        # Use the same row-lock protocol as extension and expiry cleanup.
        # Holding the lock through the remote stop prevents a concurrent
        # extension from reporting success for a container being deleted.
        with transaction.atomic():
            session = (
                PreviewSession.objects.select_for_update()
                .select_related("execution_round")
                .get(id=session_id)
            )

            if session.status not in ("running", "building", "stopping"):
                return {
                    "status": "not_running",
                    "preview_hash": session.preview_hash,
                }

            if session.status != "stopping":
                # Compatibility for tasks queued by backend versions that did
                # not persist the API claim before enqueueing.
                session.status = "stopping"
                session.save(update_fields=["status"])

            # Stop ECS container (no ALB cleanup needed - direct IP access)
            task_arn = session.ecs_task_arn
            if task_arn:
                success = _run_async(stop_ecs_container(
                    task_arn,
                    "Preview session stopped",
                ))
                if not success:
                    raise RuntimeError(
                        "Preview container stop returned false"
                    )

            # Update session status before releasing the row lock.
            session.mark_stopped()

        logger.info(f"[StopPreview] Preview stopped: {session.preview_hash}")
        return {"status": "stopped", "preview_hash": session.preview_hash}

    except PreviewSession.DoesNotExist:
        logger.error(f"[StopPreview] PreviewSession not found: {session_id}")
        return {"error": "PreviewSession not found"}

    except Exception as e:
        logger.error(f"[StopPreview] Error: {e}")
        if self.request.retries >= self.max_retries:
            # Release stopping ownership after the final Celery attempt so
            # generic stale-ECI cleanup can reclaim a surviving container.
            # If this repair write also fails, periodic preview cleanup still
            # retries stopping sessions as a backstop.
            try:
                with transaction.atomic():
                    failed_session = (
                        PreviewSession.objects.select_for_update()
                        .get(id=session_id)
                    )
                    if failed_session.status == "stopping":
                        failed_session.status = "error"
                        failed_session.status_message = (
                            f"Preview stop failed: {e}"
                        )
                        failed_session.save(update_fields=[
                            "status",
                            "status_message",
                        ])
            except Exception:
                logger.exception(
                    "[StopPreview] Failed to persist terminal error for %s",
                    session_id,
                )
            raise
        raise self.retry(exc=e)


@shared_task
def stop_ecs_container_task(task_arn: str, reason: str = "Task completed") -> dict:
    """Stop an ECS container.

    Args:
        task_arn: ARN of the ECS task
        reason: Reason for stopping

    Returns:
        dict: Result with status
    """
    from execution.preview_service import stop_ecs_container

    logger.info(f"[StopECS] Stopping container: {task_arn}")

    try:
        success = _run_async(stop_ecs_container(task_arn, reason))
        return {"status": "stopped" if success else "failed", "task_arn": task_arn}

    except Exception as e:
        logger.error(f"[StopECS] Error: {e}")
        return {"error": str(e)}


@shared_task
def cleanup_expired_previews() -> dict:
    """Clean up expired and explicitly stopping preview sessions.

    This task runs periodically via Celery Beat. In addition to expiry, it is
    the recovery path when a committed stop claim could not be enqueued.

    Returns:
        dict: Summary of cleanup results
    """
    from django.db import transaction
    from django.utils import timezone
    from execution.models import PreviewSession
    from execution.preview_service import stop_ecs_container

    logger.info("[CleanupPreviews] Starting cleanup of expired previews")

    try:
        cutoff = timezone.now()
        expired_ids = list(PreviewSession.objects.filter(
            status="running",
            expires_at__lte=cutoff,
        ).values_list("id", flat=True))
        stopping_ids = list(PreviewSession.objects.filter(
            status="stopping",
        ).values_list("id", flat=True))
        candidate_ids = list(dict.fromkeys(expired_ids + stopping_ids))

        count = len(candidate_ids)
        logger.info(
            "[CleanupPreviews] Found %d expired/stopping previews",
            count,
        )

        stopped = 0
        failed = 0

        for session_id in candidate_ids:
            try:
                # The row lock is the cleanup claim. Concurrent Beat runs and
                # an extension/manual stop serialize here, so only one caller
                # can stop an expired or explicitly stopping session.
                with transaction.atomic():
                    session = (
                        PreviewSession.objects.select_for_update()
                        .select_related("execution_round")
                        .get(id=session_id)
                    )
                    is_expired = (
                        session.status == "running"
                        and session.expires_at <= cutoff
                    )
                    if session.status != "stopping" and not is_expired:
                        continue

                    task_arn = session.ecs_task_arn
                    if task_arn:
                        success = _run_async(stop_ecs_container(
                            task_arn,
                            (
                                "Preview session stopped"
                                if session.status == "stopping"
                                else "Preview session expired"
                            ),
                        ))
                        if not success:
                            raise RuntimeError(
                                "Preview container stop returned false"
                            )

                    session.mark_stopped()
                    stopped += 1
            except Exception as e:
                logger.error(
                    "[CleanupPreviews] Failed to stop session %s: %s",
                    session_id,
                    e,
                )
                failed += 1

        logger.info(f"[CleanupPreviews] Cleanup complete: {stopped} stopped, {failed} failed")
        return {
            "status": "completed",
            "expired_count": count,
            "stopped": stopped,
            "failed": failed,
        }

    except Exception as e:
        logger.error(f"[CleanupPreviews] Error: {e}")
        return {"error": str(e)}


@shared_task
def extend_preview_task(session_id: str, hours: int = 24) -> dict:
    """Extend a preview session's expiry time.

    Args:
        session_id: UUID of the PreviewSession
        hours: Number of hours to extend (default 24)

    Returns:
        dict: Result with new expiry time
    """
    from django.db import transaction
    from execution.models import PreviewSession

    logger.info(f"[ExtendPreview] Extending preview {session_id} by {hours} hours")

    try:
        with transaction.atomic():
            session = PreviewSession.objects.select_for_update().get(
                id=session_id,
            )

            if session.status != "running":
                return {
                    "error": (
                        "Preview is not running "
                        f"(status: {session.status})"
                    ),
                }

            session.extend_expiry(hours)

        logger.info(f"[ExtendPreview] Extended to {session.expires_at}")
        expires_at = session.expires_at.isoformat()
        return {
            "status": "extended",
            "preview_hash": session.preview_hash,
            "expires_at": expires_at,
            "new_expires_at": expires_at,
        }

    except PreviewSession.DoesNotExist:
        logger.error(f"[ExtendPreview] PreviewSession not found: {session_id}")
        return {"error": "PreviewSession not found"}

    except Exception as e:
        logger.error(f"[ExtendPreview] Error: {e}")
        return {"error": str(e)}


# ----------------------------------------------------------------------
# Caddy reload task — rewrites /etc/caddy/Caddyfile and reloads Caddy
# so the wildcard subdomain reverse proxy picks up PreviewSession
# changes.
# ----------------------------------------------------------------------

def _build_caddyfile_body() -> str:
    """Render the full Caddyfile from current PreviewSession + services.

    Extracted from ``reload_caddy_task`` so that the
    ``PreviewCaddyConfigView`` HTTP endpoint can reuse the same
    generation logic without duplicating string-building code.

    Returns:
        The Caddyfile text (ends with newline).
    """
    from django.conf import settings
    from django.utils import timezone

    from execution.models import PreviewSession

    domain = getattr(settings, "PREVIEW_DOMAIN", "ones.yisuitec.com")

    active = PreviewSession.objects.filter(
        status="running",
        expires_at__gt=timezone.now(),
    ).exclude(container_ip__isnull=True).exclude(
        round_prefix="",
    ).prefetch_related("services")

    lines: list[str] = [
        "{",
        "    auto_https off",
        # Admin API must stay enabled (localhost only) so that
        # `caddy reload` can push new config via HTTP.
        "    admin localhost:2019",
        "}",
        "",
        ":9090 {",
    ]
    session_count = 0
    for session in active:
        ip = session.container_ip
        prefix = session.round_prefix
        if not (ip and prefix):
            continue

        services = list(session.services.all())
        # Find the primary frontend (serves bare p{prefix} subdomain)
        primary_frontend = next(
            (s for s in services
             if s.service_type == "frontend" and s.is_primary),
            None,
        )
        # Fallback: first frontend
        if not primary_frontend:
            primary_frontend = next(
                (s for s in services if s.service_type == "frontend"),
                None,
            )
        # Backend used for /api/* routing on all frontend subdomains
        primary_backend = next(
            (s for s in services if s.service_type == "backend"),
            None,
        )

        # Skip legacy sessions without services
        if not services:
            if session.exposed_port:
                # Legacy single-port session.
                # ``header_up Host {upstream_hostport}`` rewrites the
                # Host header to the internal IP:port form so vite 5.4+
                # preview, Next.js, and any framework that validates
                # Host against allowedHosts won't 403 the proxied
                # request.  Without this, only the modern non-legacy
                # branch (which already had the directive) worked.
                lines.append(
                    f"    @p{prefix}legacy "
                    f"host p{prefix}.{domain}",
                )
                lines.append(f"    handle @p{prefix}legacy {{")
                lines.append(
                    f"        reverse_proxy {ip}:{session.exposed_port} {{",
                )
                lines.append(
                    "            header_up Host {upstream_hostport}",
                )
                lines.append("        }")
                lines.append("    }")
                lines.append("")
                session_count += 1
            continue

        # Primary subdomain: p{prefix}.{PREVIEW_DOMAIN}
        #
        # /api/* is proxied straight to the backend port (skipping the
        # frontend's Vite-level dev proxy, which we've seen drift off
        # the agreed-upon backend port and return 502).  Everything
        # else goes to the aggregate exposed_port — that either fronts
        # the frontend directly or the container-internal Caddy which
        # serves the built app from a clean delivery clone.
        #
        # Emit this block whenever the session has an exposed_port,
        # even if no PreviewService is tagged ``frontend`` or
        # ``is_primary`` — the frontend's "访问网站" button always
        # links to the primary subdomain, so omitting this block lands
        # users on the 404 fallback ("Preview not found or expired")
        # even when the container is healthy.
        if session.exposed_port:
            matcher = f"@p{prefix}primary"
            lines.append(
                f"    {matcher} host p{prefix}.{domain}",
            )
            lines.append(f"    handle {matcher} {{")
            if primary_backend:
                lines.append("        handle /api/* {")
                lines.append(
                    f"            reverse_proxy "
                    f"{ip}:{primary_backend.port} {{"
                )
                lines.append(
                    "                header_up Host {upstream_hostport}"
                )
                lines.append("            }")
                lines.append("        }")
            lines.append("        handle {")
            lines.append(
                f"            reverse_proxy "
                f"{ip}:{session.exposed_port} {{"
            )
            lines.append(
                "                header_up Host {upstream_hostport}"
            )
            lines.append("            }")
            lines.append("        }")
            lines.append("    }")
            lines.append("")

        # Per-service subdomains: {slug}-p{prefix}.{PREVIEW_DOMAIN}
        for svc in services:
            slug = svc.slug
            matcher = f"@p{prefix}{slug}"
            host = f"{slug}-p{prefix}.{domain}"
            lines.append(f"    {matcher} host {host}")
            lines.append(f"    handle {matcher} {{")
            if svc.service_type == "frontend":
                # Frontend subdomain: also proxy /api/* to backend
                if primary_backend:
                    lines.append("        handle /api/* {")
                    lines.append(
                        f"            reverse_proxy {ip}:{primary_backend.port} {{",
                    )
                    lines.append(
                        "                header_up Host {upstream_hostport}",
                    )
                    lines.append("            }")
                    lines.append("        }")
                lines.append("        handle {")
                lines.append(
                    f"            reverse_proxy {ip}:{svc.port} {{",
                )
                lines.append(
                    "                header_up Host {upstream_hostport}",
                )
                lines.append("            }")
                lines.append("        }")
            else:
                # Backend subdomain: proxy everything to this backend
                lines.append(
                    f"        reverse_proxy {ip}:{svc.port} {{",
                )
                lines.append(
                    "            header_up Host {upstream_hostport}",
                )
                lines.append("        }")
            lines.append("    }")
            lines.append("")

        session_count += 1

    lines.append("    handle {")
    lines.append(
        "        respond \"Preview not found or expired\" 404",
    )
    lines.append("    }")
    lines.append("}")
    lines.append("")
    return "\n".join(lines)


@shared_task(bind=True, max_retries=3, default_retry_delay=5)
def reload_caddy_task(self) -> dict:
    """Regenerate /etc/caddy/Caddyfile and reload Caddy.

    Calls :func:`_build_caddyfile_body` to render the config from
    the current PreviewSession + PreviewService state, writes it
    atomically, then invokes ``systemctl reload caddy``.

    Skips silently when the host has no Caddy installation (the
    Caddyfile parent directory does not exist). This is the staging
    case: the preview proxy is configured per environment; if the
    env has none, falling back to a no-op is preferable to crashing
    the signal every time a PreviewSession is upserted.

    Returns:
        ``{"status": ..., "reloaded": bool}``
    """
    import os
    import subprocess

    caddyfile_path = os.environ.get(
        "PREVIEW_CADDYFILE_PATH", "/etc/caddy/Caddyfile",
    )
    caddyfile_dir = os.path.dirname(caddyfile_path)
    if caddyfile_dir and not os.path.isdir(caddyfile_dir):
        logger.info(
            "[ReloadCaddy] %s missing — host has no Caddy install; "
            "skipping reload (set PREVIEW_CADDYFILE_PATH or install "
            "Caddy to enable preview routing)",
            caddyfile_dir,
        )
        return {"status": "no_caddy", "reloaded": False}

    try:
        body = _build_caddyfile_body()
    except Exception as exc:
        logger.exception("[ReloadCaddy] Failed to build Caddyfile body")
        return {"status": "build_failed", "error": str(exc)}

    # Atomic write
    try:
        tmp_path = caddyfile_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(body)
        os.replace(tmp_path, caddyfile_path)
        logger.info(
            "[ReloadCaddy] Wrote %s (%d bytes)",
            caddyfile_path, len(body),
        )
    except Exception as exc:
        logger.exception("[ReloadCaddy] Failed to write Caddyfile")
        return {"status": "write_failed", "error": str(exc)}

    # Reload Caddy
    reloaded = False
    try:
        result = subprocess.run(
            ["systemctl", "reload", "caddy"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode == 0:
            reloaded = True
            logger.info("[ReloadCaddy] systemctl reload caddy OK")
        else:
            logger.warning(
                "[ReloadCaddy] systemctl reload failed: %s",
                result.stderr,
            )
    except Exception as exc:
        logger.warning("[ReloadCaddy] reload exec failed: %s", exc)

    return {
        "status": "ok" if reloaded else "wrote_only",
        "reloaded": reloaded,
    }
