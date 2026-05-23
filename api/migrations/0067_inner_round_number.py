# Inner round tagging for AgentTaskItem + AgentCollaboration.
#
# A single ExecutionRound can have multiple inner rounds: the first
# pass (首轮, round_num=1) plus fix rounds (增量轮, round_num>1) when
# acceptance score < threshold. Each row produced by the orchestrator
# is now tagged with the inner round it belongs to so V2 RoundTable
# can let users switch between rounds, and WorkSpace can scope to the
# latest round only.
#
# Default value 1 backfills legacy rows to "首轮", which matches their
# historical interpretation (pre-feature: there was only one logical
# round per row).

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("api", "0066_agenttaskitem_task_uid"),
    ]

    operations = [
        migrations.AddField(
            model_name="agenttaskitem",
            name="inner_round_number",
            field=models.IntegerField(
                default=1,
                db_index=True,
                verbose_name="Inner round number (1=首轮, 2+=增量轮)",
            ),
        ),
        migrations.AddField(
            model_name="agentcollaboration",
            name="inner_round_number",
            field=models.IntegerField(
                default=1,
                db_index=True,
                verbose_name="Inner round number (1=首轮, 2+=增量轮)",
            ),
        ),
    ]
