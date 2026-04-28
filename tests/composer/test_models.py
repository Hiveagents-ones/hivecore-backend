from __future__ import annotations

import pytest

from orchestration.composer.models import (
    AgentBody, BodyTier, Preset, AssemblyOutput,
    PersonaSkill, KnowledgeSkill, WorkflowSkill, GatesSkill,
)


def test_body_tier_permissions():
    body = AgentBody.for_tier(BodyTier.WORKSHOP)
    assert body.permission_ceiling["bash"] is True
    assert body.permission_ceiling["filesystem"] == "rw"
    assert body.permission_ceiling["git"] == "push"


def test_body_sandboxed_no_bash():
    body = AgentBody.for_tier(BodyTier.SANDBOXED)
    assert body.permission_ceiling["bash"] is False
    assert body.permission_ceiling["network"] is False


def test_persona_skill_exposes_prompt_section():
    skill = PersonaSkill(
        skill_id="persona_dev",
        name="开发者人格",
        prompt_section="你是一个严谨的开发者。",
    )
    assert skill.skill_type == "persona"
    assert skill.slot_class == "persona"
    assert "严谨" in skill.prompt_section


def test_knowledge_skill_exposes_skill_md():
    skill = KnowledgeSkill(
        skill_id="knowledge_react",
        name="React SPA 知识",
        skill_md="# React SPA\n...",
        tags=["react", "frontend"],
    )
    assert skill.skill_md.startswith("# React")


def test_preset_can_hold_skills():
    preset = Preset(
        body_tier=BodyTier.WORKSHOP,
        skill_ids=["persona_dev", "knowledge_react"],
        role="frontend_dev",
    )
    assert preset.role == "frontend_dev"
    assert "persona_dev" in preset.skill_ids


def test_assembly_output_fields():
    out = AssemblyOutput(
        claude_md="# CLAUDE\n",
        skill_files={"persona_dev/SKILL.md": "..."},
        mcp_servers={"reflection": {"command": "..."}},
        hooks={"on_ready": []},
        system_prompt="...",
    )
    assert "persona_dev/SKILL.md" in out.skill_files


def test_invalid_body_tier_rejected():
    with pytest.raises(ValueError):
        AgentBody.for_tier("nonexistent")  # type: ignore[arg-type]
