from __future__ import annotations
from pathlib import Path

import pytest

from orchestration.composer.composer import Composer
from orchestration.composer.models import (
    BodyTier, Preset, PersonaSkill, WorkflowSkill, KnowledgeSkill,
)
from orchestration.composer.skill_registry import SkillEntry, SkillRegistry


@pytest.fixture()
def reg(tmp_path: Path) -> SkillRegistry:
    return SkillRegistry(tmp_path / "skills.json")


def test_assemble_persona_only(reg: SkillRegistry):
    skill = PersonaSkill(
        skill_id="p1", name="P1", prompt_section="你是助手。",
    )
    composer = Composer(registry=reg, builtin_skills={"p1": skill})
    out = composer.assemble(Preset(BodyTier.WORKSHOP, ["p1"], role="dev"))
    assert "你是助手。" in out.claude_md
    assert out.system_prompt == "你是助手。"


def test_assemble_persona_workflow_knowledge_concatenation(reg: SkillRegistry):
    skills = {
        "p1": PersonaSkill(skill_id="p1", name="P", prompt_section="A"),
        "w1": WorkflowSkill(skill_id="w1", name="W", prompt_section="B"),
        "k1": KnowledgeSkill(skill_id="k1", name="K", skill_md="# Knowledge\nC"),
    }
    composer = Composer(registry=reg, builtin_skills=skills)
    out = composer.assemble(Preset(BodyTier.WORKSHOP, ["p1", "w1", "k1"], role="dev"))
    assert "A" in out.claude_md
    assert "B" in out.claude_md
    assert "k1/SKILL.md" in out.skill_files
    assert "# Knowledge" in out.skill_files["k1/SKILL.md"]


def test_assemble_unknown_skill_warns(reg: SkillRegistry):
    composer = Composer(registry=reg, builtin_skills={})
    out = composer.assemble(Preset(BodyTier.WORKSHOP, ["missing"], role="dev"))
    # warnings 现在是 ConflictWarning 实例（阶段 2 G6）
    assert any("missing" in getattr(w, "message", str(w)) for w in out.warnings)


def test_assemble_role_substitution(reg: SkillRegistry):
    skill = PersonaSkill(skill_id="p", name="P", prompt_section="你是 {role}。")
    composer = Composer(registry=reg, builtin_skills={"p": skill})
    out = composer.assemble(Preset(BodyTier.WORKSHOP, ["p"], role="dev"))
    assert "你是 dev。" in out.claude_md
