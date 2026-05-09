"""Backfill LLM usage charges for ExecutionRounds with cost data but no UsageRecord.

Background:
    Until 2026-05-09, container LLM token usage was written to
    ``ExecutionRound.total_cost_usd`` but never created a ``UsageRecord``
    or deducted from the tenant wallet. This command scans rounds with
    nonzero ``total_cost_usd`` lacking the matching UsageRecord
    (``span_id=round_{id}_usage``) and creates the record + wallet
    deduction.

Usage::

    python manage.py backfill_llm_usage --since 2026-01-01 --dry-run
    python manage.py backfill_llm_usage --since 2026-01-01 --apply
"""

from decimal import Decimal

from django.core.management.base import BaseCommand
from django.utils import timezone
from django.utils.dateparse import parse_datetime, parse_date


class Command(BaseCommand):
    help = "Backfill LLM token wallet deductions for historical ExecutionRounds."

    def add_arguments(self, parser):
        parser.add_argument(
            "--since",
            type=str,
            default=None,
            help="ISO date (YYYY-MM-DD) — only backfill rounds created on/after this date.",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Actually create UsageRecord + deduct wallet (default is dry-run).",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=0,
            help="Process at most this many rounds (0 = no limit).",
        )

    def handle(self, *args, **options):
        from execution.models import ExecutionRound
        from observability.models import UsageRecord
        from tenants.wallet import deduct_for_usage

        since_str = options.get("since")
        apply = options.get("apply", False)
        limit = options.get("limit") or 0

        qs = ExecutionRound.objects.exclude(total_cost_usd=0).exclude(
            total_cost_usd=None,
        ).select_related("tenant", "project")

        if since_str:
            dt = parse_datetime(since_str) or parse_date(since_str)
            if not dt:
                self.stderr.write(self.style.ERROR(f"Invalid --since: {since_str}"))
                return
            qs = qs.filter(created_at__gte=dt)

        qs = qs.order_by("created_at")
        if limit:
            qs = qs[:limit]

        total = qs.count()
        self.stdout.write(f"Found {total} rounds with nonzero total_cost_usd")

        already_done = 0
        skipped_no_tenant = 0
        backfilled = 0
        total_amount = Decimal("0")

        for r in qs:
            # 检查是否已经扣过 (chunk 增量 / settle 末态 / 旧版 usage)
            already_q = UsageRecord.objects.filter(
                span_id__startswith=f"round_{r.id}_",
            )
            if already_q.exists():
                already_done += 1
                continue
            if not r.tenant_id:
                skipped_no_tenant += 1
                continue
            span_id = f"round_{r.id}_backfill"

            cost = Decimal(str(r.total_cost_usd))
            tokens = r.total_tokens or 0
            calls = r.total_llm_calls or 0

            self.stdout.write(
                f"  {r.created_at.strftime('%m-%d %H:%M')} round={str(r.id)[:8]} "
                f"tenant={r.tenant_id} cost=${cost} tokens={tokens} calls={calls}",
            )

            if not apply:
                backfilled += 1
                total_amount += cost
                continue

            usage_record = UsageRecord.objects.create(
                span_id=span_id,
                tenant=r.tenant,
                project=r.project,
                timestamp=r.completed_at or r.created_at or timezone.now(),
                agentscope_project_id=str(r.project_id or ""),
                agentscope_agent_id="orchestrator",
                agent_name="ClaudeCode (round, backfill)",
                model_name="unknown",
                input_tokens=0,
                output_tokens=0,
                total_tokens=tokens,
                cost_usd=cost,
                duration_ms=0,
            )
            try:
                deduct_for_usage(
                    tenant=r.tenant,
                    amount=cost,
                    usage_record=usage_record,
                    execution_round=r,
                    description=(
                        f"LLM round={r.id} tokens={tokens} calls={calls} (backfill)"
                    ),
                )
                backfilled += 1
                total_amount += cost
            except Exception as e:
                self.stderr.write(self.style.ERROR(f"    Deduct failed: {e}"))

        self.stdout.write("")
        if apply:
            self.stdout.write(self.style.SUCCESS(
                f"Backfilled: {backfilled}, total deducted: ${total_amount}",
            ))
        else:
            self.stdout.write(self.style.WARNING(
                f"DRY RUN — would backfill {backfilled} rounds, total ${total_amount}\n"
                f"Run with --apply to commit.",
            ))
        self.stdout.write(
            f"Already done: {already_done}, skipped (no tenant): {skipped_no_tenant}",
        )
