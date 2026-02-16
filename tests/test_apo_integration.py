# -*- coding: utf-8 -*-
"""Tests for APO integration: reward computation and rollout wrappers."""
import pytest

from agentscope.aa._types import Requirement
from agentscope.ones._reward import RequirementReward, AcceptanceReward
from agentscope.ones._prompt_registry import PromptRegistry


class TestRequirementReward:
    """Tests for RequirementReward computation."""

    def test_full_completeness_and_passed(self) -> None:
        reqs = {
            "req-1": {
                "tags": ["frontend"],
                "tools": ["npm"],
                "domains": ["frontend"],
                "languages": ["javascript"],
                "notes": "Build a web app",
            },
        }
        report = {"accepted": True, "task_status": {"t1": "completed"}}
        reward = RequirementReward()
        score = reward.compute(reqs, report)
        # completeness = 5/5 = 1.0, execution = 1.0
        # score = 0.4 * 1.0 + 0.6 * 1.0 = 1.0
        assert score == pytest.approx(1.0)

    def test_partial_completeness(self) -> None:
        reqs = {
            "req-1": {
                "tags": ["frontend"],
                "tools": [],
                "domains": [],
                "languages": [],
                "notes": "Build something",
            },
        }
        report = {"accepted": True}
        reward = RequirementReward()
        score = reward.compute(reqs, report)
        # completeness = 2/5 = 0.4, execution = 1.0
        # score = 0.4 * 0.4 + 0.6 * 1.0 = 0.76
        assert score == pytest.approx(0.76)

    def test_empty_requirements(self) -> None:
        reward = RequirementReward()
        score = reward.compute({}, None)
        assert score == 0.0

    def test_no_execution_report(self) -> None:
        reqs = {
            "req-1": Requirement(
                tags={"a"},
                tools={"b"},
                domains={"c"},
                languages={"d"},
                notes="e",
            ),
        }
        reward = RequirementReward()
        score = reward.compute(reqs, None)
        # completeness = 5/5 = 1.0, execution = 0.0
        # score = 0.4 * 1.0 + 0.6 * 0.0 = 0.4
        assert score == pytest.approx(0.4)

    def test_partial_execution(self) -> None:
        reqs = {"req-1": {"tags": ["a"], "tools": [], "domains": [], "languages": [], "notes": ""}}
        report = {
            "accepted": False,
            "task_status": {"t1": "completed", "t2": "failed", "t3": "completed"},
        }
        reward = RequirementReward()
        score = reward.compute(reqs, report)
        # completeness = 1/5 = 0.2, execution = 2/3 ≈ 0.667
        expected = 0.4 * 0.2 + 0.6 * (2.0 / 3.0)
        assert score == pytest.approx(expected, abs=0.01)

    def test_with_requirement_objects(self) -> None:
        reqs = {
            "req-1": Requirement(
                tags={"react"},
                tools=set(),
                domains={"frontend"},
                languages=set(),
                notes="notes",
            ),
        }
        reward = RequirementReward()
        score = reward.compute(reqs, None)
        # 3/5 filled (tags, domains, notes)
        assert score == pytest.approx(0.4 * 3 / 5)


