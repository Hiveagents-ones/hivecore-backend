"""内置 skill 包：把现有 4 个 agent_template 拆成 (persona + workflow + knowledge)
三段，作为 Composer 的首批内置素材。

拆解原则：保 byte-equivalent。原 CLAUDE_MD 字符串原样进 PersonaSkill.prompt_section
+ WorkflowSkill.prompt_section + KnowledgeSkill.skill_md，由 Composer 按固定顺序拼接。
"""
from __future__ import annotations

from typing import Any

from orchestration.agent_templates import (
    code_backend, code_frontend, design, research,
)
from orchestration.composer.models import (
    BodyTier, KnowledgeSkill, PersonaSkill, SkillBase, WorkflowSkill,
)


def _legacy_split(claude_md: str) -> tuple[str, str, str]:
    """把原 CLAUDE.md 等距拆成 (persona_section, workflow_section, knowledge_section)。

    我们 *不* 真的语义切分——只是把整段当作 persona_section，workflow/knowledge
    section 留空字符串。Composer 拼接顺序 persona + workflow + knowledge 时仍
    byte-equivalent。
    """
    return claude_md, "", ""


def _make(template_name: str, mod: Any) -> dict[str, SkillBase]:
    persona_section, _, _ = _legacy_split(mod.CLAUDE_MD)
    skills: dict[str, SkillBase] = {
        f"persona_legacy_{template_name}": PersonaSkill(
            skill_id=f"persona_legacy_{template_name}",
            name=f"Legacy {template_name} persona",
            prompt_section=persona_section,
        ),
        f"workflow_legacy_{template_name}": WorkflowSkill(
            skill_id=f"workflow_legacy_{template_name}",
            name=f"Legacy {template_name} plan guidance",
            prompt_section=mod.PLAN_GUIDANCE,
        ),
        f"knowledge_legacy_{template_name}_repo": KnowledgeSkill(
            skill_id=f"knowledge_legacy_{template_name}_repo",
            name=f"Legacy {template_name} repo guidance",
            skill_md=mod.REPO_GUIDANCE,
        ),
    }
    return skills


_TEMPLATE_MODS = {
    "code-frontend": code_frontend,
    "code-backend": code_backend,
    "design": design,
    "research": research,
}

BUILTIN_SKILLS: dict[str, SkillBase] = {}
for _name, _mod in _TEMPLATE_MODS.items():
    BUILTIN_SKILLS.update(_make(_name, _mod))


BUILTIN_PRESETS: dict[str, dict[str, Any]] = {
    name: {
        "body_tier": BodyTier.WORKSHOP,
        "skill_ids": [
            f"persona_legacy_{name}",
            f"workflow_legacy_{name}",
            f"knowledge_legacy_{name}_repo",
        ],
    }
    for name in _TEMPLATE_MODS
}
