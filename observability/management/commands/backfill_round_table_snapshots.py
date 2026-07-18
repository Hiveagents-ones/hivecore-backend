"""Backfill RoundTable REST snapshot tables from TimelineEvent history.

After the dual-write architecture landed (2026-05-21), new TimelineEvent
rows are mirrored into AgentThinking / AgentCollaboration / AgentTaskItem
automatically. But historical rows (688k+ on staging) are not — they
predate the dual-write. This command walks the TimelineEvent table and
recreates the snapshot rows so RoundTable history shows up immediately.

Idempotent: re-running it will not duplicate rows (the underlying
``_save_*`` helpers use ``update_or_create`` / dedupe-on-content semantics).

Usage:
    python manage.py backfill_round_table_snapshots
    python manage.py backfill_round_table_snapshots --project-id=42
    python manage.py backfill_round_table_snapshots --since-days=7
    python manage.py backfill_round_table_snapshots --batch=500 --limit=5000
"""
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone


class Command(BaseCommand):
    help = "Backfill AgentThinking/Collaboration/TaskItem from TimelineEvent."

    def add_arguments(self, parser):
        parser.add_argument(
            "--project-id",
            type=int,
            default=None,
            help="Limit to one project's events. Default: all projects.",
        )
        parser.add_argument(
            "--since-days",
            type=int,
            default=None,
            help="Only events from last N days. Default: all time.",
        )
        parser.add_argument(
            "--batch",
            type=int,
            default=500,
            help="Rows per .iterator() chunk (memory tradeoff).",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            help="Stop after processing this many events (testing aid).",
        )

    def handle(self, *args, **opts):
        from observability.models import TimelineEvent
        from observability.pubsub import (
            _save_agent_thinking,
            _save_agent_collaboration,
            _save_agent_task_item,
        )

        target_types = {
            "thinking", "agent_thinking",
            "collaboration_message", "artifact_shared",
            "task_board", "task_board_updated",
            "agent_start", "agent_started",
        }
        qs = TimelineEvent.objects.filter(event_type__in=target_types)
        if opts["project_id"] is not None:
            qs = qs.filter(agentscope_project_id=str(opts["project_id"]))
        if opts["since_days"] is not None:
            qs = qs.filter(
                timestamp__gte=timezone.now() - timedelta(days=opts["since_days"]),
            )
        qs = qs.order_by("timestamp")

        total = qs.count()
        self.stdout.write(
            f"Walking {total} TimelineEvent rows "
            f"(project={opts['project_id']}, since_days={opts['since_days']})…",
        )

        n_thinking = n_collab = n_task = 0
        skipped = 0
        processed = 0

        for ev in qs.iterator(chunk_size=opts["batch"]):
            project_id_str = ev.agentscope_project_id or ""
            agent_id = ev.agentscope_agent_id or ""
            try:
                project_id = int(project_id_str)
            except (TypeError, ValueError):
                skipped += 1
                continue

            md = ev.metadata or {}

            # For collaboration_message / artifact_shared, sender lives in
            # metadata.sender_agent_id — staging history has agentscope_agent_id
            # blank for 2849/2849 rows. Fall back before skipping.
            if not agent_id and ev.event_type in (
                "collaboration_message", "artifact_shared",
            ):
                agent_id = md.get("sender_agent_id") or ""
            if not agent_id:
                agent_id = md.get("agent_name") or ""
            if not agent_id:
                skipped += 1
                continue
            try:
                if ev.event_type in ("agent_thinking", "thinking"):
                    _save_agent_thinking(
                        project_id=project_id,
                        agent_name=agent_id,
                        content=(md.get("thinking_content") or md.get("content") or ev.message or "")[:2000],
                        event_type=md.get("thinking_type", "reasoning"),
                    )
                    n_thinking += 1
                elif ev.event_type in ("collaboration_message", "artifact_shared"):
                    _save_agent_collaboration(
                        project_id=project_id,
                        agent_name=md.get("sender_agent_id") or agent_id,
                        content=(md.get("content") or ev.message or "")[:1000],
                        event_type=md.get("msg_type", "broadcast"),
                        tag=md.get("tag", "discussion"),
                        phase=md.get("phase", ""),
                    )
                    n_collab += 1
                elif ev.event_type in ("task_board", "task_board_updated"):
                    tasks = md.get("tasks") or []
                    for t in tasks:
                        if not isinstance(t, dict):
                            continue
                        _save_agent_task_item(
                            project_id=project_id,
                            agent_name=agent_id,
                            task_content=t.get("description", ""),
                            phase=t.get("status", "pending"),
                            progress_percent=100 if t.get("status") == "completed" else 0,
                        )
                        n_task += 1
                elif ev.event_type in ("agent_start", "agent_started"):
                    task = md.get("task") or ev.message
                    if task:
                        _save_agent_thinking(
                            project_id=project_id,
                            agent_name=agent_id,
                            content=str(task)[:2000],
                            event_type="task_received",
                        )
                        n_thinking += 1
            except Exception as exc:
                self.stderr.write(f"  row {ev.id}: {exc}")

            processed += 1
            if opts["limit"] and processed >= opts["limit"]:
                break
            if processed % 1000 == 0:
                self.stdout.write(
                    f"  {processed}/{total} "
                    f"(thinking={n_thinking}, collab={n_collab}, task={n_task}, skipped={skipped})",
                )

        self.stdout.write(self.style.SUCCESS(
            f"Done. processed={processed}, "
            f"thinking={n_thinking}, collab={n_collab}, task={n_task}, "
            f"skipped_no_project_or_agent={skipped}",
        ))
