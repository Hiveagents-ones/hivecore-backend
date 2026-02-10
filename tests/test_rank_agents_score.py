# -*- coding: utf-8 -*-
"""Tests for _compute_library_agent_score and helper functions."""
import pytest
from unittest.mock import MagicMock


# Import the functions under test
from execution.suggest_agents import (
    _compute_library_agent_score,
    _skill_match,
    _text_overlap_ratio,
)


def _make_agent(duty="", detail="", tags=None, domains=None, skills=None):
    """Create a mock Agent object."""
    agent = MagicMock()
    agent.duty = duty
    agent.detail = detail
    # Accept both 'tags' and 'skills' for backward compat in tests
    agent.tags = tags or skills or []
    agent.domains = domains or []
    return agent


class TestSkillMatch:
    """Tests for _skill_match helper."""

    def test_exact_match(self):
        assert _skill_match("react", "react") is True

    def test_containment(self):
        assert _skill_match("前端开发", "web前端开发") is True
        assert _skill_match("web前端开发", "前端开发") is True

    def test_underscore_normalization(self):
        assert _skill_match("api_design", "api design") is True
        assert _skill_match("project-management", "project management") is True

    def test_no_match(self):
        assert _skill_match("react", "django") is False
        assert _skill_match("前端", "后端") is False


class TestTextOverlapRatio:
    """Tests for _text_overlap_ratio helper."""

    def test_identical_strings(self):
        assert _text_overlap_ratio("项目经理", "项目经理") == 1.0

    def test_partial_overlap(self):
        ratio = _text_overlap_ratio("项目经理", "项目总策划")
        assert ratio > 0.0  # "项" and "目" overlap

    def test_no_overlap(self):
        ratio = _text_overlap_ratio("abc", "xyz")
        assert ratio == 0.0

    def test_empty_strings(self):
        assert _text_overlap_ratio("", "test") == 0.0
        assert _text_overlap_ratio("test", "") == 0.0


class TestComputeLibraryAgentScore:
    """Tests for _compute_library_agent_score."""

    def test_exact_role_match(self):
        """Agent with exact role match should score high on role dimension."""
        agent = _make_agent(duty="项目经理", skills=["项目管理"], domains=["管理"])
        score = _compute_library_agent_score(agent, "项目经理", [], [])
        assert score >= 0.25  # At least role match score

    def test_irrelevant_agent_scores_low(self):
        """Agent with no relevance should score near zero."""
        agent = _make_agent(
            duty="Web前端开发",
            detail="React TypeScript 前端开发",
            skills=["react", "typescript"],
            domains=["frontend", "web"],
        )
        score = _compute_library_agent_score(agent, "项目经理", ["项目管理", "团队协调"], ["管理"])
        assert score < 0.1  # Should be very low

    def test_skills_structured_match(self):
        """Agent with matching skills in structured field should score well."""
        agent = _make_agent(
            duty="活动策划",
            skills=["活动策划", "创意设计", "场地规划"],
            domains=["活动管理", "策划"],
        )
        score = _compute_library_agent_score(
            agent, "活动策划师", ["活动策划", "创意设计", "场地规划", "流程编排"], ["活动管理"]
        )
        # Should match role (substring) + skills (3/4) + domains (1/1)
        assert score >= 0.5

    def test_skills_text_fallback(self):
        """Agent with skills only in detail text gets partial credit."""
        agent = _make_agent(
            duty="采购",
            detail="负责供应商管理、物料采购谈判、合同签订",
            skills=[],  # Empty structured skills
            domains=[],
        )
        score = _compute_library_agent_score(
            agent, "采购专员", ["供应商管理", "采购谈判"], []
        )
        # Text fallback gives half credit
        assert score > 0.0

    def test_domain_structured_match(self):
        """Agent with matching domains in structured field."""
        agent = _make_agent(
            duty="后端开发",
            skills=["python", "django"],
            domains=["backend", "api", "server"],
        )
        score = _compute_library_agent_score(
            agent, "后端工程师", [], ["backend", "api"]
        )
        assert score >= 0.3  # Role partial + domains full

    def test_chinese_role_partial_overlap(self):
        """Chinese role names with character overlap should partially match."""
        agent = _make_agent(duty="活动项目策划", skills=["活动策划"])
        score = _compute_library_agent_score(agent, "活动策划师", ["活动策划"], [])
        # "活动策划" is contained in "活动项目策划"
        assert score >= 0.4  # Role containment + skill match

    def test_zero_score_for_completely_unrelated(self):
        """Completely unrelated agent scores zero."""
        agent = _make_agent(
            duty="UI/UX Design",
            skills=["figma", "sketch", "prototyping"],
            domains=["design", "ux"],
        )
        score = _compute_library_agent_score(
            agent, "餐饮服务专员", ["餐饮管理", "食品安全"], ["餐饮"]
        )
        assert score < 0.05

    def test_ranking_order_correct(self):
        """More relevant agents should score higher than less relevant ones."""
        # Target: 项目经理, skills=项目管理, 团队协调
        role = "项目经理"
        skills = ["项目管理", "团队协调", "进度管控"]
        domains = ["管理"]

        # Highly relevant agent
        agent_pm = _make_agent(
            duty="项目经理",
            skills=["项目管理", "团队协调", "进度管控", "需求分析"],
            domains=["管理", "项目"],
        )

        # Somewhat relevant
        agent_planner = _make_agent(
            duty="活动总策划",
            skills=["活动策划", "项目管理"],
            domains=["活动管理"],
        )

        # Irrelevant
        agent_frontend = _make_agent(
            duty="Web前端开发",
            skills=["react", "typescript", "css"],
            domains=["frontend", "web"],
        )

        score_pm = _compute_library_agent_score(agent_pm, role, skills, domains)
        score_planner = _compute_library_agent_score(agent_planner, role, skills, domains)
        score_frontend = _compute_library_agent_score(agent_frontend, role, skills, domains)

        assert score_pm > score_planner, f"PM({score_pm}) should > Planner({score_planner})"
        assert score_planner > score_frontend, f"Planner({score_planner}) should > Frontend({score_frontend})"

    def test_empty_role_and_skills(self):
        """Empty inputs should not crash, return 0."""
        agent = _make_agent(duty="测试", skills=["test"])
        score = _compute_library_agent_score(agent, "", [], [])
        assert score == 0.0

    def test_agent_with_empty_fields(self):
        """Agent with all empty fields should score 0."""
        agent = _make_agent(duty="", detail="", skills=[], domains=[])
        score = _compute_library_agent_score(agent, "项目经理", ["管理"], ["项目"])
        assert score == 0.0
