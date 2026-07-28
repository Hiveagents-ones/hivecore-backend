from decimal import Decimal

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('tenants', '0003_tier_and_credits'),
    ]

    operations = [
        migrations.AlterField(
            model_name='tenant',
            name='overdraft_limit',
            field=models.DecimalField(
                decimal_places=10,
                default=Decimal('0'),
                max_digits=20,
                verbose_name='Overdraft limit (CNY)',
            ),
        ),
        migrations.AlterField(
            model_name='tenant',
            name='wallet_balance',
            field=models.DecimalField(
                decimal_places=10,
                default=Decimal('0'),
                max_digits=20,
                verbose_name='Wallet balance (CNY)',
            ),
        ),
        migrations.AlterField(
            model_name='wallettransaction',
            name='amount',
            field=models.DecimalField(
                decimal_places=10,
                max_digits=20,
                verbose_name=(
                    'Amount CNY (positive=credit, negative=debit)'
                ),
            ),
        ),
        migrations.AlterField(
            model_name='wallettransaction',
            name='balance_after',
            field=models.DecimalField(
                decimal_places=10,
                max_digits=20,
                verbose_name='CNY balance after transaction',
            ),
        ),
    ]
