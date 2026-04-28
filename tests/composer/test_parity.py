"""Parity tests: Composer 产物必须等价于现有 4 个 agent_template +
_build_agent_skills 路径的产物。

本任务先建立骨架，断言 fixture 存在；真正的等价比对在 Task 9-10。
"""
from __future__ import annotations
from pathlib import Path

import pytest

FIXTURES = Path(__file__).resolve().parent.parent / "composer_parity_fixtures"
TEMPLATE_DIR = FIXTURES / "templates"
BUILD_SKILLS_DIR = FIXTURES / "build_skills"


def test_template_fixtures_present():
    files = list(TEMPLATE_DIR.glob("*.md"))
    assert len(files) >= 16, (
        f"Expected ≥ 16 template fixtures, got {len(files)}. "
        f"Run scripts/record_template_fixtures.py first."
    )


def test_build_skills_fixtures_present():
    skill_files = list(BUILD_SKILLS_DIR.rglob("SKILL.md"))
    assert len(skill_files) >= 3, (
        f"Expected ≥ 3 _build_agent_skills fixtures, got {len(skill_files)}. "
        f"Run scripts/record_build_skills_fixtures.py first."
    )


@pytest.mark.parametrize("fixture_path", sorted(TEMPLATE_DIR.glob("*.md")))
def test_template_fixture_well_formed(fixture_path: Path):
    content = fixture_path.read_text(encoding="utf-8")
    assert "=== CLAUDE_MD ===" in content
    assert "=== PLAN_GUIDANCE ===" in content
    assert "=== REPO_GUIDANCE ===" in content
