"""Add PreviewService N:1 table + backfill from legacy single-port fields.

Replaces the ``frontend_port`` / ``backend_port`` single-value design
with a proper ``PreviewService`` table so a session can expose many
frontends (user / admin / merchant) and backends, each with its own
slug, label, and credentials metadata.
"""
import uuid

from django.db import migrations, models


def backfill_from_legacy_ports(apps, schema_editor):
    """Create PreviewService rows from existing frontend_port/backend_port."""
    PreviewSession = apps.get_model("execution", "PreviewSession")
    PreviewService = apps.get_model("execution", "PreviewService")
    for session in PreviewSession.objects.all().iterator():
        fp = getattr(session, "frontend_port", None)
        bp = getattr(session, "backend_port", None)
        if fp:
            PreviewService.objects.get_or_create(
                session=session,
                slug="user",
                defaults={
                    "name": "frontend",
                    "service_type": "frontend",
                    "label": "前端",
                    "port": int(fp),
                    "is_primary": True,
                    "metadata": {},
                },
            )
        if bp:
            PreviewService.objects.get_or_create(
                session=session,
                slug="api",
                defaults={
                    "name": "backend",
                    "service_type": "backend",
                    "label": "后端 API",
                    "port": int(bp),
                    "is_primary": False,
                    "metadata": {},
                },
            )
        # If neither port is set but exposed_port exists, create a
        # single frontend entry so the session still renders.
        if not fp and not bp and session.exposed_port:
            PreviewService.objects.get_or_create(
                session=session,
                slug="app",
                defaults={
                    "name": "app",
                    "service_type": "frontend",
                    "label": "应用",
                    "port": int(session.exposed_port),
                    "is_primary": True,
                    "metadata": {},
                },
            )


def reverse_noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("execution", "0016_preview_session_dual_port"),
    ]

    operations = [
        migrations.CreateModel(
            name="PreviewService",
            fields=[
                ("id", models.UUIDField(
                    default=uuid.uuid4, editable=False, primary_key=True,
                    serialize=False,
                )),
                ("name", models.CharField(max_length=100)),
                ("service_type", models.CharField(
                    choices=[("frontend", "Frontend"), ("backend", "Backend")],
                    max_length=20,
                )),
                ("slug", models.CharField(max_length=32)),
                ("label", models.CharField(blank=True, max_length=100)),
                ("port", models.IntegerField()),
                ("is_primary", models.BooleanField(default=False)),
                ("metadata", models.JSONField(blank=True, default=dict)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("session", models.ForeignKey(
                    on_delete=models.deletion.CASCADE,
                    related_name="services",
                    to="execution.previewsession",
                )),
            ],
            options={
                "ordering": ["-is_primary", "service_type", "slug"],
            },
        ),
        migrations.AddIndex(
            model_name="previewservice",
            index=models.Index(
                fields=["session", "service_type"],
                name="execution_p_session_1a3e46_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="previewservice",
            index=models.Index(
                fields=["session", "slug"],
                name="execution_p_session_bb28f9_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="previewservice",
            constraint=models.UniqueConstraint(
                fields=("session", "slug"),
                name="unique_slug_per_session",
            ),
        ),
        migrations.RunPython(backfill_from_legacy_ports, reverse_noop),
    ]
