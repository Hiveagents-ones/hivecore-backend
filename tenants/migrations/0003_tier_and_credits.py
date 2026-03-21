"""Add credits system and update tier choices.

Schema changes:
- Tenant: add credits_balance, last_monthly_grant_at; update tier choices
- WalletTransaction: add credits_amount, credits_balance_after

Data migration:
- Rename old tiers: team -> pro, business -> max
- Initialize credits_balance from wallet_balance (credits = int(wallet_balance * 10))
"""

from django.db import migrations, models


def migrate_tiers_forward(apps, schema_editor):
    """Rename legacy tier names to new tier system."""
    Tenant = apps.get_model("tenants", "Tenant")
    Tenant.objects.filter(tier="team").update(tier="pro")
    Tenant.objects.filter(tier="business").update(tier="max")


def initialize_credits(apps, schema_editor):
    """Set credits_balance from existing wallet_balance for all tenants."""
    Tenant = apps.get_model("tenants", "Tenant")
    for t in Tenant.objects.all():
        t.credits_balance = int(t.wallet_balance * 10)
        t.save(update_fields=["credits_balance"])


def migrate_tiers_backward(apps, schema_editor):
    """Reverse tier rename."""
    Tenant = apps.get_model("tenants", "Tenant")
    Tenant.objects.filter(tier="pro").update(tier="team")
    Tenant.objects.filter(tier="max").update(tier="business")


class Migration(migrations.Migration):

    dependencies = [
        ("tenants", "0002_add_wallet_fields"),
    ]

    operations = [
        # 1. Update Tenant.tier choices (also allows new values for data migration)
        migrations.AlterField(
            model_name="tenant",
            name="tier",
            field=models.CharField(
                choices=[
                    ("free", "Free"),
                    ("pro", "Pro"),
                    ("supporter", "Supporter"),
                    ("max", "Max"),
                ],
                default="free",
                max_length=20,
                verbose_name="Subscription tier",
            ),
        ),
        # 2. Rename legacy tiers
        migrations.RunPython(migrate_tiers_forward, migrate_tiers_backward),
        # 3. Add credits_balance to Tenant
        migrations.AddField(
            model_name="tenant",
            name="credits_balance",
            field=models.BigIntegerField(
                default=0,
                help_text="Primary consumption unit. 1 credit = 0.10 CNY.",
                verbose_name="Credits balance",
            ),
        ),
        # 4. Add last_monthly_grant_at to Tenant
        migrations.AddField(
            model_name="tenant",
            name="last_monthly_grant_at",
            field=models.DateTimeField(
                blank=True,
                help_text="Prevents duplicate monthly grants. Set by subscription renewal callback.",
                null=True,
                verbose_name="Last monthly credits grant",
            ),
        ),
        # 5. Add credits fields to WalletTransaction
        migrations.AddField(
            model_name="wallettransaction",
            name="credits_amount",
            field=models.BigIntegerField(
                default=0,
                help_text="Positive for deposits, negative for deductions.",
                verbose_name="Credits change",
            ),
        ),
        migrations.AddField(
            model_name="wallettransaction",
            name="credits_balance_after",
            field=models.BigIntegerField(
                default=0,
                verbose_name="Credits balance after transaction",
            ),
        ),
        # 6. Initialize credits from wallet_balance
        migrations.RunPython(initialize_credits, migrations.RunPython.noop),
    ]
