"""验证 _build_agent_skills 接入 flag 后：

- Flag OFF：完全走老路径（LLM enrich + AI search），不调用 Composer
- Flag ON 但 registry 没命中：fallback 老路径
- Flag ON 且 registry 命中：用 Composer 产物
"""
from __future__ import annotations

import pytest


def test_flag_off_skips_composer(monkeypatch):
    """Flag 关闭时，不应该 import Composer。"""
    monkeypatch.delenv("COMPOSER_BACKED_TEMPLATE", raising=False)
    from orchestration.composer.feature_flags import (
        composer_backed_template_enabled,
    )
    assert composer_backed_template_enabled(project_id="any") is False


def test_flag_on_no_match_falls_back(monkeypatch, tmp_path):
    """Flag 开但 registry 空时返回 None / 信号 fallback。"""
    from orchestration.composer.skill_registry import SkillRegistry
    from orchestration.container_orchestrator import (
        _composer_skill_md_for_agent,
    )
    monkeypatch.setenv("COMPOSER_BACKED_TEMPLATE", "true")
    reg = SkillRegistry(tmp_path / "skills.json")
    reg.save()  # empty
    md = _composer_skill_md_for_agent(
        agent_data={"agent_id": "a", "name": "A", "tags": [], "domains": ["frontend"]},
        registry=reg,
    )
    assert md is None  # fallback 信号


def test_flag_on_with_skill_ids_returns_composer_product(monkeypatch, tmp_path):
    """Flag ON + agent_data 含 skill_ids 时，helper 返回 Composer 产物。

    用 builtin skills（不依赖 SkillRegistry 文件），让 Composer 装出真实产物。
    """
    monkeypatch.setenv("COMPOSER_BACKED_TEMPLATE", "true")
    from orchestration.composer.skill_registry import SkillRegistry
    from orchestration.container_orchestrator import (
        _composer_skill_md_for_agent,
    )
    reg = SkillRegistry(tmp_path / "skills.json")
    # 用 BUILTIN_SKILLS 中的 skill_id（这些在 Composer 内部能直接命中 builtin）
    md = _composer_skill_md_for_agent(
        agent_data={
            "agent_id": "Agent-test-1",
            "name": "Test Agent",
            "role": "frontend_dev",
            "tags": ["frontend"],
            "domains": ["frontend"],
            "skill_ids": ["persona_legacy_code-frontend"],  # builtin skill from Task 6
        },
        registry=reg,
    )
    assert md is not None, "Composer should produce SKILL.md when skill_ids are present"
    assert md.startswith("---\n")  # has frontmatter
    assert "name: Agent-test-1" in md  # frontmatter has agent_id
    assert len(md) > 100  # not trivial empty
