"""Skill adoption record writer (Roadmap §3.3 G3).

Writes :class:`execution.models.SkillAdoptionRecord` after each round
end so the daily Celery rollup
(:func:`orchestration.tasks.daily_skill_evaluation_task`) has raw rows
to aggregate into :class:`execution.models.SkillDailyMetric`.

Intended call site: ``container_orchestrator`` once the agent → skill
assignment for the round is finalized (post-execution). The helper is
kept import-free at module load and resolves Django models lazily so it
can be imported from any context without side-effects.

# TODO(adoption-hook): call write_adoption_records from
# container_orchestrator at round-completion, once the agent-skill
# mapping for the round is finalized. See container_orchestrator
# around ``on_round_completed`` / round_completed SSE emit.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def write_adoption_records(
    *,
    project_id: int,
    round_seq: int,
    agent_skill_assignments: dict,
) -> int:
    """Write one ``SkillAdoptionRecord`` per (agent, skill) pair.

    Args:
        project_id (`int`):
            ID of the :class:`api.models.Project` the round belongs to.
        round_seq (`int`):
            Round sequence number within the project (0 for the first
            execution, 1+ for fix rounds).
        agent_skill_assignments (`dict`):
            Mapping ``{agent_runtime_id: [skill_name, ...]}`` describing
            which skills were loaded onto which agent during the round.
            ``None`` / empty values are tolerated.

    Returns:
        `int`:
            Number of ``SkillAdoptionRecord`` rows actually written.
            Skill names with no current :class:`SkillRelease` row are
            silently skipped (counted as 0).
    """
    # Lazy import to avoid Django app-loading at module import time.
    from execution.models import SkillAdoptionRecord, SkillRelease

    if not agent_skill_assignments:
        return 0

    all_names = {
        n
        for skills in agent_skill_assignments.values()
        for n in (skills or [])
    }
    if not all_names:
        return 0

    # Pull every is_current SkillRelease in one query so the per-pair
    # loop below stays O(N) in records instead of O(N) DB hits.
    name_to_release = {
        rel.name: rel
        for rel in SkillRelease.objects.filter(
            name__in=all_names, is_current=True,
        )
    }

    records: list[SkillAdoptionRecord] = []
    for agent_id, skill_names in agent_skill_assignments.items():
        for name in (skill_names or []):
            rel = name_to_release.get(name)
            if rel is None:
                continue
            records.append(SkillAdoptionRecord(
                skill_release=rel,
                project_id=project_id,
                round_seq=round_seq,
                agent_runtime_id=agent_id,
                invocation_count=0,   # placeholder; Stop hook accumulates real counts
            ))

    if records:
        SkillAdoptionRecord.objects.bulk_create(
            records, ignore_conflicts=True,
        )
    logger.info(
        '[skill-adoption] project=%s round=%s wrote=%d',
        project_id, round_seq, len(records),
    )
    return len(records)
