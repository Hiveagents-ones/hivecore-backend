"""Backfill TeamMember.base_skills_md from the Agent FK."""
from django.db import migrations


def forward(apps, schema_editor):
    TeamMember = apps.get_model('api', 'TeamMember')
    updated = 0
    for tm in TeamMember.objects.select_related('agent').iterator():
        if not tm.agent_id:
            continue
        if tm.base_skills_md:
            continue
        skill_md = getattr(tm.agent, 'base_skills_md', '') or ''
        if skill_md:
            tm.base_skills_md = skill_md
            tm.save(update_fields=['base_skills_md'])
            updated += 1
    print(f"[0062] backfilled {updated} TeamMember rows with base_skills_md")


def backward(apps, schema_editor):
    TeamMember = apps.get_model('api', 'TeamMember')
    TeamMember.objects.update(base_skills_md='')


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0061_teammember_base_skills_md'),
    ]

    operations = [
        migrations.RunPython(forward, backward),
    ]
