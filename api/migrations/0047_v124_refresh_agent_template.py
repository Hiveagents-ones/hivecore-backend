# -*- coding: utf-8 -*-
"""v124: re-run template inference on all agents.

Migration 0045 populated templates correctly by name, but agents
created afterward via the API (execution/views.py:1105 / :1186)
omitted the field, so Django applied the model default
(``code-frontend``) regardless of role. Result observed in prod:

  后端开发工程师 → code-backend:   64  ✓
  后端开发工程师 → code-frontend:  188 ✗   (default fallback)

Downstream damage: ``_auto_partition_repos`` groups agents by
template, so a project with a mislabeled backend agent ends up with
a single frontend repo, both agents contend for port 3000, and the
backend agent silently writes frontend code. v124 fixes the create
sites to set ``template`` explicitly; this migration cleans existing
dirty rows.
"""

from django.db import migrations


# Keep in sync with execution.views._infer_template_from_name and
# api/migrations/0045_populate_agent_template.py.  Expanded here to
# cover non-technical roles added in v124 (content/product/ops/...).
_RULES = [
    (["后端", "backend", "全栈"], "code-backend"),
    (["前端", "frontend", "fullstack"], "code-frontend"),
    (["ui", "设计", "design", "ux"], "design"),
    (
        ["分析", "策划", "调研", "research", "内容", "创作",
         "客服", "运营", "物流", "市场", "编辑", "文案",
         "产品", "法务"],
        "research",
    ),
]


def _infer(name: str) -> str:
    name_lower = (name or "").lower()
    for keywords, template in _RULES:
        if any(kw.lower() in name_lower for kw in keywords):
            return template
    return "code-frontend"


def refresh_templates(apps, schema_editor):
    Agent = apps.get_model("api", "Agent")
    updated = 0
    total = 0
    for agent in Agent.objects.all().only("id", "name", "template"):
        total += 1
        expected = _infer(agent.name)
        if agent.template != expected:
            agent.template = expected
            agent.save(update_fields=["template"])
            updated += 1
    print(
        f"[v124] Refreshed {updated}/{total} agent templates "
        f"(no-op on {total - updated} already-correct rows)"
    )


def reverse_noop(apps, schema_editor):
    """Reverse is a no-op — we only correct mislabels forward."""
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("api", "0046_add_department"),
    ]

    operations = [
        migrations.RunPython(refresh_templates, reverse_noop),
    ]
