# -*- coding: utf-8 -*-
"""Add PreviewSession model for code preview functionality.

Migration to create the PreviewSession table for storing preview session data.
This supports the code preview feature that allows users to preview their
generated code in a running environment.
"""
from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion
import uuid


class Migration(migrations.Migration):
    """Migration to add PreviewSession model."""

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('execution', '0006_add_llm_messages_to_checkpoint'),
        ('tenants', '0001_initial'),
    ]

    operations = [
        migrations.CreateModel(
            name='PreviewSession',
            fields=[
                ('id', models.UUIDField(
                    default=uuid.uuid4,
                    editable=False,
                    primary_key=True,
                    serialize=False,
                )),
                ('status', models.CharField(
                    choices=[
                        ('pending', 'Pending'),
                        ('building', 'Building'),
                        ('running', 'Running'),
                        ('stopped', 'Stopped'),
                        ('error', 'Error'),
                    ],
                    default='pending',
                    max_length=20,
                )),
                ('status_message', models.TextField(blank=True)),
                ('preview_config', models.JSONField(
                    default=dict,
                    help_text='AI-generated config: install_command, build_command, start_command, port, healthcheck_path',
                )),
                ('preview_type', models.CharField(
                    choices=[
                        ('static', 'Static'),
                        ('frontend', 'Frontend'),
                        ('backend', 'Backend'),
                        ('fullstack', 'Fullstack'),
                    ],
                    default='frontend',
                    max_length=20,
                )),
                ('container_ip', models.GenericIPAddressField(blank=True, null=True)),
                ('exposed_port', models.IntegerField(default=3000)),
                ('target_group_arn', models.CharField(blank=True, max_length=500)),
                ('listener_rule_arn', models.CharField(blank=True, max_length=500)),
                ('preview_hash', models.CharField(
                    db_index=True,
                    max_length=12,
                    unique=True,
                )),
                ('preview_url', models.URLField(blank=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('started_at', models.DateTimeField(blank=True, null=True)),
                ('expires_at', models.DateTimeField()),
                ('last_accessed_at', models.DateTimeField(blank=True, null=True)),
                ('build_logs', models.TextField(blank=True)),
                ('execution_round', models.OneToOneField(
                    help_text='The execution round this preview belongs to (one-to-one)',
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='preview_session',
                    to='execution.executionround',
                )),
                ('tenant', models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='preview_sessions',
                    to='tenants.tenant',
                )),
            ],
            options={
                'indexes': [
                    models.Index(
                        fields=['status', 'expires_at'],
                        name='execution_p_status_c4c9e7_idx',
                    ),
                    models.Index(
                        fields=['preview_hash'],
                        name='execution_p_preview_b8d5e1_idx',
                    ),
                ],
            },
        ),
    ]
