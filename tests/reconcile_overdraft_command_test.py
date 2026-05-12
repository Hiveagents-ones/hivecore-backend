"""Tests for reconcile_overdraft management command."""
from decimal import Decimal
from io import StringIO
from django.core.management import call_command
from django.test import TestCase, override_settings
from tenants.models import Tenant
from unittest.mock import patch


@override_settings(WALLET_TIER_CONFIG={
    "free":      {"initial_balance": Decimal("0"), "overdraft_limit": Decimal("0")},
    "pro":       {"initial_balance": Decimal("0"), "overdraft_limit": Decimal("5.00")},
    "supporter": {"initial_balance": Decimal("0"), "overdraft_limit": Decimal("10.00")},
    "max":       {"initial_balance": Decimal("0"), "overdraft_limit": Decimal("20.00")},
})
class ReconcileOverdraftCommandTest(TestCase):
    def setUp(self):
        self.t_pro = Tenant.objects.create(
            name="pro-old", slug="pro-old", overdraft_limit=Decimal("0"),
        )
        self.t_supporter = Tenant.objects.create(
            name="supp-old", slug="supp-old", overdraft_limit=Decimal("0"),
        )
        self.t_max = Tenant.objects.create(
            name="max-old", slug="max-old", overdraft_limit=Decimal("0"),
        )
        self.t_admin = Tenant.objects.create(
            name="admin", slug="admin", overdraft_limit=Decimal("99999"),
        )
        self.t_free = Tenant.objects.create(
            name="free-old", slug="free-old", overdraft_limit=Decimal("0"),
        )
        self._tier_map = {
            self.t_pro.id: "pro",
            self.t_supporter.id: "supporter",
            self.t_max.id: "max",
            self.t_admin.id: "pro",
            self.t_free.id: "free",
        }

    def _patched_property(self):
        tier_map = self._tier_map
        def fake_property(self_):
            return tier_map.get(self_.id, "free")
        return patch.object(Tenant, "effective_tier", property(fake_property))

    def test_dry_run_does_not_write(self):
        with self._patched_property():
            out = StringIO()
            call_command("reconcile_overdraft", "--dry-run", stdout=out)
        self.t_pro.refresh_from_db()
        assert self.t_pro.overdraft_limit == Decimal("0")
        assert "would update" in out.getvalue().lower() or "dry-run" in out.getvalue().lower()

    def test_apply_writes_per_tier(self):
        with self._patched_property():
            call_command("reconcile_overdraft", "--apply")
        self.t_pro.refresh_from_db()
        self.t_supporter.refresh_from_db()
        self.t_max.refresh_from_db()
        self.t_admin.refresh_from_db()
        self.t_free.refresh_from_db()
        assert self.t_pro.overdraft_limit == Decimal("5.00")
        assert self.t_supporter.overdraft_limit == Decimal("10.00")
        assert self.t_max.overdraft_limit == Decimal("20.00")
        assert self.t_admin.overdraft_limit == Decimal("99999")
        assert self.t_free.overdraft_limit == Decimal("0")

    def test_apply_is_idempotent_on_rerun(self):
        """Running --apply twice should result in 0 updates the second time."""
        with self._patched_property():
            # First run: should update 3 tenants (pro/supporter/max)
            out1 = StringIO()
            call_command("reconcile_overdraft", "--apply", stdout=out1)
            assert "Updated 3 tenants" in out1.getvalue()

            # Second run: all already at target, should update 0
            out2 = StringIO()
            call_command("reconcile_overdraft", "--apply", stdout=out2)
            assert "Updated 0 tenants" in out2.getvalue()

    def test_dry_run_and_apply_conflict_raises(self):
        from django.core.management.base import CommandError
        try:
            call_command("reconcile_overdraft", "--dry-run", "--apply")
            assert False, "expected CommandError"
        except CommandError as e:
            assert "conflict" in str(e).lower()
