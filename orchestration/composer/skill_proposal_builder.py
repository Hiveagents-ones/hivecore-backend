"""Build a SkillProposal payload from R4 agent suggestions (P-G.4).

Called by :class:`orchestration.container_orchestrator.ContainerOrchestrator`
*inside* the ECI container after ``_run_consensus`` completes. The ECI
container has no Django setup and no ``execution`` app package, so this
helper queries backend via HTTP (:class:`orchestration.api_client.HiveCoreAPIClient`)
instead of the Django ORM.

Splits the suggested skills into three buckets:

* ``auto_install``: platform skills + skills already granted on this
  project. Installed without user prompt (P3 + P6).
* ``to_propose``: skills the user must approve (non-platform,
  ungranted). The orchestrator POSTs this as a ``SkillProposal``.
* ``unknown``: names that don't resolve to a current SkillRelease
  visible to the caller's tenant. Caller logs and drops these.

Phase A.1 hotfix (2026-05-15): previously imported ``execution.models``
directly; that broke inside the ECI container with
``ModuleNotFoundError: No module named 'execution'``. The replacement
calls two backend endpoints:

* ``GET /api/v1/skills/?name=a&name=b&...`` -- catalog with tenant ACL.
* ``GET /api/v1/projects/<project_id>/skill-grants/?name=a&...`` --
  per-project granted-skill names.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any


def build_proposal(
    *,
    api_client,
    project_id,
    suggested_by_agent: dict[str, list[str]],
) -> dict[str, Any]:
    """Partition suggested skills for a project via HTTP API.

    Args:
        api_client:
            :class:`orchestration.api_client.HiveCoreAPIClient` instance.
            Only the sync ``.get(path)`` accessor is used.
        project_id:
            :class:`api.Project` primary key (int) for the
            ``skill-grants`` lookup. ``None`` is allowed and short-circuits
            the grant query (all suggestions become ``to_propose``
            or ``unknown``).
        suggested_by_agent (`dict[str, list[str]]`):
            Map of agent_id -> list of skill names that agent suggested
            in its R4 ``submit_plan.suggested_skills``. Duplicates
            allowed; merged into a per-skill ``requested_by_agents`` list
            (insertion order preserved).

    Returns:
        `dict`:
            ``{'auto_install': [name, ...], 'to_propose': [{...}, ...],
            'unknown': [name, ...]}``. ``auto_install`` and ``unknown``
            are sorted asc; ``to_propose`` preserves insertion order of
            ``suggested_by_agent``.
    """
    asked_by: dict[str, list[str]] = defaultdict(list)
    for agent_id, names in suggested_by_agent.items():
        for n in names:
            if agent_id not in asked_by[n]:
                asked_by[n].append(agent_id)

    all_names = list(asked_by.keys())
    if not all_names:
        return {'auto_install': [], 'to_propose': [], 'unknown': []}

    # --- 1. Resolve names via catalog (tenant ACL applied server-side).
    # Use repeated ``name=`` params -- DRF ``query_params.getlist('name')``
    # turns these into ``name__in`` on the queryset (see
    # ``api/views_skills.py``).
    name_query = '&'.join(f'name={n}' for n in all_names)
    catalog_resp = api_client.get(f'/api/v1/skills/?{name_query}')
    if isinstance(catalog_resp, dict):
        catalog_items = catalog_resp.get('results', [])
    elif isinstance(catalog_resp, list):
        catalog_items = catalog_resp
    else:
        catalog_items = []
    releases_by_name: dict[str, dict] = {
        item['name']: item for item in catalog_items
    }

    # --- 2. Resolve per-project grants (skip when no project context).
    granted_names: set[str] = set()
    if project_id is not None:
        grants_resp = api_client.get(
            f'/api/v1/projects/{project_id}/skill-grants/?{name_query}',
        )
        if isinstance(grants_resp, dict):
            granted_names = set(grants_resp.get('granted_skill_names', []))

    auto_install: list[str] = []
    to_propose: list[dict] = []
    unknown: list[str] = []

    for name in all_names:
        rel = releases_by_name.get(name)
        if rel is None:
            unknown.append(name)
            continue
        # ``is_platform`` is computed server-side and surfaced by
        # ``SkillCatalogSerializer`` (no ``author_user`` AND no
        # ``created_by_tenant``).
        is_platform = bool(rel.get('is_platform'))
        is_granted = name in granted_names
        if is_platform or is_granted:
            auto_install.append(name)
        else:
            # ``royalty_percent`` is not exposed by the catalog
            # serializer yet (Task 3). Default to ``'0'`` so the
            # ``SkillProposal.proposed_skills[].royalty_percent``
            # shape remains a string consistent with prior ORM-side
            # code (`str(rel.royalty_percent)`).
            est = rel.get('est_cost_cny')
            to_propose.append({
                'name': name,
                'est_cost_cny': str(est) if est is not None else None,
                'royalty_percent': str(rel.get('royalty_percent', '0')),
                'description_short': rel.get('description_short', ''),
                'requested_by_agents': asked_by[name],
            })

    return {
        'auto_install': sorted(auto_install),
        'to_propose': to_propose,
        'unknown': sorted(unknown),
    }
