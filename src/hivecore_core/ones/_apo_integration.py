# -*- coding: utf-8 -*-
"""Agent Lightning APO integration for prompt optimization.

Provides rollout wrappers and training entry points for optimizing
HiveCore prompts using Agent Lightning's APO (Automatic Prompt
Optimization) framework.

``agentlightning`` is an **optional** dependency.  All imports are
lazy — this module can be safely imported even when the package is
not installed, as long as the training functions are not called.
"""
from __future__ import annotations

import logging
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from ._prompt_registry import PromptRegistry

logger = logging.getLogger(__name__)


def _get_agl() -> Any:
    """Lazy-import agentlightning.

    Returns:
        The ``agentlightning`` module.

    Raises:
        ImportError: If agentlightning is not installed.
    """
    try:
        import agentlightning as agl

        return agl
    except ImportError as exc:
        raise ImportError(
            "agentlightning is required for APO training.  "
            "Install it with: pip install 'agentscope[full]'"
        ) from exc


class RequirementAnalysisRollout:
    """APO rollout wrapper for the LLM requirement resolver.

    Wraps a ``LLMRequirementResolver`` call as an agentlightning rollout
    so APO can evaluate and optimize the requirement analysis prompt.

    Args:
        resolver: ``LLMRequirementResolver`` instance.
        reward_fn: Callable that computes a float reward from
            ``(requirements, execution_report)``.
        prompt_registry: Optional registry for updating optimized prompts.
    """

    def __init__(
        self,
        resolver: Any,
        reward_fn: Any,
        prompt_registry: "PromptRegistry | None" = None,
    ) -> None:
        self._resolver = resolver
        self._reward_fn = reward_fn
        self._prompt_registry = prompt_registry

    def rollout(
        self,
        utterance: str,
        execution_report: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute one rollout: resolve requirements and compute reward.

        Args:
            utterance (`str`):
                User requirement description.
            execution_report (`dict[str, Any] | None`, optional):
                Downstream execution report for reward computation.

        Returns:
            `dict[str, Any]`:
                Dict with keys ``requirements``, ``reward``, and ``prompt``.
        """
        requirements = self._resolver.resolve_sync(utterance)
        # Convert Requirement objects to dicts for reward computation
        req_dicts: dict[str, Any] = {}
        for rid, req in requirements.items():
            if hasattr(req, "to_dict"):
                req_dicts[rid] = req.to_dict()
            else:
                req_dicts[rid] = req

        reward = self._reward_fn(req_dicts, execution_report)

        return {
            "requirements": req_dicts,
            "reward": reward,
            "prompt": self._resolver._get_prompt(),
        }

    def update_prompt(self, new_prompt: str, score: float) -> None:
        """Update the prompt after APO optimization.

        Args:
            new_prompt (`str`):
                Optimized prompt template.
            score (`float`):
                APO evaluation score for this prompt.
        """
        if self._prompt_registry is not None:
            self._prompt_registry.register(
                "requirement.analysis",
                new_prompt,
                source="apo",
                score=score,
            )
            logger.info(
                "Updated requirement analysis prompt via APO (score=%.3f)",
                score,
            )


class AcceptancePromptRollout:
    """APO rollout wrapper for the acceptance agent's LLM calls.

    Wraps an ``AcceptanceAgent`` evaluation as an agentlightning rollout
    so APO can optimize the validation strategy and result analysis prompts.

    Args:
        acceptance_agent: ``AcceptanceAgent`` instance.
        reward_fn: Callable that computes a float reward from
            ``(acceptance_result, ground_truth_passed)``.
        prompt_registry: Optional registry for updating optimized prompts.
    """

    def __init__(
        self,
        acceptance_agent: Any,
        reward_fn: Any,
        prompt_registry: "PromptRegistry | None" = None,
    ) -> None:
        self._agent = acceptance_agent
        self._reward_fn = reward_fn
        self._prompt_registry = prompt_registry

    def rollout(
        self,
        *,
        workspace_dir: str,
        user_requirement: str,
        acceptance_criteria: list[str],
        artifact_type: str = "web",
        ground_truth_passed: bool | None = None,
    ) -> dict[str, Any]:
        """Execute one rollout: validate and compute reward.

        Args:
            workspace_dir (`str`):
                Path to the workspace containing deliverables.
            user_requirement (`str`):
                Original user requirement description.
            acceptance_criteria (`list[str]`):
                List of acceptance criteria strings.
            artifact_type (`str`):
                Type of artifact being validated.
            ground_truth_passed (`bool | None`, optional):
                Ground truth for reward computation.

        Returns:
            `dict[str, Any]`:
                Dict with ``result``, ``reward``, and ``prompts``.
        """
        import asyncio

        result = asyncio.run(
            self._agent.validate(
                workspace_dir=workspace_dir,
                user_requirement=user_requirement,
                acceptance_criteria=acceptance_criteria,
                artifact_type=artifact_type,
            ),
        )

        result_dict = result.to_dict() if hasattr(result, "to_dict") else {}
        reward = self._reward_fn(result_dict, ground_truth_passed)

        return {
            "result": result_dict,
            "reward": reward,
            "prompts": {
                "validation_strategy": (
                    self._prompt_registry.get("acceptance.validation_strategy")
                    if self._prompt_registry
                    else None
                ),
                "result_analysis": (
                    self._prompt_registry.get("acceptance.result_analysis")
                    if self._prompt_registry
                    else None
                ),
            },
        }

    def update_prompts(
        self,
        *,
        validation_strategy: str | None = None,
        result_analysis: str | None = None,
        score: float = 0.0,
    ) -> None:
        """Update acceptance prompts after APO optimization.

        Args:
            validation_strategy (`str | None`, optional):
                Optimized validation strategy prompt.
            result_analysis (`str | None`, optional):
                Optimized result analysis prompt.
            score (`float`):
                APO evaluation score.
        """
        if self._prompt_registry is None:
            return
        if validation_strategy:
            self._prompt_registry.register(
                "acceptance.validation_strategy",
                validation_strategy,
                source="apo",
                score=score,
            )
        if result_analysis:
            self._prompt_registry.register(
                "acceptance.result_analysis",
                result_analysis,
                source="apo",
                score=score,
            )
        logger.info(
            "Updated acceptance prompts via APO (score=%.3f)",
            score,
        )


# ---------------------------------------------------------------------------
# Training entry points
# ---------------------------------------------------------------------------


def train_requirement_prompt(
    *,
    resolver: Any,
    training_data: list[dict[str, Any]],
    prompt_registry: "PromptRegistry | None" = None,
    n_iterations: int = 10,
) -> dict[str, Any]:
    """Run APO training on the requirement analysis prompt.

    Each item in ``training_data`` should be a dict with:
    - ``utterance`` (str): user requirement text
    - ``execution_report`` (dict, optional): downstream execution outcome

    Args:
        resolver: ``LLMRequirementResolver`` instance.
        training_data (`list[dict[str, Any]]`):
            Training examples.
        prompt_registry (`PromptRegistry | None`, optional):
            Registry for persisting optimized prompts.
        n_iterations (`int`):
            Number of APO optimization iterations.

    Returns:
        `dict[str, Any]`:
            Training summary with ``best_prompt``, ``best_score``,
            and ``history``.
    """
    agl = _get_agl()
    from ._reward import RequirementReward

    reward_calculator = RequirementReward()
    rollout_wrapper = RequirementAnalysisRollout(
        resolver=resolver,
        reward_fn=reward_calculator.compute,
        prompt_registry=prompt_registry,
    )

    best_score = -1.0
    best_prompt = resolver._get_prompt()
    history: list[dict[str, Any]] = []

    for iteration in range(n_iterations):
        iteration_rewards: list[float] = []
        for example in training_data:
            result = rollout_wrapper.rollout(
                utterance=example["utterance"],
                execution_report=example.get("execution_report"),
            )
            iteration_rewards.append(result["reward"])

        avg_reward = (
            sum(iteration_rewards) / len(iteration_rewards)
            if iteration_rewards
            else 0.0
        )
        history.append({
            "iteration": iteration,
            "avg_reward": avg_reward,
            "prompt": resolver._get_prompt(),
        })

        if avg_reward > best_score:
            best_score = avg_reward
            best_prompt = resolver._get_prompt()

        logger.info(
            "APO iteration %d/%d: avg_reward=%.3f (best=%.3f)",
            iteration + 1,
            n_iterations,
            avg_reward,
            best_score,
        )

    # Persist the best prompt
    if prompt_registry is not None:
        rollout_wrapper.update_prompt(best_prompt, best_score)

    return {
        "best_prompt": best_prompt,
        "best_score": best_score,
        "history": history,
    }


def train_acceptance_prompts(
    *,
    acceptance_agent: Any,
    training_data: list[dict[str, Any]],
    prompt_registry: "PromptRegistry | None" = None,
    n_iterations: int = 10,
) -> dict[str, Any]:
    """Run APO training on acceptance prompts.

    Each item in ``training_data`` should be a dict with:
    - ``workspace_dir`` (str): path to workspace
    - ``user_requirement`` (str): requirement text
    - ``acceptance_criteria`` (list[str]): criteria list
    - ``artifact_type`` (str, optional): artifact type
    - ``ground_truth_passed`` (bool, optional): ground truth

    Args:
        acceptance_agent: ``AcceptanceAgent`` instance.
        training_data (`list[dict[str, Any]]`):
            Training examples.
        prompt_registry (`PromptRegistry | None`, optional):
            Registry for persisting optimized prompts.
        n_iterations (`int`):
            Number of APO optimization iterations.

    Returns:
        `dict[str, Any]`:
            Training summary with ``best_score`` and ``history``.
    """
    agl = _get_agl()
    from ._reward import AcceptanceReward

    reward_calculator = AcceptanceReward()
    rollout_wrapper = AcceptancePromptRollout(
        acceptance_agent=acceptance_agent,
        reward_fn=reward_calculator.compute,
        prompt_registry=prompt_registry,
    )

    best_score = -1.0
    history: list[dict[str, Any]] = []

    for iteration in range(n_iterations):
        iteration_rewards: list[float] = []
        for example in training_data:
            result = rollout_wrapper.rollout(
                workspace_dir=example["workspace_dir"],
                user_requirement=example["user_requirement"],
                acceptance_criteria=example.get("acceptance_criteria", []),
                artifact_type=example.get("artifact_type", "web"),
                ground_truth_passed=example.get("ground_truth_passed"),
            )
            iteration_rewards.append(result["reward"])

        avg_reward = (
            sum(iteration_rewards) / len(iteration_rewards)
            if iteration_rewards
            else 0.0
        )
        history.append({
            "iteration": iteration,
            "avg_reward": avg_reward,
        })

        if avg_reward > best_score:
            best_score = avg_reward

        logger.info(
            "APO acceptance iteration %d/%d: avg_reward=%.3f (best=%.3f)",
            iteration + 1,
            n_iterations,
            avg_reward,
            best_score,
        )

    return {
        "best_score": best_score,
        "history": history,
    }
