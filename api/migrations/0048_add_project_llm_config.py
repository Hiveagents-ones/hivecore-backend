# -*- coding: utf-8 -*-
"""Add Project.llm_config JSONField for sandbox-llm override.

Consumed by orchestration.tasks._get_llm_config. Supports single-profile
or multi-profile dict shape. Switch LLM via Django admin or
``Project.objects.update(llm_config=...)`` — takes effect on next fire,
no celery restart needed. Acceptance stays on ACCEPTANCE_LLM_* env.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("api", "0047_v124_refresh_agent_template"),
    ]

    operations = [
        migrations.AddField(
            model_name="project",
            name="llm_config",
            field=models.JSONField(
                blank=True,
                default=None,
                help_text=(
                    "sandbox-llm 切换配置。支持 {base_url, api_key, model} "
                    "单 profile 或 {active: name, profiles: {...}} 多 profile。"
                    "空值走 AWS Secret / .env fallback(保持 qwen3.5-plus)。"
                    "Acceptance 独立,不受此字段影响。"
                ),
                null=True,
                verbose_name="LLM provider override",
            ),
        ),
    ]
