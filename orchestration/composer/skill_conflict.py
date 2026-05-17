"""Composer 跨 skill 冲突检测（阶段 2 G6）。

提供 ``ConflictWarning`` 数据载体和检测函数，由 ``Composer.assemble`` 在装配
完成前调用，结果累积到 ``AssemblyOutput.warnings``。
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class ConflictWarning:
    """单条冲突告警。

    Args:
        code (`str`):
            告警类型代码（如 ``multiple_personas`` / ``hook_event_overlap``）
        message (`str`):
            人类可读的告警描述
        severity (`str`, optional):
            告警级别，默认 ``warning``；可取 ``info`` / ``warning`` / ``error``
        related (`list[str]`, optional):
            相关 skill_id 列表，便于前端定位冲突来源
    """

    code: str
    message: str
    severity: str = 'warning'
    related: list[str] = field(default_factory=list)


def detect_persona_conflicts(skills) -> list['ConflictWarning']:
    """检测多 persona 共载场景。

    Args:
        skills (`list[SkillBase]`):
            已解析的 skill 对象列表

    Returns:
        `list[ConflictWarning]`:
            每发现一个多 persona 冲突返回一条告警；无冲突返回空列表
    """
    from .models import PersonaSkill
    personas = [s for s in skills if isinstance(s, PersonaSkill)]
    if len(personas) <= 1:
        return []
    return [ConflictWarning(
        code='multiple_personas',
        message=(
            '装载多个 persona skill (合并 prompt 可能稀释角色定位): '
            f'{[p.skill_id for p in personas]}'
        ),
        severity='warning',
        related=[p.skill_id for p in personas],
    )]


def detect_hook_conflicts(skills) -> list['ConflictWarning']:
    """检测多 gates skill 注册同一 hook event 的冲突。

    Args:
        skills (`list[SkillBase]`):
            已解析的 skill 对象列表

    Returns:
        `list[ConflictWarning]`:
            每个被多个 skill 注册的 event 返回一条告警
    """
    from .models import GatesSkill
    gates = [s for s in skills if isinstance(s, GatesSkill)]
    by_event: dict[str, list[str]] = {}
    for g in gates:
        for evt in (g.hooks or {}).keys():
            by_event.setdefault(evt, []).append(g.skill_id)
    warnings: list[ConflictWarning] = []
    for evt, sids in by_event.items():
        if len(sids) > 1:
            warnings.append(ConflictWarning(
                code='hook_event_overlap',
                message=f'event {evt} 被多个 gates skill 注册 hook: {sids}',
                severity='info',
                related=sids,
            ))
    return warnings


def detect_cross_skill_conflicts(skills, body) -> list['ConflictWarning']:
    """组合所有跨 skill 冲突检测。

    Args:
        skills (`list[SkillBase]`):
            已解析的 skill 对象列表
        body (`AgentBody`):
            装配的躯壳，保留供未来 body↔skill 兼容性检测使用

    Returns:
        `list[ConflictWarning]`:
            所有检测到的冲突告警
    """
    return (
        detect_persona_conflicts(skills)
        + detect_hook_conflicts(skills)
    )
