"""SkillTestRunner — execute a SkillTestScenario inside a skill-test ECI.

Roadmap 阶段 2 G1: precision execution environment for skill testing.
Current implementation: synchronous in-process stub. Real ECI launch
deferred (TODO(eci-launch) — requires multi_container coordination).
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from execution.models import SkillTestRun, SkillTestScenario  # noqa: F401

logger = logging.getLogger(__name__)


# ECI spec used when the real launch path is wired (TODO(eci-launch))
SKILL_TEST_ECI_SPEC = {
    "cpu": "1",
    "memory": "2Gi",
    "lifetime_seconds": 600,
    "env": {"SKILL_TEST_MODE": "true"},
}


def run_skill_test_sync(scenario, attempt: int):
    """Run one (scenario, attempt) combination synchronously.

    Args:
        scenario (`SkillTestScenario`):
            The scenario row to exercise.
        attempt (`int`):
            Attempt index (0-2 for the 3-attempt protocol).

    Returns:
        `SkillTestRun`:
            The persisted run row, either COMPLETED with stub output or
            FAILED with an error message.
    """
    from django.utils import timezone
    from execution.models import SkillRelease, SkillTestRun

    rel: SkillRelease = scenario.skill_release

    run = SkillTestRun.objects.create(
        scenario=scenario,
        attempt_index=attempt,
        status=SkillTestRun.Status.RUNNING,
        started_at=timezone.now(),
    )

    try:
        # TODO(eci-launch): replace stub with real ECI execution
        # 1. fetch_skill_bundle(rel.name) → tar.gz to temp dir
        # 2. launch ECI with SKILL_TEST_ECI_SPEC
        # 3. ECI runs `claude --print "<scenario.prompt>"` against the mounted skill
        # 4. collect stdout / stderr, write to run.output / run.error
        output = (
            f"[STUB OUTPUT]\n"
            f"Skill: {rel.name}@{rel.version}\n"
            f"Scenario: {scenario.scenario_name}\n"
            f"Prompt: {scenario.prompt}\n"
            f"Attempt: {attempt}\n"
            f"This is a placeholder. Real ECI execution pending (Task 10 follow-up)."
        )
        run.output = output
        run.status = SkillTestRun.Status.COMPLETED
        run.completed_at = timezone.now()
        run.save(update_fields=['output', 'status', 'completed_at'])
    except Exception as exc:  # noqa: BLE001 — runner must always persist state
        logger.warning(
            '[skill-test] run failed for %s/%s: %s',
            rel.name, scenario.scenario_name, exc,
        )
        run.status = SkillTestRun.Status.FAILED
        run.error = str(exc)[:2000]
        run.completed_at = timezone.now()
        run.save(update_fields=['status', 'error', 'completed_at'])
    return run
