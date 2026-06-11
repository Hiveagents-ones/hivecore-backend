# backend/execution/migrations/0026_data_demote_pg5_autocreated.py
"""Demote any P-G.5-era auto-created skill from production → beta.

Before Phase B, container LLM auto-created skills were registered with
tier='production' (views_skill_creator.create() hard-coded). Now those
skills should re-enter the evaluation pipeline. We demote them to beta
(not experimental, because they may be in active use). Operator can
manually retire/promote based on quality_score after evaluate task runs.
"""
from django.db import migrations


def demote_autocreated(apps, schema_editor):
    SkillRelease = apps.get_model('execution', 'SkillRelease')
    bootstrap_names = {'django-orm-basics', 'python-rest-best-practices'}
    qs = (
        SkillRelease.objects
        .filter(author_user__isnull=True, created_by_tenant__isnull=True)
        .filter(tier='production')
        .exclude(name__in=bootstrap_names)
    )
    for rel in qs:
        rel.tier = 'beta'
        rel.save(update_fields=['tier'])


def restore_autocreated(apps, schema_editor):
    SkillRelease = apps.get_model('execution', 'SkillRelease')
    bootstrap_names = {'django-orm-basics', 'python-rest-best-practices'}
    qs = (
        SkillRelease.objects
        .filter(author_user__isnull=True, created_by_tenant__isnull=True)
        .filter(tier='beta')
        .exclude(name__in=bootstrap_names)
    )
    for rel in qs:
        rel.tier = 'production'
        rel.save(update_fields=['tier'])


class Migration(migrations.Migration):
    dependencies = [
        ('execution', '0025_llmconfig_dashscope_embedding'),
    ]
    operations = [
        migrations.RunPython(demote_autocreated, restore_autocreated),
    ]
