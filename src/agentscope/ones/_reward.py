# -*- coding: utf-8 -*-
"""Reward signal computation for APO optimization.

Provides reward functions used by Agent Lightning APO to evaluate
the quality of LLM-generated outputs in two key pipelines:

1. **RequirementReward**: Measures how well the LLM-driven requirement
   analysis captures structured information from user utterances.
2. **AcceptanceReward**: Measures how accurately the acceptance agent's
   LLM calls assess deliverable quality.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class RequirementReward:
    """Reward signal for requirement analysis quality.

    Evaluates the structured output of the LLM requirement resolver
    by combining field completeness with downstream execution success.

    The composite score is:
        ``completeness_weight * completeness + execution_weight * execution_rate``
    """

    completeness_weight: float = 0.4
    execution_weight: float = 0.6

    def compute(
        self,
        requirements: dict[str, Any],
        execution_report: dict[str, Any] | None = None,
    ) -> float:
        """Compute the reward signal for requirement analysis.

        Args:
            requirements (`dict[str, Any]`):
                The resolved requirements dict (keys are requirement IDs).
                Each value should be a Requirement-like object or dict with
                fields: tags, tools, domains, languages, notes.
            execution_report (`dict[str, Any] | None`, optional):
                Downstream execution report containing ``accepted`` (bool)
                and ``task_status`` (dict mapping task IDs to status strings).

        Returns:
            `float`:
                Reward in [0.0, 1.0].
        """
        completeness = self._field_completeness(requirements)
        execution_rate = self._execution_success_rate(execution_report)
        return (
            self.completeness_weight * completeness
            + self.execution_weight * execution_rate
        )

    @staticmethod
    def _field_completeness(requirements: dict[str, Any]) -> float:
        """Calculate average field fill rate across all requirements.

        Args:
            requirements (`dict[str, Any]`):
                Mapping of requirement IDs to requirement objects/dicts.

        Returns:
            `float`:
                Average fill rate in [0.0, 1.0].
        """
        if not requirements:
            return 0.0

        fields = ("tags", "tools", "domains", "languages", "notes")
        total = 0.0
        for req in requirements.values():
            filled = 0
            for f in fields:
                val = getattr(req, f, None) if not isinstance(req, dict) else req.get(f)
                if val:
                    filled += 1
            total += filled / len(fields)
        return total / len(requirements)

    @staticmethod
    def _execution_success_rate(
        execution_report: dict[str, Any] | None,
    ) -> float:
        """Calculate task execution success rate from a report.

        Args:
            execution_report (`dict[str, Any] | None`):
                Report dict with ``accepted`` and/or ``task_status``.

        Returns:
            `float`:
                Success rate in [0.0, 1.0].
        """
        if execution_report is None:
            return 0.0

        # If the report has an overall accepted flag, use it directly
        if execution_report.get("accepted"):
            return 1.0

        task_status = execution_report.get("task_status", {})
        if not task_status:
            return 0.0
        passed = sum(
            1 for s in task_status.values() if s in ("completed", "passed")
        )
        return passed / len(task_status)


@dataclass
class AcceptanceReward:
    """Reward signal for acceptance evaluation quality.

    Evaluates how well the acceptance agent's LLM-driven assessment
    matches ground truth outcomes.

    The composite score is:
        ``accuracy_weight * accuracy + coverage_weight * coverage
        + efficiency_weight * efficiency``
    """

    accuracy_weight: float = 0.5
    coverage_weight: float = 0.3
    efficiency_weight: float = 0.2

    def compute(
        self,
        acceptance_result: dict[str, Any],
        ground_truth_passed: bool | None = None,
    ) -> float:
        """Compute the reward signal for acceptance evaluation.

        Args:
            acceptance_result (`dict[str, Any]`):
                Result from the acceptance agent.  Expected fields:
                - ``status``: "passed" | "failed" | "partial"
                - ``score``: float in [0, 1]
                - ``checks``: list of check result dicts with ``passed`` key
                - ``deliverable_assessment``: dict of criterion assessments
            ground_truth_passed (`bool | None`, optional):
                Whether the deliverable actually passes acceptance.
                If ``None``, accuracy is estimated from internal consistency.

        Returns:
            `float`:
                Reward in [0.0, 1.0].
        """
        accuracy = self._accuracy(acceptance_result, ground_truth_passed)
        coverage = self._coverage(acceptance_result)
        efficiency = self._efficiency(acceptance_result)
        return (
            self.accuracy_weight * accuracy
            + self.coverage_weight * coverage
            + self.efficiency_weight * efficiency
        )

    @staticmethod
    def _accuracy(
        result: dict[str, Any],
        ground_truth: bool | None,
    ) -> float:
        """Measure prediction accuracy.

        Args:
            result (`dict[str, Any]`):
                Acceptance result dict.
            ground_truth (`bool | None`):
                Actual pass/fail outcome.

        Returns:
            `float`:
                1.0 if prediction matches ground truth, else 0.0.
                If ground truth is unknown, estimates from score consistency.
        """
        status = result.get("status", "failed")
        score = result.get("score", 0.0)

        if ground_truth is not None:
            predicted = status == "passed"
            return 1.0 if predicted == ground_truth else 0.0

        # Estimate accuracy from internal consistency:
        # high score should correspond to "passed", low to "failed"
        if status == "passed" and score >= 0.9:
            return 1.0
        if status == "failed" and score < 0.6:
            return 1.0
        if status == "partial" and 0.6 <= score < 0.9:
            return 1.0
        return 0.5

    @staticmethod
    def _coverage(result: dict[str, Any]) -> float:
        """Measure criterion coverage in the assessment.

        Args:
            result (`dict[str, Any]`):
                Acceptance result dict.

        Returns:
            `float`:
                Fraction of criteria that have an assessment entry.
        """
        assessment = result.get("deliverable_assessment", {})
        if not assessment:
            return 0.0
        assessed = sum(
            1 for v in assessment.values()
            if isinstance(v, dict) and "met" in v
        )
        return assessed / len(assessment) if assessment else 0.0

    @staticmethod
    def _efficiency(result: dict[str, Any]) -> float:
        """Measure validation efficiency.

        Based on the ratio of passed checks to total checks.
        A higher pass rate means the validation strategy was well-targeted.

        Args:
            result (`dict[str, Any]`):
                Acceptance result dict.

        Returns:
            `float`:
                Efficiency score in [0.0, 1.0].
        """
        checks = result.get("checks", [])
        if not checks:
            return 0.5  # neutral when no checks
        passed = sum(
            1 for c in checks
            if (c.get("passed") if isinstance(c, dict) else getattr(c, "passed", False))
        )
        return passed / len(checks)
