"""Backfill the Phase-4 profile fields on TeamMember from the Agent FK.

Mirrors 0057 (which backfilled agent_no/agent_name/duty/template) for the
remaining ``Agent.profile_json``-adjacent fields that downstream services
read: runtime_agent_id, source_type, knowledge_collection,
knowledge_initialized, tags, domains, profile_json.

Reversible: forward copies; backward resets to type defaults.
"""
from django.db import migrations


def forward(apps, schema_editor):
    TeamMember = apps.get_model('api', 'TeamMember')
    updated = 0
    for tm in TeamMember.objects.select_related('agent').iterator():
        if not tm.agent_id:
            continue
        a = tm.agent
        # Only fill blanks so confirm_team writes (when it starts setting
        # these directly) win.
        tm.runtime_agent_id = (
            tm.runtime_agent_id or (a.runtime_agent_id or "")
        )
        tm.source_type = tm.source_type or (a.source_type or "metaso")
        tm.knowledge_collection = (
            tm.knowledge_collection or (a.knowledge_collection or "")
        )
        if not tm.knowledge_initialized:
            tm.knowledge_initialized = bool(a.knowledge_initialized)
        if not tm.tags:
            tm.tags = list(a.tags or [])
        if not tm.domains:
            tm.domains = list(a.domains or [])
        if not tm.profile_json:
            tm.profile_json = dict(a.profile_json or {})
        tm.save(update_fields=[
            'runtime_agent_id', 'source_type', 'knowledge_collection',
            'knowledge_initialized', 'tags', 'domains', 'profile_json',
        ])
        updated += 1
    print(f"[0060] backfilled {updated} TeamMember rows with profile fields")


def backward(apps, schema_editor):
    TeamMember = apps.get_model('api', 'TeamMember')
    TeamMember.objects.update(
        runtime_agent_id='',
        source_type='metaso',
        knowledge_collection='',
        knowledge_initialized=False,
        tags=list,
        domains=list,
        profile_json=dict,
    )


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0059_teammember_profile_fields'),
    ]

    operations = [
        migrations.RunPython(forward, backward),
    ]
