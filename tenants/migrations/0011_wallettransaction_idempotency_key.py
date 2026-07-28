from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('tenants', '0010_merge_20260509_0921'),
    ]

    operations = [
        migrations.AddField(
            model_name='wallettransaction',
            name='idempotency_key',
            field=models.CharField(
                blank=True,
                help_text=(
                    'Unique key for exactly-once financial operations. '
                    'Null for legacy and repeatable transactions.'
                ),
                max_length=160,
                null=True,
                unique=True,
                verbose_name='Idempotency key',
            ),
        ),
    ]
