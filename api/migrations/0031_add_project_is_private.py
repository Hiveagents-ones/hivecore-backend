"""Add is_private field to Project model."""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("api", "0030_add_project_deployment_topology"),
    ]

    operations = [
        migrations.AddField(
            model_name="project",
            name="is_private",
            field=models.BooleanField(
                default=False,
                help_text="Private projects are only visible to the owning tenant.",
                verbose_name="Private project",
            ),
        ),
    ]
