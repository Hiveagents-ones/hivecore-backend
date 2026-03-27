# Generated manually on 2026-03-27

from django.db import migrations, models


def update_ones_daily_reset(apps, schema_editor):
    """Update ONES invitation code to daily reset with 1000 uses per day."""
    InvitationCode = apps.get_model('authentication', 'InvitationCode')
    InvitationCode.objects.filter(code='ONES').update(
        max_uses=1000,
        used_count=0,
        daily_reset=True,
        last_reset_date=None,
    )


def revert_ones_daily_reset(apps, schema_editor):
    """Revert ONES invitation code to original settings."""
    InvitationCode = apps.get_model('authentication', 'InvitationCode')
    InvitationCode.objects.filter(code='ONES').update(
        max_uses=100,
        daily_reset=False,
        last_reset_date=None,
    )


class Migration(migrations.Migration):

    dependencies = [
        ('authentication', '0003_create_initial_invitation_code'),
    ]

    operations = [
        migrations.AddField(
            model_name='invitationcode',
            name='daily_reset',
            field=models.BooleanField(
                default=False,
                help_text='If True, used_count resets at the start of each day.',
                verbose_name='Daily Reset',
            ),
        ),
        migrations.AddField(
            model_name='invitationcode',
            name='last_reset_date',
            field=models.DateField(
                blank=True,
                null=True,
                help_text='The date when used_count was last reset.',
                verbose_name='Last Reset Date',
            ),
        ),
        migrations.RunPython(
            update_ones_daily_reset,
            revert_ones_daily_reset,
        ),
    ]
