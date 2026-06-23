"""SkillTestRunner — execute a SkillTestScenario inside a skill-test ECI.

Roadmap 阶段 2 G1: precision execution environment for skill testing.
Phase 1 (default): synchronous LLM-emulate path.
Phase 2 (flag-gated): real ECI launch + callback poll.
Set ``SKILL_TEST_USE_REAL_ECI=1`` to enable the Phase 2 path.
"""
from __future__ import annotations

import logging
import os
import time
from typing import TYPE_CHECKING

from django.utils import timezone

if TYPE_CHECKING:
    from execution.models import SkillTestRun, SkillTestScenario  # noqa: F401

logger = logging.getLogger(__name__)


# ECI spec used when the real launch path is wired (Phase 2)
SKILL_TEST_ECI_SPEC = {
    "cpu": "1",
    "memory": "2Gi",
    "lifetime_seconds": 600,
    "env": {"SKILL_TEST_MODE": "true"},
}

# Monkeypatchable in tests to avoid real sleep delays.
_REAL_ECI_POLL_SECONDS = 5

_REAL_ECI_TIMEOUT_SECONDS = int(os.environ.get(
    'SKILL_TEST_REAL_ECI_TIMEOUT_SECONDS', '300',
))


def run_skill_test_sync(scenario, attempt: int):
    """Run one (scenario, attempt) combination synchronously.

    When ``SKILL_TEST_USE_REAL_ECI=1`` is set, launches a one-shot ECI
    ContainerGroup that runs the real ``claude --print`` against the
    mounted skill bundle and polls for the result callback (up to
    ``SKILL_TEST_REAL_ECI_TIMEOUT_SECONDS``, default 300 s).

    When the flag is unset (default / Phase 1), uses the LLM-emulate path
    unchanged.

    Args:
        scenario (`SkillTestScenario`):
            The scenario row to exercise.
        attempt (`int`):
            Attempt index (0-2 for the 3-attempt protocol).

    Returns:
        `SkillTestRun`:
            The persisted run row, either COMPLETED with output or
            FAILED with an error message.
    """
    from execution.models import SkillRelease, SkillTestRun

    rel: SkillRelease = scenario.skill_release

    run = SkillTestRun.objects.create(
        scenario=scenario,
        attempt_index=attempt,
        status=SkillTestRun.Status.RUNNING,
        started_at=timezone.now(),
    )

    try:
        if os.environ.get('SKILL_TEST_USE_REAL_ECI') == '1':
            # Phase 2: real ECI launch + poll for callback.
            _run_via_real_eci(run, rel)
        else:
            # Phase 1 (default): LLM-emulate execution.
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
        run.refresh_from_db()  # in case the real-eci branch already saved
        if run.status == SkillTestRun.Status.RUNNING:
            run.status = SkillTestRun.Status.FAILED
            run.error = str(exc)[:2000]
            run.completed_at = timezone.now()
            run.save(update_fields=['status', 'error', 'completed_at'])
    return run


def _run_via_real_eci(run, rel) -> None:
    """Phase 2 path: launch a one-shot ECI test container, poll for the
    result POST callback. Mutates ``run`` in place via DB save.

    Args:
        run (`SkillTestRun`):
            The run row to finalize (already RUNNING in the DB).
        rel (`SkillRelease`):
            The skill release being tested.
    """
    from django.conf import settings as _dj_settings
    from api._skill_test_run_auth import mint_token
    from orchestration._oss_signing import sign_get_url
    from orchestration.skill_test_eci_launcher import (
        build_and_launch_skill_test_eci,
    )
    from execution.models import SkillTestRun

    # 1. Sign OSS bundle URL (30-min window — enough for ECI cold start + run)
    try:
        signed_url = sign_get_url(rel.oss_key, expires_seconds=1800)
    except Exception as exc:
        run.status = SkillTestRun.Status.FAILED
        run.error = f'[runner-error] OSS sign failed: {exc}'[:2000]
        run.completed_at = timezone.now()
        run.save(update_fields=['status', 'error', 'completed_at'])
        return

    # 2. Mint one-shot HMAC token for the container's callback POST.
    token = mint_token(
        run_id=str(run.id),
        ttl_seconds=_REAL_ECI_TIMEOUT_SECONDS + 60,
    )

    # 3. Launch ECI ContainerGroup.
    backend_url = (
        getattr(_dj_settings, 'BACKEND_PUBLIC_URL', '')
        or 'https://mainapi.yisuitec.com'
    )
    cg_id = build_and_launch_skill_test_eci(
        run=run,
        signed_skill_url=signed_url,
        backend_token=token,
        backend_url=backend_url,
    )
    if cg_id is None:
        run.status = SkillTestRun.Status.FAILED
        run.error = '[runner-error] ECI launch failed'
        run.completed_at = timezone.now()
        run.save(update_fields=['status', 'error', 'completed_at'])
        return

    logger.info(
        '[skill-test] run=%s polling for ECI callback (cg=%s)',
        run.id, cg_id,
    )

    # 4. Poll for the result callback (result endpoint finalises the row).
    timeout_secs = int(os.environ.get(
        'SKILL_TEST_REAL_ECI_TIMEOUT_SECONDS', str(_REAL_ECI_TIMEOUT_SECONDS),
    ))
    deadline = time.time() + timeout_secs
    while time.time() < deadline:
        time.sleep(_REAL_ECI_POLL_SECONDS)
        latest = SkillTestRun.objects.filter(pk=run.pk).only('status').first()
        if latest is None:
            break
        if latest.status != SkillTestRun.Status.RUNNING:
            # Result endpoint already finalised the row.
            run.refresh_from_db()
            return

    # Timeout — mark FAILED. ECI auto-cleans with restart_policy='Never'.
    run.refresh_from_db()
    if run.status == SkillTestRun.Status.RUNNING:
        run.status = SkillTestRun.Status.FAILED
        run.error = (
            f'[runner-error] ECI timed out after {timeout_secs}s'
        )
        run.completed_at = timezone.now()
        run.save(update_fields=['status', 'error', 'completed_at'])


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
