"""Empty merge migration to restore broken dependency chain referenced by 0007."""

from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('tenants', '0005_merge_20260326_0431'),
    ]

    operations = [
    ]
