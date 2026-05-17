"""装配器：从 Preset 产出 AssemblyOutput。

阶段 1 仅支持 persona / persona_modifier / workflow / knowledge 四类的装配。
阶段 2 G4 扩展为 8 类全量装配：tools (MCP servers) / gates (hooks) /
memory (memory_config) / collaboration (collaboration_config)。新行为由
``settings.COMPOSER_FULL_ASSEMBLY``（默认 True）控制，可回退到阶段 1。
"""
from __future__ import annotations

from typing import Mapping

from orchestration.composer.models import (
    AgentBody, AssemblyOutput, CollaborationSkill, GatesSkill, KnowledgeSkill,
    MemorySkill, PersonaSkill, PersonaModifierSkill, Preset, SkillBase,
    ToolsSkill, WorkflowSkill,
)
from orchestration.composer.skill_conflict import ConflictWarning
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

        阶段 2 G4：8 类 skill 全量 dispatch（tools/gates/memory/collaboration
        + 原有 persona/persona_modifier/workflow/knowledge）。``settings``
        中 ``COMPOSER_FULL_ASSEMBLY=False`` 时回退到阶段 1 行为。

        Args:
            preset (`Preset`):
                装配输入

        Returns:
            `AssemblyOutput`:
                装配产物
        """
        # 阶段 2 G4: feature flag —— 关闭后只走 persona/workflow/knowledge 老路径
        try:
            from django.conf import settings
            full_assembly = getattr(settings, 'COMPOSER_FULL_ASSEMBLY', True)
        except Exception:
            # Django 未配置时（如纯单测环境）默认走全量装配
            full_assembly = True

        body = AgentBody.for_tier(preset.body_tier)
        warnings: list = []
        persona_chunks: list[str] = []
        workflow_chunks: list[str] = []
        knowledge_chunks: list[str] = []
        skill_files: dict[str, str] = {}
        mcp_servers: dict[str, dict] = {}
        hooks: dict[str, list[dict]] = {}
        memory_config: dict = {}
        collaboration_config: dict = {}

        for sid in preset.skill_ids:
            skill = self._resolve(sid)
            if skill is None:
                warnings.append(ConflictWarning(
                    code='unresolved',
                    message=f'skill_id not resolvable: {sid}',
                ))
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
            elif isinstance(skill, ToolsSkill):
                # 阶段 2 G4: MCP servers dispatch
                if not full_assembly:
                    continue
                for srv_name, srv_cfg in (skill.mcp_servers or {}).items():
                    if srv_name in mcp_servers:
                        warnings.append(ConflictWarning(
                            code='duplicate_mcp_server',
                            message=(
                                f'MCP server {srv_name} overridden by '
                                f'{skill.skill_id}'
                            ),
                            related=[skill.skill_id],
                        ))
                    mcp_servers[srv_name] = srv_cfg
            elif isinstance(skill, GatesSkill):
                # 阶段 2 G4: hooks dispatch（同时把 skill 自身 hooks 累加到产物）
                if not full_assembly:
                    continue
                for event, hook_list in (skill.hooks or {}).items():
                    if event in hooks and hooks[event]:
                        warnings.append(ConflictWarning(
                            code='hook_event_overlap',
                            message=(
                                f'event {event} has hooks from multiple skills'
                            ),
                            related=[skill.skill_id],
                        ))
                    hooks.setdefault(event, []).extend(hook_list)
            elif isinstance(skill, MemorySkill):
                if not full_assembly:
                    continue
                memory_config.update(skill.memory_config or {})
            elif isinstance(skill, CollaborationSkill):
                if not full_assembly:
                    continue
                collaboration_config.update(skill.collaboration_config or {})

        system_prompt = "\n".join(c for c in persona_chunks if c)
        claude_md_parts = [
            *(c for c in persona_chunks if c),
            *(c for c in workflow_chunks if c),
            *(c for c in knowledge_chunks if c),
        ]
        claude_md = "\n".join(claude_md_parts)

        # 跨 skill 冲突检测 (阶段 2 G6)
        if full_assembly:
            resolved_skills = [self._resolve(sid) for sid in preset.skill_ids]
            resolved_skills = [s for s in resolved_skills if s is not None]
            from .skill_conflict import detect_cross_skill_conflicts
            warnings.extend(detect_cross_skill_conflicts(resolved_skills, body))

        return AssemblyOutput(
            claude_md=claude_md,
            skill_files=skill_files,
            mcp_servers=mcp_servers,
            hooks=hooks,
            memory_config=memory_config,
            collaboration_config=collaboration_config,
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
