# -*- coding: utf-8 -*-
"""Tests for agent selection bias - library agents vs new (Metaso) agents.

After optimization:
- New agent base score lowered from 0.50 to 0.30
- Library agents with match >= 0.25 get +0.15 reuse bonus

This should encourage reusing existing agents over creating new ones.
"""
import pytest
from unittest.mock import MagicMock

from execution.suggest_agents import (
    _compute_library_agent_score,
    _compute_metaso_estimated_score,
    METASO_BASE_SCORE,
    LIBRARY_REUSE_BONUS,
    LIBRARY_REUSE_THRESHOLD,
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


class TestMetasoVsLibraryBias:
    """Test cases verifying the improved scoring system."""

    def test_scoring_constants(self):
        """Verify the scoring constants are set correctly."""
        print(f"\n[评分常量]")
        print(f"  新Agent基础分 (METASO_BASE_SCORE): {METASO_BASE_SCORE}")
        print(f"  库Agent复用奖励 (LIBRARY_REUSE_BONUS): {LIBRARY_REUSE_BONUS}")
        print(f"  复用奖励阈值 (LIBRARY_REUSE_THRESHOLD): {LIBRARY_REUSE_THRESHOLD}")

        assert METASO_BASE_SCORE == 0.30, "New agent base score should be 0.30"
        assert LIBRARY_REUSE_BONUS == 0.15, "Reuse bonus should be 0.15"
        assert LIBRARY_REUSE_THRESHOLD == 0.25, "Reuse threshold should be 0.25"

    def test_perfect_library_agent_vs_metaso(self):
        """A perfect library agent should easily beat a new Metaso agent."""
        agent = _make_agent(
            duty="前端开发",
            detail="精通React、TypeScript、CSS，多年前端开发经验",
            skills=["react", "typescript", "css", "javascript"],
            domains=["frontend", "web"],
        )

        raw_score = _compute_library_agent_score(
            agent,
            role="前端开发",
            skills=["react", "typescript", "css"],
            domains=["frontend"],
        )
        # Apply reuse bonus
        library_score = raw_score + LIBRARY_REUSE_BONUS if raw_score >= LIBRARY_REUSE_THRESHOLD else raw_score
        metaso_score = _compute_metaso_estimated_score({})

        print(f"\n[完美匹配场景]")
        print(f"  库Agent原始分: {raw_score:.3f}")
        print(f"  库Agent最终分: {library_score:.3f} (含复用奖励)")
        print(f"  新Agent分数: {metaso_score:.3f}")
        print(f"  选择结果: {'新Agent' if metaso_score >= library_score else '库Agent'}")

        assert library_score > metaso_score, "Perfect match library agent should beat new agent"

    def test_good_match_library_agent_beats_metaso(self):
        """A good (but not perfect) library agent should now beat Metaso."""
        agent = _make_agent(
            duty="Web前端工程师",
            detail="负责Web前端开发",
            skills=["react", "vue", "javascript"],
            domains=["frontend"],
        )

        raw_score = _compute_library_agent_score(
            agent,
            role="前端开发",
            skills=["react", "typescript", "css"],
            domains=["frontend", "web"],
        )
        library_score = raw_score + LIBRARY_REUSE_BONUS if raw_score >= LIBRARY_REUSE_THRESHOLD else raw_score
        metaso_score = _compute_metaso_estimated_score({})

        print(f"\n[良好匹配场景]")
        print(f"  库Agent原始分: {raw_score:.3f}")
        print(f"  库Agent最终分: {library_score:.3f} (含复用奖励)")
        print(f"  新Agent分数: {metaso_score:.3f}")
        print(f"  选择结果: {'新Agent' if metaso_score >= library_score else '库Agent'}")

        assert library_score > metaso_score, "Good match library agent should beat new agent"

    def test_partial_match_library_agent_beats_metaso(self):
        """A partial match library agent should now beat Metaso (key improvement!)."""
        agent = _make_agent(
            duty="全栈开发",
            skills=["react", "python"],
            domains=["fullstack"],
        )

        raw_score = _compute_library_agent_score(
            agent,
            role="前端开发",
            skills=["react", "typescript", "css"],
            domains=["frontend"],
        )
        library_score = raw_score + LIBRARY_REUSE_BONUS if raw_score >= LIBRARY_REUSE_THRESHOLD else raw_score
        metaso_score = _compute_metaso_estimated_score({})

        print(f"\n[部分匹配场景] - 之前会选新Agent，现在应该选库Agent")
        print(f"  库Agent原始分: {raw_score:.3f}")
        print(f"  获得复用奖励: {raw_score >= LIBRARY_REUSE_THRESHOLD}")
        print(f"  库Agent最终分: {library_score:.3f}")
        print(f"  新Agent分数: {metaso_score:.3f}")
        print(f"  选择结果: {'新Agent' if metaso_score >= library_score else '库Agent'}")

        # This is the key improvement - partial match now wins
        assert library_score > metaso_score, "Partial match should now beat new agent"

    def test_weak_match_still_chooses_metaso(self):
        """A weak match should still choose new agent (this is correct behavior)."""
        agent = _make_agent(
            duty="后端开发",
            skills=["python", "django"],
            domains=["backend"],
        )

        raw_score = _compute_library_agent_score(
            agent,
            role="前端开发",
            skills=["react", "typescript", "css"],
            domains=["frontend"],
        )
        library_score = raw_score + LIBRARY_REUSE_BONUS if raw_score >= LIBRARY_REUSE_THRESHOLD else raw_score
        metaso_score = _compute_metaso_estimated_score({})

        print(f"\n[微弱匹配场景] - 应该选新Agent (正确行为)")
        print(f"  库Agent原始分: {raw_score:.3f}")
        print(f"  获得复用奖励: {raw_score >= LIBRARY_REUSE_THRESHOLD}")
        print(f"  库Agent最终分: {library_score:.3f}")
        print(f"  新Agent分数: {metaso_score:.3f}")
        print(f"  选择结果: {'新Agent' if metaso_score >= library_score else '库Agent'}")

        # Weak match should NOT get reuse bonus (below threshold)
        assert raw_score < LIBRARY_REUSE_THRESHOLD, "Weak match should not get reuse bonus"
        # And should lose to new agent
        assert metaso_score >= library_score, "Weak match should lose to new agent"

    def test_demonstrate_score_distribution(self):
        """Show the improved score distribution for different match levels."""
        scenarios = [
            ("完美匹配", "前端开发", ["react", "typescript", "css"], ["frontend"],
             _make_agent(duty="前端开发", skills=["react", "typescript", "css"], domains=["frontend"])),
            ("良好匹配", "前端开发", ["react", "typescript", "css"], ["frontend"],
             _make_agent(duty="Web前端工程师", skills=["react", "vue"], domains=["frontend"])),
            ("部分匹配", "前端开发", ["react", "typescript", "css"], ["frontend"],
             _make_agent(duty="全栈开发", skills=["react", "python"], domains=["fullstack"])),
            ("微弱匹配", "前端开发", ["react", "typescript", "css"], ["frontend"],
             _make_agent(duty="后端开发", skills=["python", "django"], domains=["backend"])),
        ]

        metaso_score = _compute_metaso_estimated_score({})

        print(f"\n[优化后分数分布对比]")
        print(f"  新Agent基础分: {metaso_score}")
        print(f"  复用奖励: +{LIBRARY_REUSE_BONUS} (当原始分 >= {LIBRARY_REUSE_THRESHOLD})")
        print("-" * 70)

        for name, role, skills, domains, agent in scenarios:
            raw = _compute_library_agent_score(agent, role, skills, domains)
            has_bonus = raw >= LIBRARY_REUSE_THRESHOLD
            final = raw + LIBRARY_REUSE_BONUS if has_bonus else raw
            winner = "新Agent" if metaso_score >= final else "库Agent"
            bonus_str = f"+{LIBRARY_REUSE_BONUS}" if has_bonus else "无"
            print(f"  {name}: 原始{raw:.3f} 奖励{bonus_str} 最终{final:.3f} -> {winner}")

        print("-" * 70)
        print("改进: 部分匹配现在也能复用库Agent，只有微弱匹配才创建新Agent")


if __name__ == "__main__":
    # Run with verbose output
    test = TestMetasoVsLibraryBias()
    test.test_scoring_constants()
    test.test_perfect_library_agent_vs_metaso()
    test.test_good_match_library_agent_beats_metaso()
    test.test_partial_match_library_agent_beats_metaso()
    test.test_weak_match_still_chooses_metaso()
    test.test_demonstrate_score_distribution()
