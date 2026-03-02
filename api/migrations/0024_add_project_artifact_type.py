"""Add artifact_type field to Project model.

AA classifies the deliverable type during conversation phase,
so the execution engine knows whether to build a web app, generate
a document, write code, or produce a design.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0023_allow_null_file_project'),
    ]

    operations = [
        migrations.AddField(
            model_name='project',
            name='artifact_type',
            field=models.CharField(
                blank=True,
                choices=[
                    ('web', 'Web应用'),
                    ('document', '文档'),
                    ('code', '代码'),
                    ('design', '设计'),
                ],
                default='',
                help_text='AA 在对话阶段判定的交付物类型 (web/document/code/design)，空值表示尚未判定',
                max_length=20,
                verbose_name='Deliverable type',
            ),
        ),
    ]
