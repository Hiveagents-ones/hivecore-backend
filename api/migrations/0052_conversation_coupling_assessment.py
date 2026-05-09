from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("api", "0051_project_main_conversation_cascade"),
    ]

    operations = [
        migrations.AddField(
            model_name="conversation",
            name="coupling_assessment",
            field=models.JSONField(
                blank=True,
                help_text=(
                    "Latest coupling estimator output: tier, expected_convergence, "
                    "archetype, reasoning, split_recommendations, true_conflict_centrals"
                ),
                null=True,
                verbose_name="Coupling estimate assessment",
            ),
        ),
    ]
