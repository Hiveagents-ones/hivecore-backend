# -*- coding: utf-8 -*-
"""Remove ALB-related fields from PreviewSession.

These fields are no longer needed since the preview system now uses
direct public IP access instead of ALB routing.
"""
from django.db import migrations


class Migration(migrations.Migration):
    """Remove target_group_arn and listener_rule_arn from PreviewSession."""

    dependencies = [
        ('execution', '0008_add_gathered_information'),
    ]

    operations = [
        migrations.RemoveField(
            model_name='previewsession',
            name='target_group_arn',
        ),
        migrations.RemoveField(
            model_name='previewsession',
            name='listener_rule_arn',
        ),
    ]
