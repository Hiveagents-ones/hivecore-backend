"""Subscription buckets migration: add pro_expires_at / max_expires_at,
migrate existing tier+subscription_expires_at data into new fields,
preserve 6 internal test accounts as permanent max,
cancel all pending payment orders.
"""
from datetime import datetime
from django.db import migrations, models
from django.utils.timezone import make_aware

INTERNAL_TEST_PHONES = {
    '18721750957', '18893215779', '15312909181',
    '13966037203', '15715791177', '13390592386',
}


def migrate_data(apps, schema_editor):
    Tenant = apps.get_model('tenants', 'Tenant')
    TenantUser = apps.get_model('tenants', 'TenantUser')
    PaymentOrder = apps.get_model('payments', 'PaymentOrder')

    far_future = make_aware(datetime(9999, 12, 31, 23, 59, 59))

    for t in Tenant.objects.all():
        owner = (TenantUser.objects
                 .filter(tenant=t, role='owner')
                 .select_related('user')
                 .first())
        phone = (owner.user.username.removeprefix('phone_')
                 if owner and owner.user.username.startswith('phone_')
                 else None)

        if phone in INTERNAL_TEST_PHONES:
            t.max_expires_at = far_future
        elif t.tier == 'pro' and t.subscription_expires_at:
            t.pro_expires_at = t.subscription_expires_at
        elif t.tier == 'max' and t.subscription_expires_at:
            t.max_expires_at = t.subscription_expires_at
        # tier='free' / 'supporter' / no expires_at: both fields stay null

        t.save(update_fields=['pro_expires_at', 'max_expires_at'])

    # Cancel all pending orders. Already paid / expired / cancelled untouched.
    PaymentOrder.objects.filter(status='pending').update(status='cancelled')


class Migration(migrations.Migration):
    dependencies = [
        ('tenants', '0007_tenant_supporter_number'),
        ('payments', '0003_subscription_fields'),
    ]
    operations = [
        migrations.AddField(
            model_name='tenant',
            name='pro_expires_at',
            field=models.DateTimeField(
                null=True, blank=True,
                verbose_name='Pro 时长到期',
                help_text='Pro tier benefit expires at this timestamp. Includes Max-shift extension.',
            ),
        ),
        migrations.AddField(
            model_name='tenant',
            name='max_expires_at',
            field=models.DateTimeField(
                null=True, blank=True,
                verbose_name='Max 时长到期',
                help_text='Max tier benefit expires at this timestamp. Consumed before Pro.',
            ),
        ),
        # Mark legacy fields with deprecation notice in help_text.
        # The fields themselves are removed in 0009 (Task 10).
        migrations.AlterField(
            model_name='tenant',
            name='last_monthly_grant_at',
            field=models.DateTimeField(
                null=True, blank=True,
                verbose_name='Last monthly credits grant',
                help_text=(
                    'Prevents duplicate monthly grants. Set by subscription renewal callback. '
                    'DEPRECATED: removed in 0009 (Task 10), replaced by per-bucket grant tracking.'
                ),
            ),
        ),
        migrations.AlterField(
            model_name='tenant',
            name='subscription_expires_at',
            field=models.DateTimeField(
                null=True, blank=True,
                verbose_name='Subscription expiry time',
                help_text=(
                    'When the current paid tier expires. Null for free tier. '
                    'DEPRECATED: removed in 0009 (Task 10), use pro_expires_at / max_expires_at.'
                ),
            ),
        ),
        migrations.RunPython(migrate_data, reverse_code=migrations.RunPython.noop),
    ]
