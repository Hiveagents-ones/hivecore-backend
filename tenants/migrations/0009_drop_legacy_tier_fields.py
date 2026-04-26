"""Drop legacy fields after dual-bucket migration is fully consumed."""
from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ('tenants', '0008_subscription_buckets'),
    ]
    operations = [
        migrations.RemoveField(model_name='tenant', name='tier'),
        migrations.RemoveField(model_name='tenant', name='subscription_expires_at'),
        migrations.RemoveField(model_name='tenant', name='last_monthly_grant_at'),
    ]
