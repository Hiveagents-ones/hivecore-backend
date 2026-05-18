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
        # Phase 1 (now): LLM-emulated execution. The skill's SKILL.md body
        # is used as a system prompt; the scenario prompt is the user
        # message. The LLM's response is what a real ECI-mounted skill
        # would have produced. This gives the downstream judge LLM
        # meaningful output to evaluate without a full ECI roundtrip.
        #
        # TODO(eci-launch): upgrade to real ECI execution for fidelity.
        # 1. fetch_skill_bundle(rel.name) → tar.gz to temp / ephemeral OSS path
        # 2. launch ECI with SKILL_TEST_ECI_SPEC (cpu=1, mem=2Gi, lifetime=600s)
        # 3. ECI runs ``claude --print "<scenario.prompt>"`` with the mounted skill
        # 4. POST /api/v1/skill-test-runs/<run.id>/result/ with {output, error}
        output = _run_skill_via_llm(rel=rel, scenario=scenario)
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


def _run_skill_via_llm(*, rel, scenario) -> str:
    """LLM-emulate skill execution for a scenario (Phase 1 of TODO(eci-launch)).

    Uses the skill's SKILL.md body as the system prompt and runs the
    scenario prompt as a user message. Returns the LLM's response, which
    the judge LLM downstream then evaluates against ``expected_keywords``.

    Real ECI launch is the planned upgrade — see TODO(eci-launch) in
    ``run_skill_test_sync``.

    Args:
        rel (`SkillRelease`):
            Skill being tested.
        scenario (`SkillTestScenario`):
            Scenario whose prompt drives the test.

    Returns:
        `str`:
            LLM-produced output (truncated to 5000 chars to stay bounded).
            On any failure returns a structured error string so the run
            row gets persisted instead of raising.
    """
    try:
        from orchestration._coupling_estimator import _llm_client_and_model
        client, model = _llm_client_and_model()
    except Exception as exc:  # noqa: BLE001
        logger.warning('[skill-test] LLM client unavailable: %s', exc)
        return f'[runner-error] LLM client unavailable: {exc}'

    skill_md = rel.description or rel.description_short or ''
    if len(skill_md) > 4000:
        skill_md = skill_md[:4000] + '\n...[truncated]'

    system_prompt = (
        "You are an AI agent with a HiveCore skill loaded. The skill's "
        "SKILL.md body is provided below. Use it to answer the user's "
        "scenario prompt as if the skill is actively guiding your "
        "response. Be concrete and complete.\n\n"
        f"=== SKILL.md ({rel.name}) ===\n{skill_md}\n=== end skill ==="
    )

    try:
        resp = client.messages.create(
            model=model,
            max_tokens=2000,
            system=system_prompt,
            thinking={"type": "disabled"},
            messages=[{"role": "user", "content": scenario.prompt or ''}],
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            '[skill-test] LLM emulate call failed for %s/%s: %s',
            rel.name, scenario.scenario_name, exc,
        )
        return f'[runner-error] LLM call failed: {exc}'

    parts: list[str] = []
    for block in getattr(resp, 'content', []) or []:
        text = getattr(block, 'text', None)
        if isinstance(text, str):
            parts.append(text)
    out = ''.join(parts).strip()
    if not out:
        out = '[empty LLM response]'
    return out[:5000]
