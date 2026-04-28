"""装配器：从 Preset 产出 AssemblyOutput。

阶段 1 仅支持 persona / persona_modifier / workflow / knowledge 四类的装配，
满足"4 个 legacy template 等价复刻"。其余 4 类（tools/gates/memory/collaboration）
在后续阶段添加，此处不做。
"""
from __future__ import annotations

from typing import Mapping

from orchestration.composer.models import (
    AgentBody, AssemblyOutput, KnowledgeSkill,
    PersonaSkill, PersonaModifierSkill, Preset, SkillBase,
    WorkflowSkill,
)
from orchestration.composer.skill_registry import SkillRegistry


class Composer:
    """装配器：输入 Preset，输出 AssemblyOutput。

    Args:
        registry (`SkillRegistry`):
            Skill 注册表，用于解析已发布的磁盘 skill（阶段 1 暂未实装）
        builtin_skills (`Mapping[str, SkillBase] | None`, optional):
            内置 skill 映射，key 为 skill_id
    """

    def __init__(
        self,
        registry: SkillRegistry,
        builtin_skills: Mapping[str, SkillBase] | None = None,
    ) -> None:
        self.registry = registry
        self.builtin = dict(builtin_skills or {})

    def _resolve(self, skill_id: str) -> SkillBase | None:
        """按 skill_id 解析 skill 对象。

        Args:
            skill_id (`str`):
                Skill 的唯一标识符

        Returns:
            `SkillBase | None`:
                找到则返回 skill，否则 None
        """
        if skill_id in self.builtin:
            return self.builtin[skill_id]
        # 已发布 skill 应通过 registry 索引到磁盘 manifest，再 load。
        # 阶段 1 暂未实装磁盘 skill，留作将来扩展点。
        return None

    def assemble(self, preset: Preset) -> AssemblyOutput:
        """装配 Preset 为 AssemblyOutput。

        只处理 persona / persona_modifier / workflow / knowledge 四类；
        tools / gates / memory / collaboration 静默跳过（阶段 3+ 实装）。

        Args:
            preset (`Preset`):
                装配输入

        Returns:
            `AssemblyOutput`:
                装配产物
        """
        body = AgentBody.for_tier(preset.body_tier)  # noqa: F841  保留供后续阶段使用
        warnings: list[str] = []
        persona_chunks: list[str] = []
        workflow_chunks: list[str] = []
        knowledge_chunks: list[str] = []
        skill_files: dict[str, str] = {}

        for sid in preset.skill_ids:
            skill = self._resolve(sid)
            if skill is None:
                warnings.append(f"skill_id not resolvable: {sid}")
                continue

            if isinstance(skill, (PersonaSkill, PersonaModifierSkill)):
                persona_chunks.append(_render(skill.prompt_section, role=preset.role))
            elif isinstance(skill, WorkflowSkill):
                workflow_chunks.append(_render(skill.prompt_section, role=preset.role))
            elif isinstance(skill, KnowledgeSkill):
                knowledge_chunks.append(_render(skill.skill_md, role=preset.role))
                skill_files[f"{skill.skill_id}/SKILL.md"] = _render(
                    skill.skill_md, role=preset.role,
                )
            # tools / gates / memory / collaboration：阶段 3+ 实装，此处静默跳过

        system_prompt = "\n".join(c for c in persona_chunks if c)
        claude_md_parts = [
            *(c for c in persona_chunks if c),
            *(c for c in workflow_chunks if c),
            *(c for c in knowledge_chunks if c),
        ]
        claude_md = "\n".join(claude_md_parts)

        return AssemblyOutput(
            claude_md=claude_md,
            skill_files=skill_files,
            mcp_servers={},
            hooks={},
            system_prompt=system_prompt,
            warnings=warnings,
        )


def _render(template: str, *, role: str) -> str:
    """将 prompt 模板中的 {role} 占位符替换为实际角色名。

    Args:
        template (`str`):
            含 {role} 占位符的模板字符串
        role (`str`):
            要替换进去的角色名

    Returns:
        `str`:
            替换后的字符串
    """
    return template.replace("{role}", role)
