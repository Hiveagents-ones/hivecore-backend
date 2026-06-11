"""Multi-scenario test orchestration + auto-generation (Roadmap 阶段 2 G2).

Coordinates the 3-attempt-per-scenario protocol on top of
:func:`orchestration.composer.skill_test_runner.run_skill_test_sync`:

- :func:`auto_generate_scenarios_for_skill` drafts realistic test prompts
  via LLM tool-use.
- :func:`run_multi_scenario_test` executes scenarios x attempts and feeds
  each output through an LLM judge.
- :func:`aggregate_test_report` rolls the runs up into pass-rate / p50 /
  p95 / variance metrics for the Wizard UI.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

ATTEMPTS_PER_SCENARIO = 3
DEFAULT_SCENARIO_COUNT = 3


_SCENARIO_GEN_TOOL = {
    "name": "emit_scenarios",
    "description": "Generate test scenarios for a skill.",
    "input_schema": {
        "type": "object",
        "required": ["scenarios"],
        "properties": {
            "scenarios": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["name", "prompt"],
                    "properties": {
                        "name": {"type": "string"},
                        "prompt": {"type": "string"},
                        "expected_keywords": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                    },
                },
            },
        },
    },
}


_SCENARIO_GEN_PROMPT = """You are generating realistic test scenarios for a HiveCore skill.

Skill metadata:
  name: {name}
  description: {description}
  hivecore_type: {hivecore_type}
  for_templates: {for_templates}

Generate exactly {count} realistic test prompts a real user would write. Each scenario should:
- Test a different aspect of the skill
- Be a complete, standalone user request
- Include expected_keywords that should appear in a good response

Emit via emit_scenarios."""


def auto_generate_scenarios_for_skill(
    skill_release,
    llm_client: Any,
    llm_model: str,
    count: int = DEFAULT_SCENARIO_COUNT,
) -> list:
    """LLM-draft realistic test scenarios for a SkillRelease.

    Args:
        skill_release (`SkillRelease`):
            Target skill to generate scenarios for.
        llm_client (`Any`):
            Anthropic-compatible client exposing ``messages.create``.
        llm_model (`str`):
            Model id to dispatch the generation call against.
        count (`int`, optional):
            How many scenarios to generate (defaults to 3).

    Returns:
        `list`:
            List of persisted ``SkillTestScenario`` rows (idempotent on
            (skill_release, scenario_name)).
    """
    from execution.models import SkillTestScenario

    prompt = _SCENARIO_GEN_PROMPT.format(
        name=skill_release.name,
        description=skill_release.description_short or skill_release.description[:500],
        hivecore_type=skill_release.hivecore_type,
        for_templates=skill_release.for_templates or ['universal'],
        count=count,
    )
    resp = llm_client.messages.create(
        model=llm_model,
        max_tokens=2000,
        tools=[_SCENARIO_GEN_TOOL],
        tool_choice={"type": "tool", "name": "emit_scenarios"},
        thinking={"type": "disabled"},
        messages=[{"role": "user", "content": prompt}],
    )
    scenarios_data: list[dict] = []
    for block in resp.content:
        if getattr(block, "type", None) == "tool_use":
            scenarios_data = list(block.input.get("scenarios", []))
            break

    created = []
    for sd in scenarios_data[:count]:
        scenario, _ = SkillTestScenario.objects.get_or_create(
            skill_release=skill_release,
            scenario_name=sd.get('name', f'auto-{len(created)}')[:128],
            defaults={
                'prompt': sd.get('prompt', ''),
                'expected_keywords': sd.get('expected_keywords', []),
            },
        )
        created.append(scenario)
    return created


_JUDGE_TOOL = {
    "name": "emit_scenario_verdict",
    "description": "Score a skill's output against expected behavior.",
    "input_schema": {
        "type": "object",
        "required": ["score", "reason"],
        "properties": {
            "score": {"type": "number", "description": "0.0 to 1.0"},
            "reason": {"type": "string"},
        },
    },
}


_JUDGE_PROMPT = """Evaluate the skill's output against the test scenario.

Scenario:
  name: {name}
  prompt: {prompt}
  expected_keywords: {keywords}

Skill output:
{output}

Score 0.0-1.0 where:
- 1.0: fully addresses the prompt, covers expected concepts
- 0.5: partial coverage
- 0.0: irrelevant or wrong

