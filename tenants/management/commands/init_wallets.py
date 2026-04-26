"""
Management command to initialize wallets for existing tenants.

Usage:
    # Dry run (preview changes)
    python manage.py init_wallets --dry-run

    # Execute initialization
    python manage.py init_wallets
"""

from django.core.management.base import BaseCommand
from tenants.models import Tenant
from tenants.wallet import initialize_wallet_for_tenant


class Command(BaseCommand):
    help = 'Initialize wallet balance for existing tenants with zero balance'

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Preview changes without making them',
        )
        parser.add_argument(
            '--force',
            action='store_true',
            help='Re-initialize wallets even if they have non-zero balance',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        force = options['force']

        # Find tenants to initialize
        if force:
            tenants = Tenant.objects.all()
            self.stdout.write(f"Force mode: Will initialize ALL {tenants.count()} tenants")
        else:
            tenants = Tenant.objects.filter(wallet_balance=0)
            self.stdout.write(f"Found {tenants.count()} tenants with zero balance")

        if not tenants.exists():
            self.stdout.write(self.style.SUCCESS("No tenants to initialize"))
            return

        initialized = 0
        failed = 0

        for tenant in tenants:
            if dry_run:
                self.stdout.write(
                    f"  Would initialize: {tenant.name} (tier: {tenant.effective_tier})"
                )
            else:
                try:
                    txn = initialize_wallet_for_tenant(tenant)
                    self.stdout.write(
                        self.style.SUCCESS(
                            f"  Initialized: {tenant.name} -> "
                            f"balance=${txn.balance_after:.2f}"
                        )
                    )
                    initialized += 1
                except Exception as e:
                    self.stdout.write(
                        self.style.ERROR(f"  Failed: {tenant.name} - {e}")
                    )
                    failed += 1

        # Summary
        self.stdout.write("")
        if dry_run:
            self.stdout.write(
                self.style.WARNING(f"Dry run - no changes made ({tenants.count()} would be initialized)")
            )
        else:
            self.stdout.write(
                self.style.SUCCESS(f"Done! Initialized: {initialized}, Failed: {failed}")
            )
