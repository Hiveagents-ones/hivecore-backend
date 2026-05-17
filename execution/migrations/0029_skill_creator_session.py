"""Add SkillCreatorSession model for the conversational Skill Wizard.

Roadmap 阶段 2 G5 (T5).
"""
from django.conf import settings
import django.db.models.deletion
from django.db import migrations, models
import uuid


class Migration(migrations.Migration):

    dependencies = [
        ('execution', '0026_data_demote_pg5_autocreated'),
        ('tenants', '0009_drop_legacy_tier_fields'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='SkillCreatorSession',
            fields=[
                (
                    'id',
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                (
                    'status',
                    models.CharField(
                        choices=[
                            ('in_progress', 'In Progress'),
                            ('draft_ready', 'Draft Ready'),
                            ('testing', 'Testing'),
                            ('test_done', 'Test Done'),
                            ('published', 'Published'),
                            ('abandoned', 'Abandoned'),
                        ],
                        db_index=True,
                        default='in_progress',
                        max_length=16,
                    ),
                ),
                (
                    'history',
                    models.JSONField(
                        default=list,
                        help_text='Turn-by-turn log: [{role: user|assistant, content: ..., action?: ...}].',
                    ),
                ),
                (
                    'materials',
                    models.JSONField(
                        default=list,
                        help_text='Uploaded materials: [{filename, oss_key, parsed: bool, ...}].',
                    ),
                ),
                (
                    'draft_metadata',
                    models.JSONField(
                        default=dict,
                        help_text='Accumulating skill metadata: name / description_short / hivecore_type / for_templates.',
                    ),
                ),
                (
                    'draft_skill_md_body',
                    models.TextField(blank=True, default=''),
                ),
                (
                    'test_run_summary',
                    models.JSONField(default=dict),
                ),
                (
                    'created_at',
                    models.DateTimeField(auto_now_add=True),
                ),
                (
                    'updated_at',
                    models.DateTimeField(auto_now=True),
                ),
                (
                    'published_skill_release',
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name='source_session',
                        to='execution.skillrelease',
                    ),
                ),
                (
                    'tenant',
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        to='tenants.tenant',
                    ),
                ),
                (
                    'user',
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name='skill_creator_sessions',
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                'ordering': ['-created_at'],
                'indexes': [
                    models.Index(
                        fields=['user', 'status'],
                        name='execution_s_user_id_dc0659_idx',
                    ),
                ],
            },
        ),
    ]
