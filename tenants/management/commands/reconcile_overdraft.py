"""One-shot management command to backfill overdraft_limit per tier.

Usage:
    python manage.py reconcile_overdraft --dry-run
    python manage.py reconcile_overdraft --apply
"""
import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction


class Command(BaseCommand):
    help = "Backfill tenant.overdraft_limit to tier default (idempotent)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply", action="store_true",
            help="Write changes to DB. Without this flag, runs in dry-run mode.",
        )
        parser.add_argument(
            "--backup-path", default=None,
            help="Path to dump pre-change snapshot JSON (defaults to "
                 "overdraft_backup_<ts>.json in CWD).",
        )
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Explicit dry-run flag (default behaviour when --apply absent).",
        )

    def handle(self, *args, **opts):
        from django.conf import settings
        from tenants.models import Tenant

        if opts["dry_run"] and opts["apply"]:
            raise CommandError(
                "conflicting flags: --dry-run and --apply cannot both be set"
            )

        tier_config = settings.WALLET_TIER_CONFIG
        apply_changes = opts["apply"]

        backup_path = Path(
            opts.get("backup_path")
            or f"overdraft_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        )

        rows = []
        diffs = []
        for t in Tenant.objects.all():
            target = tier_config.get(t.effective_tier, {}).get(
                "overdraft_limit", Decimal("0")
            )
            rows.append({
                "id": str(t.id), "name": t.name,
                "tier": t.effective_tier,
                "overdraft_limit_before": str(t.overdraft_limit),
                "overdraft_limit_target": str(target),
            })
            if t.overdraft_limit < target:
                diffs.append((t, target))

        verb = "Will update" if apply_changes else "would update"
        self.stdout.write(
            f"Total tenants: {len(rows)}, {verb}: {len(diffs)}"
        )
        for t, target in diffs[:10]:
            self.stdout.write(
                f"  - {t.name} ({t.effective_tier}): "
                f"¥{t.overdraft_limit} -> ¥{target}"
            )
        if len(diffs) > 10:
            self.stdout.write(f"  ... and {len(diffs) - 10} more")

        if not apply_changes:
            self.stdout.write(self.style.WARNING("dry-run: no DB writes"))
            return

        try:
            backup_path.write_text(
                json.dumps(rows, indent=2, ensure_ascii=False)
            )
        except (IOError, OSError) as exc:
            self.stderr.write(
                f"DB UNTOUCHED -- backup write failed: {exc}"
            )
            return
        self.stdout.write(f"Backup written to {backup_path}")

        updated = 0
        with transaction.atomic():
            for t, target in diffs:
                locked = Tenant.objects.select_for_update().get(pk=t.pk)
                if locked.overdraft_limit < target:
                    locked.overdraft_limit = target
                    locked.save(update_fields=["overdraft_limit", "updated_at"])
                    updated += 1
        self.stdout.write(self.style.SUCCESS(f"Updated {updated} tenants"))
