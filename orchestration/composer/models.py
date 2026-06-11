"""装配的核心数据契约：

- BodyTier:   5 档位枚举
- AgentBody:  躯壳（permission_ceiling + lifecycle_hooks 等）
- SkillBase + 7 子类: 7 类 skill 各自的载体
- Preset:     装配输入（body + skill_ids + role）
- AssemblyOutput: 装配产物（CLAUDE.md / skills/* / mcp.json / hooks.json）
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class BodyTier(str, Enum):
    SANDBOXED = "sandboxed"
    READER = "reader"
    COMMUNICATOR = "communicator"
    WORKSHOP = "workshop"
    ADMIN = "admin"


_TIER_PERMISSIONS: dict[BodyTier, dict[str, Any]] = {
    BodyTier.SANDBOXED: {
        "network": False, "bash": False, "filesystem": "ro", "git": "none",
    },
    BodyTier.READER: {
        "network": True, "bash": False, "filesystem": "ro", "git": "none",
    },
    BodyTier.COMMUNICATOR: {
        "network": True, "bash": False, "filesystem": "ro", "git": "none",
    },
    BodyTier.WORKSHOP: {
        "network": True, "bash": True, "filesystem": "rw", "git": "push",
    },
    BodyTier.ADMIN: {
        "network": True, "bash": True, "filesystem": "rw", "git": "push",
        "service_mgmt": True,
    },
}


@dataclass
class AgentBody:
    tier: BodyTier
    permission_ceiling: dict[str, Any]

    @classmethod
    def for_tier(cls, tier: BodyTier | str) -> "AgentBody":
        if isinstance(tier, str):
            try:
                tier = BodyTier(tier)
            except ValueError as e:
                raise ValueError(f"Unknown body tier: {tier!r}") from e
        return cls(tier=tier, permission_ceiling=dict(_TIER_PERMISSIONS[tier]))


@dataclass
class SkillBase:
    skill_id: str
    name: str = ""
    skill_type: str = ""  # 子类填
    slot_class: str = ""  # 子类填


@dataclass
class PersonaSkill(SkillBase):
    prompt_section: str = ""
    skill_type: str = "persona"
    slot_class: str = "persona"


@dataclass
class PersonaModifierSkill(SkillBase):
    prompt_section: str = ""
    skill_type: str = "persona_modifier"
    slot_class: str = "persona"  # 装到 persona slot 上做修饰


@dataclass
class KnowledgeSkill(SkillBase):
    skill_md: str = ""  # 写到 .claude/skills/{skill_id}/SKILL.md 的内容
    references: dict[str, str] = field(default_factory=dict)  # filename -> content
    tags: list[str] = field(default_factory=list)
    skill_type: str = "knowledge"
    slot_class: str = "knowledge"


@dataclass
class WorkflowSkill(SkillBase):
    """工作方法（hook 订阅式）。

    hooks: { event_name: [{phase, action_prompt}] }
    """
    hook_subscriptions: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    prompt_section: str = ""  # 可选：注入到 system_prompt 里的工作流概述
    skill_type: str = "workflow"
    slot_class: str = "workflow"


@dataclass
class ToolsSkill(SkillBase):
    mcp_servers: dict[str, dict[str, Any]] = field(default_factory=dict)
    requires_permissions: list[str] = field(default_factory=list)
    skill_type: str = "tools"
    slot_class: str = "tools"


@dataclass
class GatesSkill(SkillBase):
    hard_gates: list[str] = field(default_factory=list)
    soft_gates: list[str] = field(default_factory=list)
    # 阶段 2 G4: 钩子注册映射 { event: [{cmd / matcher / ...}] }
    hooks: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    skill_type: str = "gates"
    slot_class: str = "gates"


@dataclass
class MemorySkill(SkillBase):
    backend: str = "context"  # context / short_term / long_term
    config: dict[str, Any] = field(default_factory=dict)
    # 阶段 2 G4: 装配产物里的 memory_config 累积入口
    memory_config: dict[str, Any] = field(default_factory=dict)
    skill_type: str = "memory"
    slot_class: str = "memory"


@dataclass
class CollaborationSkill(SkillBase):
    capabilities: list[str] = field(default_factory=list)
    prompt_section: str = ""
    # 阶段 2 G4: 装配产物里的 collaboration_config 累积入口
    collaboration_config: dict[str, Any] = field(default_factory=dict)
    skill_type: str = "collaboration"
    slot_class: str = "collaboration"


@dataclass
class Preset:
    """装配输入。"""
    body_tier: BodyTier
    skill_ids: list[str]
    role: str = ""


@dataclass
class AssemblyOutput:
    """装配产物。

    阶段 2 G4 起新增 ``memory_config`` / ``collaboration_config`` 两个累积位；
    ``warnings`` 字段同时容纳旧的 ``str`` 和新的 ``ConflictWarning`` 实例，调用
    方按 ``isinstance`` 区分处理。
    """
    claude_md: str
    skill_files: dict[str, str] = field(default_factory=dict)
    mcp_servers: dict[str, dict[str, Any]] = field(default_factory=dict)
    hooks: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    memory_config: dict[str, Any] = field(default_factory=dict)
    collaboration_config: dict[str, Any] = field(default_factory=dict)
    system_prompt: str = ""
    warnings: list = field(default_factory=list)
