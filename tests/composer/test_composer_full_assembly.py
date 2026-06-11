"""Composer 阶段 2 G4+G6 装配测试：

- 4 类 skill (tools/gates/memory/collaboration) 的 dispatch
- 跨 skill 冲突检测 (multiple_personas / hook_event_overlap)
- AssemblyOutput.warnings 累积 ConflictWarning 实例
"""
from __future__ import annotations

from pathlib import Path

import pytest

from orchestration.composer.composer import Composer
from orchestration.composer.models import (
    BodyTier, CollaborationSkill, GatesSkill, MemorySkill, PersonaSkill,
    Preset, ToolsSkill,
)
from orchestration.composer.skill_conflict import (
    ConflictWarning, detect_hook_conflicts, detect_persona_conflicts,
)
from orchestration.composer.skill_registry import SkillRegistry


@pytest.fixture()
def reg(tmp_path: Path) -> SkillRegistry:
    return SkillRegistry(tmp_path / "skills.json")


def test_composer_dispatches_tools_skill(reg: SkillRegistry):
    tools = ToolsSkill(
        skill_id='probe-tools', mcp_servers={'fs': {'cmd': '/bin/fs'}},
    )
    composer = Composer(registry=reg, builtin_skills={'probe-tools': tools})
    out = composer.assemble(Preset(
        body_tier=BodyTier.WORKSHOP,
        skill_ids=['probe-tools'],
        role='code-backend',
    ))
    assert 'fs' in out.mcp_servers
    assert out.mcp_servers['fs'] == {'cmd': '/bin/fs'}


def test_composer_dispatches_gates_skill(reg: SkillRegistry):
    g = GatesSkill(
        skill_id='probe-gates', hooks={'PreToolUse': [{'cmd': 'echo'}]},
    )
    composer = Composer(registry=reg, builtin_skills={'probe-gates': g})
    out = composer.assemble(Preset(
        body_tier=BodyTier.WORKSHOP,
        skill_ids=['probe-gates'],
        role='code-backend',
    ))
    assert 'PreToolUse' in out.hooks
    assert out.hooks['PreToolUse'] == [{'cmd': 'echo'}]


def test_composer_dispatches_memory_and_collaboration(reg: SkillRegistry):
    m = MemorySkill(
        skill_id='m1', memory_config={'long_term_enabled': True},
    )
    c = CollaborationSkill(
        skill_id='c1', collaboration_config={'peer_agents': ['a1']},
    )
    composer = Composer(
        registry=reg, builtin_skills={'m1': m, 'c1': c},
    )
    out = composer.assemble(Preset(
        body_tier=BodyTier.WORKSHOP,
        skill_ids=['m1', 'c1'],
        role='code-backend',
    ))
    assert out.memory_config.get('long_term_enabled') is True
    assert out.collaboration_config.get('peer_agents') == ['a1']


def test_detect_persona_conflicts_warns_on_multiple():
    skills = [
        PersonaSkill(skill_id='p1', prompt_section='hi'),
        PersonaSkill(skill_id='p2', prompt_section='bye'),
    ]
    warnings = detect_persona_conflicts(skills)
    assert len(warnings) == 1
    assert warnings[0].code == 'multiple_personas'
    assert set(warnings[0].related) == {'p1', 'p2'}


def test_detect_persona_conflicts_silent_on_single():
    skills = [PersonaSkill(skill_id='p1', prompt_section='hi')]
    assert detect_persona_conflicts(skills) == []


def test_detect_hook_conflicts_warns_on_event_overlap():
    skills = [
        GatesSkill(skill_id='g1', hooks={'PreToolUse': [{'cmd': 'a'}]}),
        GatesSkill(skill_id='g2', hooks={'PreToolUse': [{'cmd': 'b'}]}),
    ]
    warnings = detect_hook_conflicts(skills)
    assert len(warnings) == 1
    assert warnings[0].code == 'hook_event_overlap'
    assert set(warnings[0].related) == {'g1', 'g2'}


def test_detect_hook_conflicts_silent_when_disjoint():
    skills = [
        GatesSkill(skill_id='g1', hooks={'PreToolUse': [{'cmd': 'a'}]}),
        GatesSkill(skill_id='g2', hooks={'PostToolUse': [{'cmd': 'b'}]}),
    ]
    assert detect_hook_conflicts(skills) == []


def test_composer_includes_conflict_warnings_in_output(reg: SkillRegistry):
    composer = Composer(registry=reg, builtin_skills={
        'p1': PersonaSkill(skill_id='p1', prompt_section='a'),
        'p2': PersonaSkill(skill_id='p2', prompt_section='b'),
    })
    out = composer.assemble(Preset(
        body_tier=BodyTier.WORKSHOP,
        skill_ids=['p1', 'p2'],
        role='code-backend',
    ))
    codes = [w.code for w in out.warnings if isinstance(w, ConflictWarning)]
    assert 'multiple_personas' in codes


def test_composer_duplicate_mcp_server_warns(reg: SkillRegistry):
    t1 = ToolsSkill(skill_id='t1', mcp_servers={'fs': {'cmd': '/bin/fs-1'}})
    t2 = ToolsSkill(skill_id='t2', mcp_servers={'fs': {'cmd': '/bin/fs-2'}})
    composer = Composer(registry=reg, builtin_skills={'t1': t1, 't2': t2})
    out = composer.assemble(Preset(
        body_tier=BodyTier.WORKSHOP,
        skill_ids=['t1', 't2'],
        role='code-backend',
    ))
    codes = [w.code for w in out.warnings if isinstance(w, ConflictWarning)]
    assert 'duplicate_mcp_server' in codes
    # 后载入 skill 覆盖先载入的
    assert out.mcp_servers['fs'] == {'cmd': '/bin/fs-2'}
