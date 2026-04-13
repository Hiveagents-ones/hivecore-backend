# -*- coding: utf-8 -*-
"""Pure Python tests for orchestration.dept_manager_skills module."""

import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from orchestration.dept_manager_skills import (
    SKILL_DEPT_ASSIGN,
    SKILL_DEPT_CONSENSUS,
    SKILL_DEPT_FIX,
    SKILL_DEPT_MONITOR,
    SKILL_DEPT_REVIEW,
    get_dept_manager_skills,
)

_ALL_SKILLS = [
    SKILL_DEPT_CONSENSUS,
    SKILL_DEPT_ASSIGN,
    SKILL_DEPT_MONITOR,
    SKILL_DEPT_REVIEW,
    SKILL_DEPT_FIX,
]


def test_all_five_skills_defined():
    """All 5 skill constants are non-empty strings longer than 100 chars."""
    for skill in _ALL_SKILLS:
        assert isinstance(skill, str), f"Expected str, got {type(skill)}"
        assert len(skill) > 100, f"Skill too short ({len(skill)} chars): {skill[:50]!r}"


def test_skills_have_yaml_frontmatter():
    """Each skill starts with '---' and contains a closing '---'."""
    for skill in _ALL_SKILLS:
        assert skill.startswith("---"), f"Skill does not start with ---: {skill[:80]!r}"
        # There should be a second '---' after the first line
        rest = skill[3:]
        assert "---" in rest, f"Skill has no closing --- in frontmatter: {skill[:120]!r}"


def test_skills_have_name_and_description():
    """Each skill's frontmatter contains 'name:' and 'description:' fields."""
    for skill in _ALL_SKILLS:
        # Extract frontmatter between first and second '---'
        parts = skill.split("---", 2)
        assert len(parts) >= 3, f"Cannot split frontmatter: {skill[:120]!r}"
        frontmatter = parts[1]
        assert "name:" in frontmatter, f"Missing 'name:' in frontmatter: {frontmatter!r}"
        assert "description:" in frontmatter, (
            f"Missing 'description:' in frontmatter: {frontmatter!r}"
        )


def test_consensus_skill_references_mcp_tools():
    """SKILL_DEPT_CONSENSUS mentions get_agent_status or assign_task."""
    assert "get_agent_status" in SKILL_DEPT_CONSENSUS or "assign_task" in SKILL_DEPT_CONSENSUS, (
        "SKILL_DEPT_CONSENSUS does not reference expected MCP tools"
    )


def test_review_skill_references_qa():
    """SKILL_DEPT_REVIEW mentions trigger_qa or 'QA'."""
    assert "trigger_qa" in SKILL_DEPT_REVIEW or "QA" in SKILL_DEPT_REVIEW, (
        "SKILL_DEPT_REVIEW does not reference QA tooling"
    )


def test_fix_skill_references_incremental():
    """SKILL_DEPT_FIX mentions '增量' or '修复'."""
    assert "增量" in SKILL_DEPT_FIX or "修复" in SKILL_DEPT_FIX, (
        "SKILL_DEPT_FIX does not reference incremental fix concepts"
    )


def test_get_dept_manager_skills_returns_dict():
    """get_dept_manager_skills returns a dict with exactly the 5 expected keys."""
    result = get_dept_manager_skills()
    assert isinstance(result, dict), f"Expected dict, got {type(result)}"
    expected_keys = {"dept-consensus", "dept-assign", "dept-monitor", "dept-review", "dept-fix"}
    assert set(result.keys()) == expected_keys, (
        f"Keys mismatch. Got: {set(result.keys())}, expected: {expected_keys}"
    )
    # Values should be the actual skill content strings
    assert result["dept-consensus"] is SKILL_DEPT_CONSENSUS
    assert result["dept-assign"] is SKILL_DEPT_ASSIGN
    assert result["dept-monitor"] is SKILL_DEPT_MONITOR
    assert result["dept-review"] is SKILL_DEPT_REVIEW
    assert result["dept-fix"] is SKILL_DEPT_FIX


def test_assign_skill_mentions_brief():
    """SKILL_DEPT_ASSIGN mentions 'brief' or 'role_brief'."""
    assert "brief" in SKILL_DEPT_ASSIGN or "role_brief" in SKILL_DEPT_ASSIGN, (
        "SKILL_DEPT_ASSIGN does not mention 'brief' or 'role_brief'"
    )
