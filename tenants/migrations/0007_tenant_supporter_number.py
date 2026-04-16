"""Add supporter_number field to Tenant."""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tenants', '0005_merge_20260326_0431'),
        ('tenants', '0006_merge_20260326_0514'),
    ]

    operations = [
        migrations.AddField(
            model_name='tenant',
            name='supporter_number',
            field=models.CharField(
                blank=True,
                help_text='Auto-assigned 3-digit number when supporter tier is activated.',
                max_length=3,
                null=True,
                unique=True,
                verbose_name='Supporter number',
            ),
        ),
    ]
