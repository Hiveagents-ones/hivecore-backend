# -*- coding: utf-8 -*-
"""Populate template field for existing agents based on name patterns."""

from django.db import migrations


def populate_templates(apps, schema_editor):
    """Set template for existing agents based on their name."""
    Agent = apps.get_model("api", "Agent")

    # Mapping: agent name keywords → template
    # Order matters: first match wins
    rules = [
        (["后端", "backend", "全栈"], "code-backend"),
        (["前端", "frontend", "fullstack"], "code-frontend"),
        (["UI", "ui", "设计", "design", "UX", "ux"], "design"),
        (["分析", "策划", "调研", "research", "内容", "创作",
          "客服", "运营", "物流", "市场"], "research"),
    ]

    for agent in Agent.objects.all():
        name_lower = agent.name.lower()
        matched = False
        for keywords, template in rules:
            if any(kw.lower() in name_lower for kw in keywords):
                agent.template = template
                agent.save(update_fields=["template"])
                matched = True
                break
        if not matched:
            # Default: code-frontend (most common)
            agent.template = "code-frontend"
            agent.save(update_fields=["template"])


def reverse_populate(apps, schema_editor):
    """Reset all templates to default."""
    Agent = apps.get_model("api", "Agent")
    Agent.objects.all().update(template="code-frontend")


class Migration(migrations.Migration):

    dependencies = [
        ("api", "0044_add_agent_template"),
    ]

    operations = [
        migrations.RunPython(populate_templates, reverse_populate),
    ]
