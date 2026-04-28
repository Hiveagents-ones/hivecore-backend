"""Task 14: _spawn_agent_with_spec 旁路双写 SkillRegistry 的测试。

验证：
- LLM spawn 产出的 AgentSpec 被拆解为 ephemeral persona + knowledge 写入 SkillRegistry
- 任何异常被吞掉，主路径绝不受影响
"""
from __future__ import annotations
from dataclasses import dataclass

import pytest

from orchestration.composer.skill_registry import SkillRegistry


@dataclass
class _Spec:
    agent_id: str = "spawned-1"
    name: str = "Spawned"
    role: str = "backend_dev"
    domains: list = None
    tags: list = None
    system_prompt: str = "你是支付审计专家。"

    def __post_init__(self):
        if self.domains is None:
            self.domains = ["backend"]
        if self.tags is None:
            self.tags = ["security", "audit"]


def test_dual_write_creates_ephemeral_entries(tmp_path):
    from hivecore_core.ones.intent import _composer_dual_write_spawn

    reg = SkillRegistry(tmp_path / "skills.json")
    spec = _Spec()
    _composer_dual_write_spawn(spec=spec, project_id="p1", registry=reg)

    eph = list(reg.list_ephemeral("p1"))
    assert len(eph) >= 1
    assert any(e.skill_type == "persona" for e in eph)


def test_dual_write_swallows_exceptions(tmp_path):
    """主路径不允许被旁路异常打断。"""
    from hivecore_core.ones.intent import _composer_dual_write_spawn

    # 故意传 None 触发异常
    _composer_dual_write_spawn(spec=None, project_id="p1", registry=None)
    # 不抛异常即通过
