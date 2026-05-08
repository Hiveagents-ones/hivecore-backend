from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("api", "0050_add_llm_profile"),
    ]

    operations = [
        migrations.AlterField(
            model_name="project",
            name="main_conversation",
            field=models.OneToOneField(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="as_main_project",
                to="api.conversation",
                verbose_name="Main conversation for requirements",
            ),
        ),
    ]
