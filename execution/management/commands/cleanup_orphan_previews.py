"""Clean up PreviewSessions whose owning project does not need a web preview.

Background:
    Two independent code paths (``preview_tasks.start_preview_in_container``
    and ``preview_views.ContainerPreviewReadyView``) used to create a
    ``PreviewSession`` for *every* execution round, including document /
    static-code projects.  Those sessions ended up at
    ``https://p{round_prefix}.ones.yisuitec.com/`` reverse-proxied to an
    ECI that hosted no HTTP service, returning 502 / 404 to the user.

    Both creation points now consult ``execution._preview_guard``; this
    command sweeps the historical residue.  For each session that
    *currently* says ``status=running`` but whose project would now be
    rejected by the guard:

    1. Set ``status=stopped, preview_type='none'``, append a log line.
    2. If the round still has a live ECI (``ecs_context.task_arn`` and
       ``expires_at`` not yet passed), enqueue ``stop_ecs_container_task``
       to free the resource.

Usage::

    python manage.py cleanup_orphan_previews                # dry-run
    python manage.py cleanup_orphan_previews --apply        # commit
    python manage.py cleanup_orphan_previews --apply --no-stop-eci

    # Optional safety knob: limit how many to act on
    python manage.py cleanup_orphan_previews --apply --limit 10
"""
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from execution._preview_guard import project_needs_web_preview
from execution.models import PreviewSession


class Command(BaseCommand):
    help = "Stop PreviewSessions for projects that do not need a web preview."

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Actually update sessions (default is dry-run).",
        )
        parser.add_argument(
            "--no-stop-eci",
            action="store_true",
            help="Update DB but skip enqueueing stop_ecs_container_task.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=0,
            help="Cap the number of sessions touched (0 = no cap).",
        )

    def handle(self, *args, **opts):
        apply_changes = opts["apply"]
        skip_eci = opts["no_stop_eci"]
        limit = opts["limit"]

        qs = (
            PreviewSession.objects
            .filter(status="running")
            .select_related("execution_round__project")
            .order_by("created_at")
        )

        orphans = []
        for ps in qs:
            project = (
                ps.execution_round.project
                if ps.execution_round_id else None
            )
            if project_needs_web_preview(project):
                continue
            orphans.append(ps)

        if limit > 0:
            orphans = orphans[:limit]

        self.stdout.write(
            f"Found {len(orphans)} orphan session(s) "
            f"({'APPLY' if apply_changes else 'DRY-RUN'})."
        )

        ecis_to_stop = []
        now = timezone.now()
        for ps in orphans:
            round_ = ps.execution_round
            project = round_.project if round_ else None
            ecs_context = round_.ecs_context if round_ else None
            task_arn = (ecs_context or {}).get("task_arn") if ecs_context else None
            expired = ps.expires_at and ps.expires_at <= now
            self.stdout.write(
                f"  - session={ps.preview_hash} "
                f"project={getattr(project, 'id', None)} "
                f"name={(getattr(project, 'name', '') or '')[:30]!r} "
                f"artifact_type={getattr(project, 'artifact_type', '')!r} "
                f"topology={getattr(project, 'deployment_topology', '')!r} "
                f"expired={bool(expired)} task_arn={task_arn}"
            )
            if task_arn and not expired:
                ecis_to_stop.append((task_arn, ps.preview_hash))

        self.stdout.write(
            f"Of these, {len(ecis_to_stop)} have a still-live ECI "
            f"({'will stop' if (apply_changes and not skip_eci) else 'will NOT stop'})."
        )

        if not apply_changes:
            self.stdout.write("Dry-run; nothing changed.  Re-run with --apply to commit.")
            return

        # Apply
        with transaction.atomic():
            for ps in orphans:
                ps.status = "stopped"
                ps.preview_type = "none"
                ps.status_message = "Project does not need web preview"
                ps.append_log(
                    "[Cleanup] Session stopped — project type does not need a web preview."
                )
                ps.save(update_fields=[
                    "status", "preview_type", "status_message",
                    "build_logs", "last_accessed_at",
                ])

        self.stdout.write(self.style.SUCCESS(
            f"Updated {len(orphans)} session(s) to status=stopped."
        ))

        if skip_eci:
            self.stdout.write("--no-stop-eci set: not stopping ECIs.")
            return

        # Stop ECIs out of the DB transaction (these are Celery .delay calls).
        from execution.preview_tasks import stop_ecs_container_task
        for task_arn, preview_hash in ecis_to_stop:
            stop_ecs_container_task.delay(
                task_arn,
                f"cleanup_orphan_previews ({preview_hash})",
            )
            self.stdout.write(f"  · enqueued stop for {task_arn}")

        self.stdout.write(self.style.SUCCESS(
            f"Enqueued stop for {len(ecis_to_stop)} ECI(s)."
        ))
