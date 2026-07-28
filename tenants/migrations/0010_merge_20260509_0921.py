from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ('tenants', '0004_alter_tenant_overdraft_limit_and_more'),
        ('tenants', '0009_drop_legacy_tier_fields'),
    ]

    operations = []
