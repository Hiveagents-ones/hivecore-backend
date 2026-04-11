"""Add dual-port routing + round_prefix to PreviewSession.

These fields support the wildcard subdomain reverse proxy
(``https://p{round_prefix}.ones.yisuitec.com/``) served by the
ECS-side Caddy.  ``frontend_port`` / ``backend_port`` let Caddy
route ``/api/*`` to the backend service and everything else to
the frontend service without relying on a container-side proxy.
"""
from django.db import migrations, models


def backfill_round_prefix(apps, schema_editor):
    """Populate round_prefix from execution_round.id for existing rows."""
    PreviewSession = apps.get_model("execution", "PreviewSession")
    for session in PreviewSession.objects.all().iterator():
        rid = str(session.execution_round_id or "").replace("-", "")
        session.round_prefix = rid[:8]
        session.save(update_fields=["round_prefix"])


def reverse_noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("execution", "0015_add_ecs_last_billed_at"),
    ]

    operations = [
        migrations.AddField(
            model_name="previewsession",
            name="frontend_port",
            field=models.IntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="previewsession",
            name="backend_port",
            field=models.IntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="previewsession",
            name="round_prefix",
            field=models.CharField(
                blank=True, db_index=True, default="", max_length=8,
            ),
        ),
        migrations.RunPython(backfill_round_prefix, reverse_noop),
    ]
