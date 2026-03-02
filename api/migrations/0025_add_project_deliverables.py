"""Add deliverables field to Project model.

AA generates an expected deliverables list during conversation phase,
so agents know what files to produce and users can preview the output.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0024_add_project_artifact_type'),
    ]

    operations = [
        migrations.AddField(
            model_name='project',
            name='deliverables',
            field=models.JSONField(
                blank=True,
                default=list,
                help_text='AA 在对话阶段生成的预计交付物清单 [{"name": "...", "format": "...", "description": "..."}]',
                verbose_name='Expected deliverables',
            ),
        ),
    ]
