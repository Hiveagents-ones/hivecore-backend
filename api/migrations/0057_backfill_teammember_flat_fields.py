"""Backfill flat fields on TeamMember from the legacy Agent FK.

After 0056 adds ``agent_no`` / ``agent_name`` / ``duty`` / ``template``
columns (all blank-default), copy values from each row's ``agent``
FK so consumers can transition to flat reads without losing data.

Reversible: forward and backward set the flat fields back to empty
strings.  No row deletions; this only redistributes data.
"""
from django.db import migrations


def forward(apps, schema_editor):
    """Copy Agent.{agent_no,name,duty,template} → TeamMember.* flat fields."""
    TeamMember = apps.get_model('api', 'TeamMember')
    updated = 0
    # ``select_related('agent')`` to avoid per-row FK fetch when iterating.
    for tm in TeamMember.objects.select_related('agent').iterator():
        if not tm.agent_id:
            continue
        a = tm.agent
        # Preserve any value the row may already carry (in case a future
        # confirm_team starts writing flat first); only fill the blanks.
        tm.agent_no = tm.agent_no or (a.agent_no or "")
        tm.agent_name = tm.agent_name or (a.name or "")
        tm.duty = tm.duty or (a.duty or "")
        tm.template = tm.template or (getattr(a, 'template', '') or "")
        tm.save(update_fields=['agent_no', 'agent_name', 'duty', 'template'])
        updated += 1
    print(f"[0057] backfilled {updated} TeamMember rows from Agent FK")


def backward(apps, schema_editor):
    """Clear the flat fields. Safe — the Agent FK still has the source data."""
    TeamMember = apps.get_model('api', 'TeamMember')
    TeamMember.objects.update(
        agent_no='', agent_name='', duty='', template='',
    )


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0056_teammember_flat_fields'),
    ]

    operations = [
        migrations.RunPython(forward, backward),
    ]