Emit via emit_scenario_verdict."""


def judge_scenario_output_sync(
    *,
    client: Any,
    model: str,
    scenario,
    run_output: str,
) -> tuple[float, str]:
    """LLM-judge a single scenario run output.

    Args:
        client (`Any`):
            Anthropic-compatible client.
        model (`str`):
            Model id to dispatch the judge call against.
        scenario (`SkillTestScenario`):
            The scenario the run was for.
        run_output (`str`):
            Captured agent output (truncated to 5000 chars in the prompt).

    Returns:
        `tuple[float, str]`:
            ``(score, reason)`` where score is in ``[0.0, 1.0]``.
    """
    prompt = _JUDGE_PROMPT.format(
        name=scenario.scenario_name,
        prompt=scenario.prompt,
        keywords=scenario.expected_keywords or [],
        output=run_output[:5000],
    )
    resp = client.messages.create(
        model=model,
        max_tokens=300,
        tools=[_JUDGE_TOOL],
        tool_choice={"type": "tool", "name": "emit_scenario_verdict"},
        thinking={"type": "disabled"},
        messages=[{"role": "user", "content": prompt}],
    )
    for block in resp.content:
        if getattr(block, "type", None) == "tool_use":
            payload = dict(block.input)
            return float(payload.get('score', 0)), str(payload.get('reason', 'no reason'))
    return 0.0, 'judge produced no verdict'


def aggregate_test_report(runs: list) -> dict:
    """Aggregate a list of SkillTestRun rows into a structured report.

    Args:
        runs (`list`):
            ``SkillTestRun`` instances; may be empty.

    Returns:
        `dict`:
            Report shape ``{pass_rate, p50_score, p95_score, variance,
            total_runs, per_scenario, failure_summary}``.
    """
    if not runs:
        return {
            'pass_rate': 0.0,
            'p50_score': 0.0,
            'p95_score': 0.0,
            'variance': 0.0,
            'per_scenario': [],
            'failure_summary': [],
        }

    scores = [r.llm_score for r in runs if r.llm_score is not None]
    if scores:
        scores_sorted = sorted(scores)
        n = len(scores_sorted)
        p50 = scores_sorted[n // 2]
        p95 = scores_sorted[min(int(n * 0.95), n - 1)]
        mean = sum(scores) / n
        variance = sum((s - mean) ** 2 for s in scores) / n
    else:
        p50 = p95 = variance = 0.0

    pass_count = sum(1 for r in runs if (r.llm_score or 0) >= 0.6)
    pass_rate = pass_count / len(runs) if runs else 0.0

    by_scenario: dict = {}
    for r in runs:
        name = r.scenario.scenario_name
        by_scenario.setdefault(name, []).append({
            'attempt': r.attempt_index,
            'score': r.llm_score,
            'reason': r.llm_reason,
            'status': r.status,
        })
    per_scenario = [
        {'scenario_name': name, 'attempts': attempts}
        for name, attempts in by_scenario.items()
    ]

    failures = [
        {'scenario': r.scenario.scenario_name, 'reason': r.llm_reason or r.error}
        for r in runs if (r.llm_score or 1.0) < 0.6
    ]

    return {
        'pass_rate': pass_rate,
        'p50_score': p50,
        'p95_score': p95,
        'variance': variance,
        'total_runs': len(runs),
        'per_scenario': per_scenario,
        'failure_summary': failures[:10],
    }


def run_multi_scenario_test(
    *,
    skill_release,
    scenarios: list,
    llm_client: Any,
    llm_model: str,
) -> dict:
    """Execute the multi-scenario test protocol.

    For each scenario, launch ``ATTEMPTS_PER_SCENARIO`` runs via
    :func:`orchestration.composer.skill_test_runner.run_skill_test_sync`,
    judge each output, then aggregate.

    Args:
        skill_release (`SkillRelease`):
            Skill being exercised (currently unused after scenario
            lookup but retained for symmetry / future ECI plumbing).
        scenarios (`list`):
            Iterable of ``SkillTestScenario`` rows to exercise.
        llm_client (`Any`):
            Anthropic-compatible client used for the judge.
        llm_model (`str`):
            Model id for the judge call.

    Returns:
        `dict`:
            Aggregated report (see :func:`aggregate_test_report`).
    """
    from orchestration.composer.skill_test_runner import run_skill_test_sync

    all_runs = []
    for scenario in scenarios:
        for attempt in range(ATTEMPTS_PER_SCENARIO):
            run = run_skill_test_sync(scenario, attempt=attempt)
            if run.status == run.Status.COMPLETED:
                try:
                    score, reason = judge_scenario_output_sync(
                        client=llm_client,
                        model=llm_model,
                        scenario=scenario,
                        run_output=run.output,
                    )
                    run.llm_score = score
                    run.llm_reason = reason
                    run.save(update_fields=['llm_score', 'llm_reason'])
                except Exception as exc:  # noqa: BLE001
                    logger.warning('[skill-test] judge failed: %s', exc)
            all_runs.append(run)

    return aggregate_test_report(all_runs)