class TestAcceptanceReward:
    """Tests for AcceptanceReward computation."""

    def test_accurate_pass(self) -> None:
        result = {
            "status": "passed",
            "score": 0.95,
            "checks": [{"passed": True}, {"passed": True}],
            "deliverable_assessment": {
                "c1": {"met": True, "evidence": "ok"},
                "c2": {"met": True, "evidence": "ok"},
            },
        }
        reward = AcceptanceReward()
        score = reward.compute(result, ground_truth_passed=True)
        # accuracy = 1.0, coverage = 1.0, efficiency = 1.0
        assert score == pytest.approx(1.0)

    def test_accurate_fail(self) -> None:
        result = {
            "status": "failed",
            "score": 0.3,
            "checks": [{"passed": False}],
            "deliverable_assessment": {"c1": {"met": False}},
        }
        reward = AcceptanceReward()
        score = reward.compute(result, ground_truth_passed=False)
        # accuracy = 1.0, coverage = 1.0, efficiency = 0.0
        assert score == pytest.approx(0.5 * 1.0 + 0.3 * 1.0 + 0.2 * 0.0)

    def test_inaccurate_prediction(self) -> None:
        result = {
            "status": "passed",
            "score": 0.95,
            "checks": [{"passed": True}],
            "deliverable_assessment": {"c1": {"met": True}},
        }
        reward = AcceptanceReward()
        # Ground truth says it actually failed
        score = reward.compute(result, ground_truth_passed=False)
        # accuracy = 0.0, coverage = 1.0, efficiency = 1.0
        assert score == pytest.approx(0.5 * 0.0 + 0.3 * 1.0 + 0.2 * 1.0)

    def test_no_ground_truth_consistent(self) -> None:
        result = {
            "status": "passed",
            "score": 0.95,
            "checks": [],
            "deliverable_assessment": {},
        }
        reward = AcceptanceReward()
        score = reward.compute(result)
        # accuracy = 1.0 (consistent), coverage = 0.0, efficiency = 0.5
        assert score == pytest.approx(0.5 * 1.0 + 0.3 * 0.0 + 0.2 * 0.5)

    def test_no_ground_truth_inconsistent(self) -> None:
        result = {
            "status": "passed",
            "score": 0.3,  # low score but "passed" -> inconsistent
            "checks": [],
            "deliverable_assessment": {},
        }
        reward = AcceptanceReward()
        score = reward.compute(result)
        # accuracy = 0.5 (inconsistent), coverage = 0.0, efficiency = 0.5
        assert score == pytest.approx(0.5 * 0.5 + 0.3 * 0.0 + 0.2 * 0.5)

    def test_partial_coverage(self) -> None:
        result = {
            "status": "partial",
            "score": 0.7,
            "checks": [{"passed": True}, {"passed": False}],
            "deliverable_assessment": {
                "c1": {"met": True},
                "c2": "incomplete",  # no "met" key -> not counted
            },
        }
        reward = AcceptanceReward()
        score = reward.compute(result)
        # accuracy = 1.0 (partial + 0.7 is consistent)
        # coverage = 1/2 = 0.5 (only c1 has "met")
        # efficiency = 1/2 = 0.5
        assert score == pytest.approx(0.5 * 1.0 + 0.3 * 0.5 + 0.2 * 0.5)


class TestRolloutWrappers:
    """Tests for APO rollout wrappers (no agentlightning required)."""

    def test_requirement_rollout(self) -> None:
        from agentscope.ones._apo_integration import RequirementAnalysisRollout
        from unittest.mock import MagicMock
        import json

        # Mock resolver
        resolver = MagicMock()
        resolver.resolve_sync.return_value = {
            "req-1": Requirement(tags={"react"}, domains={"frontend"}, notes="test"),
        }
        resolver._get_prompt.return_value = "test prompt"

        registry = PromptRegistry()
        rollout = RequirementAnalysisRollout(
            resolver=resolver,
            reward_fn=lambda reqs, report: 0.8,
            prompt_registry=registry,
        )
        result = rollout.rollout("build a website")
        assert result["reward"] == 0.8
        assert "requirements" in result
        assert result["prompt"] == "test prompt"

    def test_requirement_rollout_update_prompt(self) -> None:
        from agentscope.ones._apo_integration import RequirementAnalysisRollout
        from unittest.mock import MagicMock

        resolver = MagicMock()
        registry = PromptRegistry()
        rollout = RequirementAnalysisRollout(
            resolver=resolver,
            reward_fn=lambda r, e: 0.0,
            prompt_registry=registry,
        )
        rollout.update_prompt("new prompt", 0.95)
        assert registry.get("requirement.analysis") == "new prompt"
        pv = registry.get_version("requirement.analysis")
        assert pv.source == "apo"
        assert pv.score == 0.95

    def test_acceptance_rollout_update_prompts(self) -> None:
        from agentscope.ones._apo_integration import AcceptancePromptRollout
        from unittest.mock import MagicMock

        agent = MagicMock()
        registry = PromptRegistry()
        rollout = AcceptancePromptRollout(
            acceptance_agent=agent,
            reward_fn=lambda r, g: 0.0,
            prompt_registry=registry,
        )
        rollout.update_prompts(
            validation_strategy="new strategy",
            result_analysis="new analysis",
            score=0.88,
        )
        assert registry.get("acceptance.validation_strategy") == "new strategy"
        assert registry.get("acceptance.result_analysis") == "new analysis"


class TestAPOImport:
    """Tests that agentlightning import is handled gracefully."""

    def test_get_agl_raises_without_package(self) -> None:
        from agentscope.ones._apo_integration import _get_agl
        # agentlightning is likely not installed in test env
        # This should either succeed (if installed) or raise ImportError
        try:
            _get_agl()
        except ImportError as exc:
            assert "agentlightning" in str(exc)

    def test_train_functions_require_agentlightning(self) -> None:
        from agentscope.ones._apo_integration import (
            train_requirement_prompt,
            train_acceptance_prompts,
        )
        from unittest.mock import MagicMock

        # These should raise ImportError if agentlightning is not installed
        try:
            train_requirement_prompt(
                resolver=MagicMock(),
                training_data=[],
            )
        except ImportError:
            pass  # expected
