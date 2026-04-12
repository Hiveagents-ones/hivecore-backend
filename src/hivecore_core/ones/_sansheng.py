"""SanshengOrchestrator — top-level 三省 orchestrator.

Wires: DomainRouter → grouped 三省 (Planner → Reviewer loop → Dispatcher) →
CrossDomainCoordinator → SanshengResult.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ._blueprint_types import Blueprint, CrossDomainEdge, DomainDispatch, ReviewResult
from ._cross_domain import CrossDomainCoordinator
from ._domain_dispatcher import DomainDispatcher
from ._domain_planner import DomainPlanner
from ._domain_reviewer import DomainReviewer
from ._domain_router import DomainRouter

if TYPE_CHECKING:
    from ..aa._types import Requirement

logger = logging.getLogger(__name__)

MAX_REVIEW_ROUNDS = 2

# Domain → agent attribute hints for pool filtering
_DOMAIN_POOL_HINTS: dict[str, frozenset[str]] = {
    "code": frozenset(("frontend", "backend", "fullstack", "qa", "devops")),
    "media": frozenset(("content", "data", "editorial")),
    "design": frozenset(("design", "brand")),
    "data": frozenset(("data", "analytics")),
}


@dataclass
class SanshengResult:
    """Aggregated result from a full SanshengOrchestrator.plan() run."""

    domain_map: dict[str, str] = field(default_factory=dict)
    """Mapping of requirement_id → domain."""

    domain_blueprints: dict[str, Blueprint] = field(default_factory=dict)
    """Mapping of domain → final approved Blueprint."""

    domain_reviews: dict[str, ReviewResult] = field(default_factory=dict)
    """Mapping of domain → last ReviewResult."""

    domain_dispatches: dict[str, DomainDispatch] = field(default_factory=dict)
    """Mapping of domain → DomainDispatch."""

    cross_domain_edges: list[CrossDomainEdge] = field(default_factory=list)
    """List of cross-domain dependency edges."""


class SanshengOrchestrator:
    """Top-level orchestrator that runs 三省 (Planner→Reviewer→Dispatcher) per domain.

    Workflow:
    1. DomainRouter.tag() assigns each requirement a domain.
    2. Requirements are grouped by domain.
    3. Per domain: _run_domain_sansheng() runs the 三省 cycle.
    4. CrossDomainCoordinator.resolve() detects cross-domain edges.
    5. SanshengResult is assembled and returned.
    """

    def __init__(
        self,
        model: Any = None,
        agent_pool: list[dict[str, Any]] | None = None,
    ) -> None:
        """Initialise the orchestrator.

        Args:
            model (`Any`, optional):
                Callable LLM model shared by all sub-components.
            agent_pool (`list[dict[str, Any]] | None`, optional):
                Available agents. Each entry is a dict with keys:
                agent_id, name, tags, domains.
        """
        self._model = model
        self._agent_pool: list[dict[str, Any]] = agent_pool or []

        self._router = DomainRouter(model=model)
        self._planner = DomainPlanner(model=model)
        self._reviewer = DomainReviewer(model=model)
        self._dispatcher = DomainDispatcher(model=model)
        self._cross_domain = CrossDomainCoordinator()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def plan(
        self,
        utterance: str,
        requirements: dict[str, "Requirement"],
    ) -> SanshengResult:
        """Run the full 三省 planning pipeline.

        Args:
            utterance (`str`):
                The user's original request text.
            requirements (`dict[str, Requirement]`):
                Requirement objects keyed by requirement ID.

        Returns:
            `SanshengResult`:
                Aggregated result with domain blueprints, reviews, dispatches,
                and cross-domain edges.
        """
        # Step 1: Tag each requirement with a domain
        domain_map = self._router.tag(utterance, requirements)
        logger.debug("[SanshengOrchestrator] domain_map=%s", domain_map)

        # Step 2: Set domain on each requirement and group by domain
        for req_id, domain in domain_map.items():
            if req_id in requirements:
                requirements[req_id].domain = domain  # type: ignore[attr-defined]

        grouped: dict[str, dict[str, "Requirement"]] = {}
        for req_id, domain in domain_map.items():
            grouped.setdefault(domain, {})[req_id] = requirements[req_id]

        # Step 3: Per-domain 三省 cycle
        domain_blueprints: dict[str, Blueprint] = {}
        domain_reviews: dict[str, ReviewResult] = {}
        domain_dispatches: dict[str, DomainDispatch] = {}

        for domain, domain_reqs in grouped.items():
            blueprint, review, dispatch = self._run_domain_sansheng(
                domain=domain,
                utterance=utterance,
                requirements=domain_reqs,
            )
            domain_blueprints[domain] = blueprint
            domain_reviews[domain] = review
            domain_dispatches[domain] = dispatch

        # Step 4: Cross-domain resolution
        cross_domain_edges = self._cross_domain.resolve(domain_blueprints)

        return SanshengResult(
            domain_map=domain_map,
            domain_blueprints=domain_blueprints,
            domain_reviews=domain_reviews,
            domain_dispatches=domain_dispatches,
            cross_domain_edges=cross_domain_edges,
        )

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _run_domain_sansheng(
        self,
        domain: str,
        utterance: str,
        requirements: dict[str, "Requirement"],
    ) -> tuple[Blueprint, ReviewResult, DomainDispatch]:
        """Run planner → reviewer loop → dispatcher for a single domain.

        Args:
            domain (`str`):
                The domain being planned (code/media/design/data).
            utterance (`str`):
                The user's original request text.
            requirements (`dict[str, Requirement]`):
                Domain-filtered requirements.

        Returns:
            `tuple[Blueprint, ReviewResult, DomainDispatch]`:
                Final blueprint, last review result, and dispatch result.
        """
        feedback: str | None = None
        blueprint: Blueprint = Blueprint(domain=domain)
        review: ReviewResult = ReviewResult(approved=True)

        for round_idx in range(MAX_REVIEW_ROUNDS):
            # Planner generates (or revises) blueprint
            blueprint = self._planner.plan(
                domain=domain,
                utterance=utterance,
                requirements=requirements,
                feedback=feedback,
            )

            # Reviewer audits the blueprint
            # Round 2+ passes v1_feedback for round-aware leniency
            review = self._reviewer.review(
                domain=domain,
                utterance=utterance,
                requirements=requirements,
                blueprint=blueprint,
                v1_feedback=feedback if round_idx > 0 else None,
            )

            if review.approved:
                logger.debug(
                    "[SanshengOrchestrator] domain=%s approved at round %d",
                    domain,
                    round_idx + 1,
                )
                break

            # Not approved — capture feedback for next round
            feedback = review.feedback or "reviewer rejected without specific feedback"
            logger.debug(
                "[SanshengOrchestrator] domain=%s rejected at round %d, feedback=%s",
                domain,
                round_idx + 1,
                feedback,
            )
        else:
            # Exhausted all rounds without approval
            logger.warning(
                "[SanshengOrchestrator] domain=%s still rejected after %d rounds, proceeding with warning",
                domain,
                MAX_REVIEW_ROUNDS,
            )

        # Dispatcher assigns agents to the (possibly still-rejected) blueprint
        domain_pool = self._get_domain_pool(domain)
        dispatch = self._dispatcher.dispatch(
            domain=domain,
            blueprint=blueprint,
            agent_pool=domain_pool,
        )

        return blueprint, review, dispatch

    def _get_domain_pool(self, domain: str) -> list[dict[str, Any]]:
        """Return the subset of agent_pool relevant to the given domain.

        Filters by matching agent 'domains' or 'tags' values against the
        domain hint set. Falls back to the full pool when the filtered
        result would be empty.

        Args:
            domain (`str`):
                Target domain: one of ``code``, ``media``, ``design``, ``data``.

        Returns:
            `list[dict[str, Any]]`:
                Filtered (or full) agent pool.
        """
        hints = _DOMAIN_POOL_HINTS.get(domain, frozenset())
        if not hints:
            return self._agent_pool

        filtered = [
            agent for agent in self._agent_pool
            if _agent_matches_hints(agent, hints)
        ]

        if not filtered:
            logger.debug(
                "[SanshengOrchestrator] domain=%s no pool match, falling back to full pool",
                domain,
            )
            return self._agent_pool

        return filtered


def _agent_matches_hints(agent: dict[str, Any], hints: frozenset[str]) -> bool:
    """Return True if any of the agent's domains or tags overlap with hints.

    Args:
        agent (`dict[str, Any]`):
            Agent dict with optional 'domains' and 'tags' keys.
        hints (`frozenset[str]`):
            Domain hint keywords to match against.

    Returns:
        `bool`:
            True if there is at least one match.
    """
    agent_domains = {d.lower() for d in agent.get("domains", [])}
    agent_tags = {t.lower() for t in agent.get("tags", [])}
    combined = agent_domains | agent_tags
    return bool(combined & hints)
