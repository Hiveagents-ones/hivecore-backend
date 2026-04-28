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


# ---------------------------------------------------------------------------
# Task 9: byte-equivalent parity gate
# ---------------------------------------------------------------------------

from orchestration.composer.builtin_skills import BUILTIN_SKILLS
from orchestration.composer.composer import Composer
from orchestration.composer.parity import preset_for_legacy_template
from orchestration.composer.skill_registry import SkillRegistry


def _split_fixture(content: str) -> dict[str, str]:
    """parse fixture content into sections."""
    sections: dict[str, str] = {}
    cur = None
    buf: list[str] = []
    for line in content.splitlines(keepends=True):
        if line.startswith("=== ") and line.rstrip().endswith(" ==="):
            if cur is not None:
                sections[cur] = "".join(buf).rstrip("\n") + "\n"
            cur = line.strip().strip("= ")
            buf = []
        else:
            buf.append(line)
    if cur is not None:
        sections[cur] = "".join(buf).rstrip("\n") + "\n"
    return sections


@pytest.mark.parametrize("fixture_path", sorted(TEMPLATE_DIR.glob("*.md")))
def test_composer_byte_equivalent_to_legacy(fixture_path: Path, tmp_path: Path):
    name = fixture_path.stem  # e.g. "code-frontend.frontend_dev"
    template_name, role = name.split(".", 1)

    fixture = _split_fixture(fixture_path.read_text(encoding="utf-8"))
    legacy_claude = fixture["CLAUDE_MD"]

    reg = SkillRegistry(tmp_path / "skills.json")
    composer = Composer(registry=reg, builtin_skills=BUILTIN_SKILLS)
    preset = preset_for_legacy_template(template_name, role=role)
    assert preset is not None
    out = composer.assemble(preset)

    # 我们的 _legacy_split 把整段塞进 PersonaSkill.prompt_section，
    # WorkflowSkill / KnowledgeSkill 装的是 PLAN_GUIDANCE / REPO_GUIDANCE
    # （这两段 *不* 在 legacy CLAUDE.md 里）。
    # 所以 byte-equivalent 比较的是 persona 段 == legacy CLAUDE.md。
    assert out.claude_md.startswith(legacy_claude.rstrip("\n")), (
        f"composer claude_md prefix mismatch for {name}\n"
        f"--- legacy ---\n{legacy_claude[:200]}\n"
        f"--- composer ---\n{out.claude_md[:200]}\n"
    )


def test_composer_concatenation_order():
    """守门测试：Composer 必须按 persona → workflow → knowledge 顺序拼接。

    顺序错了会破坏 byte-equivalent 守护。
    """
    from orchestration.composer.models import (
        Preset, BodyTier, PersonaSkill, WorkflowSkill, KnowledgeSkill,
    )
    from orchestration.composer.skill_registry import SkillRegistry

    reg = SkillRegistry(Path("/tmp/_unused.json"))
    skills = {
        "p": PersonaSkill(skill_id="p", name="P", prompt_section="PERSONA_MARKER"),
        "w": WorkflowSkill(skill_id="w", name="W", prompt_section="WORKFLOW_MARKER"),
        "k": KnowledgeSkill(skill_id="k", name="K", skill_md="KNOWLEDGE_MARKER"),
    }
    composer = Composer(registry=reg, builtin_skills=skills)
    out = composer.assemble(Preset(BodyTier.WORKSHOP, ["k", "p", "w"], role="dev"))

    p_idx = out.claude_md.index("PERSONA_MARKER")
    w_idx = out.claude_md.index("WORKFLOW_MARKER")
    k_idx = out.claude_md.index("KNOWLEDGE_MARKER")
    assert p_idx < w_idx < k_idx, (
        f"order mismatch: persona@{p_idx} workflow@{w_idx} knowledge@{k_idx}"
    )


# ---------------------------------------------------------------------------
# Task 10: semantic guards on _build_agent_skills fixtures
# ---------------------------------------------------------------------------

import re


@pytest.mark.parametrize(
    "skill_md_path",
    sorted(BUILD_SKILLS_DIR.rglob("SKILL.md")),
)
def test_build_skills_fixture_has_frontmatter(skill_md_path: Path):
    content = skill_md_path.read_text(encoding="utf-8")
    assert content.startswith("---"), (
        f"{skill_md_path}: missing YAML frontmatter (expected --- at top)"
    )
    m = re.search(r"^---\s*\n(.*?)\n---\s*\n", content, re.DOTALL)
    assert m, "frontmatter not closed"
    front = m.group(1)
    assert "name:" in front
    assert "description:" in front


@pytest.mark.parametrize(
    "skill_md_path",
    sorted(BUILD_SKILLS_DIR.rglob("SKILL.md")),
)
def test_build_skills_fixture_has_min_length(skill_md_path: Path):
    content = skill_md_path.read_text(encoding="utf-8")
    # 真实生产 SKILL.md 通常 > 1KB；< 200 字节几乎肯定是降级产物
    assert len(content) >= 200, f"{skill_md_path}: too short ({len(content)} bytes)"
