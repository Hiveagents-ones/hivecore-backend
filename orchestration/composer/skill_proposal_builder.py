"""Build a SkillProposal payload from R4 agent suggestions (P-G.4).

Called by ContainerOrchestrator after ``_run_consensus`` completes.
Splits the suggested skills into three buckets:

* ``auto_install``: platform skills + skills already granted on this
  project. Installed without user prompt (P3 + P6).
* ``to_propose``: skills the user must approve (non-platform,
  ungranted). The orchestrator POSTs this as a ``SkillProposal``.
* ``unknown``: names that don't resolve to a current SkillRelease.
  Caller logs these and drops them.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from execution.models import ProjectSkillGrant, SkillRelease


def build_proposal(
    *,
    project,
    suggested_by_agent: dict[str, list[str]],
) -> dict[str, Any]:
    """Partition suggested skills for a given project.

    Args:
        project (`api.Project`):
            The project context — drives the same-project grant lookup.
        suggested_by_agent (`dict[str, list[str]]`):
            Map of agent_id → list of skill names that agent suggested
            in its R4 submit_plan. Duplicates allowed and merged.

    Returns:
        `dict`:
            ``{'auto_install': [name, ...], 'to_propose': [{...}, ...],
            'unknown': [name, ...]}``.
    """
    asked_by: dict[str, list[str]] = defaultdict(list)
    for agent_id, names in suggested_by_agent.items():
        for n in names:
            if agent_id not in asked_by[n]:
                asked_by[n].append(agent_id)

    all_names = list(asked_by.keys())
    if not all_names:
        return {'auto_install': [], 'to_propose': [], 'unknown': []}

    releases = {
        rel.name: rel
        for rel in SkillRelease.objects.filter(
            name__in=all_names, is_current=True,
        ).exclude(tier=SkillRelease.Tier.RETIRED)
    }
    granted_names = set(
        ProjectSkillGrant.objects.filter(
            project=project, skill_name__in=all_names,
        ).values_list('skill_name', flat=True)
    )

    auto_install: list[str] = []
    to_propose: list[dict] = []
    unknown: list[str] = []

    for name in all_names:
        rel = releases.get(name)
        if rel is None:
            unknown.append(name)
            continue
        # Use the model's ``is_platform`` property so the predicate
        # (no author, no tenant) has a single source of truth shared
        # with the catalog serializer.
        is_platform = rel.is_platform
        is_granted = name in granted_names
        if is_platform or is_granted:
            auto_install.append(name)
        else:
            to_propose.append({
                'name': name,
                'est_cost_cny': (
                    str(rel.est_cost_cny)
                    if rel.est_cost_cny is not None else None
                ),
                'royalty_percent': str(rel.royalty_percent),
                'description_short': rel.description_short,
                'requested_by_agents': asked_by[name],
            })

    return {
        'auto_install': sorted(auto_install),
        'to_propose': to_propose,
        'unknown': sorted(unknown),
    }
