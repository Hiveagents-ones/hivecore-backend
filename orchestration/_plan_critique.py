# -*- coding: utf-8 -*-
"""v126 Plan-Critique adversarial loop.

Red team (critic) = fresh ClaudeCode session in the agent's workspace,
with a read-only tool set, whose job is to find counterexamples proving
the planner's plan will break a passed requirement.

This module contains:
    - CRITIC_DISALLOWED_TOOLS: list of tool names the critic cannot use
    - build_critic_prompt: assemble the attack prompt
    - run_critic: invoke ClaudeRunner once, parse output, retry once on
      malformed JSON
    - (T6) run_adversarial_loop: orchestrate planner/critic/arbiter until
      pass/force_pass
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

from orchestration._plan_arbiter import (
    ArbiterDecision,
    ParseResult,
    arbitrate,
    parse_critic_output,
    parse_planner_output,
    score_diff,
)

logger = logging.getLogger(__name__)


# Every tool that can mutate workspace/disk/network outbound. The critic
# may *read* anything but must never edit. Specific tool names are what
# Claude Code CLI accepts via --disallowed-tools.
CRITIC_DISALLOWED_TOOLS = [
    "Edit",
    "Write",
    "MultiEdit",
    "NotebookEdit",
    # WebFetch/WebSearch blocked to keep critic localized to the workspace
    "WebFetch",
    "WebSearch",
]


@dataclass
class CriticResult:
    ok: bool
    data: dict = field(default_factory=dict)
    raw_text: str = ""
    error: str = ""


def build_critic_prompt(
    subtask_description: str,
    planner_output: dict,
    passed_reqs_snapshot: list[dict],
    regression_playbook: list[str],
    prior_counterexamples: list[dict],
) -> str:
    """Compose the critic attack prompt.

    Arguments:
        subtask_description: Full subtask text (what agent is being asked to do).
        planner_output: Parsed planner JSON (plan, mitigations, self_score).
        passed_reqs_snapshot: From _passed_reqs_snapshot.build_passed_reqs_snapshot.
        regression_playbook: Short list of past-round break patterns.
        prior_counterexamples: Previous iteration's CE list (empty for iter 1).

    Returns:
        Prompt string to feed to ClaudeRunner.
    """
    planner_json = json.dumps(planner_output, ensure_ascii=False, indent=2)
    snap_lines = "\n".join(
        f"- {e['req_id']}: {e.get('reason', '')[:80]} | hints={e.get('hints', {})}"
        for e in passed_reqs_snapshot
    ) or "(no passed reqs yet)"
    playbook_lines = "\n".join(f"- {p}" for p in regression_playbook) or "(empty)"
    prior_ce_block = ""
    if prior_counterexamples:
        prior_ce_json = json.dumps(prior_counterexamples, ensure_ascii=False, indent=2)
        prior_ce_block = (
            f"\n\n## Prior iteration counterexamples (上轮攻击)\n"
            f"The planner already received these. Verify the new plan's mitigations "
            f"actually close them, AND find any new attack surface.\n\n"
            f"```json\n{prior_ce_json}\n```\n"
        )

    return f"""\
你是 HiveCore fix-round plan 对抗系统的 **红队 critic**。

## 你的任务

planner (蓝队) agent 即将执行一个 subtask,他/她给出了一份修改计划。你的任务是**攻击这份 plan**: 找出具体的 counterexample 证明 plan 会破坏某个已经通过的 requirement。

你**只能读,不能改**。允许的工具: Read, Grep, Glob, Bash (只读子集: grep / git blame / git log / ls / find / cat / head / tail / npm ls / node --eval for analysis)。禁止 Edit, Write, MultiEdit, WebFetch, WebSearch (已通过 --disallowed-tools 拦截)。

## 当前 subtask

{subtask_description}

## Planner 的计划

```json
{planner_json}
```

## 已通过的 requirements (攻击目标 —— 你要证明 plan 会破坏其中之一)

{snap_lines}

## 回归模式 playbook (历史上这些改动曾造成破坏)

{playbook_lines}
{prior_ce_block}
## 你要输出的 JSON

```json
{{
  "counterexamples": [
    {{
      "target_req": "req-xxx",
      "attack_dim": "completeness|break_risk|complexity|test_coverage",
      "evidence": "在 <file>:<line> 依赖 X, plan 的 [第 N 步] 会移除/改变 X, 因此 req-xxx 的 [验证方式] 会失败",
      "severity": "high|medium|low"
    }}
  ],
  "critic_score": {{
    "completeness": 0-10,
    "break_risk": 0-10,
    "complexity": 0-10,
    "test_coverage": 0-10
  }},
  "verdict": "breaks N passed reqs | clean | divergent"
}}
```

## 规则

1. Counterexample 必须**具体**: 至少给出 file:line 或 symbol name, 不接受"可能会破坏"这种笼统说法
2. 如果 planner 声明了 mitigation, 你要验证 mitigation 是否真能闭合攻击; 若不能, 把理由写进 evidence
3. 如果你**找不到任何 counterexample**, 输出空 `counterexamples: []` + verdict "clean" —— **这是合法结果,不要凑数**
4. 用 Bash 子集查 imports / git blame / 依赖链以加强证据,不要纯靠推理
5. 只输出 JSON 块,不要其他文字

开始攻击。
"""


async def run_critic(
    runner: Any,
    cwd: str,
    prompt: str,
    cli_config: dict,
    max_turns: int = 20,
    idle_timeout: int = 180,
) -> CriticResult:
    """Invoke ClaudeRunner once (with 1 retry on malformed JSON).

    Args:
        runner: ClaudeRunner instance (or mock with .run() AsyncMock).
        cwd: Agent workspace path (/workspace/backend, /workspace/frontend, ...).
        prompt: Critic prompt (from build_critic_prompt).
        cli_config: Dict with model, anthropic_api_key, anthropic_base_url,
            optional disable_thinking.
        max_turns / idle_timeout: ClaudeRunner params.

    Returns:
        CriticResult with parsed data on success, error explanation on failure.
    """
    async def _once() -> tuple[str, int]:
        result = await runner.run(
            prompt,
            cwd=cwd,
            model=cli_config.get("model", ""),
            max_turns=max_turns,
            idle_timeout=idle_timeout,
            api_key=cli_config.get("anthropic_api_key", ""),
            base_url=cli_config.get("anthropic_base_url", ""),
            phase="plan-critique",
            disable_thinking=cli_config.get("disable_thinking", False),
            disallowed_tools=CRITIC_DISALLOWED_TOOLS,
        )
        return result.text or "", getattr(result, "return_code", 0) or 0

    text, _rc = await _once()
    parsed = parse_critic_output(text)
    if parsed.ok:
        return CriticResult(ok=True, data=parsed.data, raw_text=text)

    logger.warning("[v126 T5] critic malformed (%s), retrying once", parsed.error)
    text2, _rc2 = await _once()
    parsed2 = parse_critic_output(text2)
    if parsed2.ok:
        return CriticResult(ok=True, data=parsed2.data, raw_text=text2)

    return CriticResult(
        ok=False,
        raw_text=(text2 or text),
        error=f"malformed_after_retry: {parsed2.error}",
    )


# ---------------------------------------------------------------------------
# T6: Adversarial revision loop + root cause reporter
# ---------------------------------------------------------------------------


@dataclass
class AdversarialResult:
    """Result of a complete planner↔critic↔arbiter revision loop."""

    verdict: str                                   # "pass" | "force_pass"
    iterations: int                                # how many rounds ran
    final_plan: dict                               # last planner output
    final_critic: dict | None                      # last critic output (None on early planner fail)
    decision_log: list[ArbiterDecision] = field(default_factory=list)
    root_cause: dict | None = None                 # populated on force_pass


def build_root_cause(
    planner_last: dict,
    critic_last: dict | None,
    iterations: int,
    failure_mode: str,
) -> dict:
    """Assemble root_cause JSON for force_pass archival.

    Args:
        planner_last (`dict`):
            Planner's final valid output (may be empty if failure_mode is
            planner_malformed).
        critic_last (`dict | None`):
            Critic's final output (may be None if critic never ran).
        iterations (`int`):
            Total iterations attempted.
        failure_mode (`str`):
            One of cap_exhausted, planner_malformed, critic_failed,
            planner_hang.

    Returns:
        `dict`:
            Root cause mapping with failure_mode, iterations, final_diff,
            unresolved_counterexamples, planner_final_plan, and
            critic_final_verdict.
    """
    planner_score = (planner_last or {}).get("self_score", {})
    critic_score = (critic_last or {}).get("critic_score", {})
    return {
        "failure_mode": failure_mode,
        "iterations": iterations,
        "final_diff": score_diff(planner_score, critic_score),
        "unresolved_counterexamples": list(
            (critic_last or {}).get("counterexamples", [])
        ),
        "planner_final_plan": planner_last,
        "critic_final_verdict": (critic_last or {}).get("verdict", "n/a"),
    }


async def _invoke_planner_with_retry(
    planner_invoker: Any,
    prompt: str,
) -> ParseResult:
    """Call planner; retry once on malformed output.

    Args:
        planner_invoker: Async callable(prompt_str) -> raw_llm_text.
        prompt (`str`):
            The planner prompt to send.

    Returns:
        `ParseResult`:
            ParseResult with ok=True on success, ok=False after two failures.
    """
    raw = await planner_invoker(prompt)
    r = parse_planner_output(raw or "")
    if r.ok:
        return r
    logger.warning("[v126 T6] planner malformed (%s), retrying once", r.error)
    raw2 = await planner_invoker(prompt)
    r2 = parse_planner_output(raw2 or "")
    return r2


def _planner_prompt(
    subtask_description: str,
    passed_reqs_snapshot: list[dict],
    prior_counterexamples: list[dict],
) -> str:
    """Build planner prompt including CEs to address from prior iteration.

    Args:
        subtask_description (`str`):
            Full subtask text.
        passed_reqs_snapshot (`list[dict]`):
            Previously-passed requirements the planner must not break.
        prior_counterexamples (`list[dict]`):
            CEs from the previous critic iteration (empty on iter 1).

    Returns:
        `str`:
            Formatted prompt string.
    """
    snap_lines = "\n".join(
        f"- {e['req_id']}: {e.get('reason', '')[:80]}"
        for e in passed_reqs_snapshot
    ) or "(none)"
    prior_block = ""
    if prior_counterexamples:
        ce_json = json.dumps(prior_counterexamples, ensure_ascii=False, indent=2)
        prior_block = (
            "\n\n## 上一轮 critic 攻击点 (你必须在 mitigations 里逐条消解)\n\n"
            f"```json\n{ce_json}\n```\n"
        )
    return (
        "[PLAN_CRITIQUE_REQUIRED]\n\n"
        f"当前 subtask:\n{subtask_description}\n\n"
        f"已通过的 requirements (攻击目标, 你不能破坏这些):\n{snap_lines}\n"
        f"{prior_block}"
        "按 CLAUDE.md `## 修复轮计划对抗` 段描述的 JSON 格式输出你的 plan。\n"
        "只输出一个 JSON 块,不要 edit/write/bash。\n"
    )


async def run_adversarial_loop(
    planner_invoker: Any,
    critic_runner: Any,
    cwd: str,
    subtask_description: str,
    passed_reqs_snapshot: list[dict],
    regression_playbook: list[str],
    cli_config: dict,
    cap: int = 5,
    event_sink=None,       # async callable(event_dict) for Redis
    artifact_sink=None,    # async callable(artifact: str, iter_idx: int, data: dict)
    round_id: str = "",
    subtask_id: str = "",
) -> AdversarialResult:
    """Run planner↔critic↔arbiter loop until pass or force_pass.

    Args:
        planner_invoker:
            Async callable(prompt_str) -> raw_llm_text.
        critic_runner:
            ClaudeRunner instance (or mock with .run() async method).
        cwd (`str`):
            Agent workspace path.
        subtask_description (`str`):
            Full description of the current subtask.
        passed_reqs_snapshot (`list[dict]`):
            Requirements already passing that must not be broken.
        regression_playbook (`list[str]`):
            Short list of historical break patterns.
        cli_config (`dict`):
            Keys: model, anthropic_api_key, anthropic_base_url,
            disable_thinking.
        cap (`int`, optional):
            Maximum iterations before force_pass. Default 5.
        event_sink (optional):
            Async callable(event_dict) for Redis pub/sub emission.
        artifact_sink (optional):
            Async callable(artifact, iter_idx, data) for OSS persistence.
        round_id (`str`, optional):
            Execution round ID for observability keys.
        subtask_id (`str`, optional):
            Subtask ID for observability keys.

    Returns:
        `AdversarialResult`:
            Contains verdict ("pass"|"force_pass"), iteration count,
            final plan/critic data, decision log, and root_cause on
            force_pass.
    """
    planner_last: dict = {}
    critic_last: dict | None = None
    prior_ces: list[dict] = []
    decision_log: list[ArbiterDecision] = []

    for iter_idx in range(1, cap + 1):
        # 1. Planner
        planner_prompt = _planner_prompt(
            subtask_description, passed_reqs_snapshot, prior_ces,
        )
        planner_parsed = await _invoke_planner_with_retry(
            planner_invoker, planner_prompt,
        )
        if not planner_parsed.ok:
            # Planner malformed after retry → force_pass immediately
            rc = build_root_cause(
                planner_last=planner_last,
                critic_last=critic_last,
                iterations=iter_idx,
                failure_mode="planner_malformed",
            )
            if artifact_sink is not None:
                try:
                    await artifact_sink("root_cause", iter_idx, rc)
                except Exception as exc:
                    logger.warning("[v126 T8] artifact_sink (root_cause) failed: %s", exc)
            return AdversarialResult(
                verdict="force_pass",
                iterations=iter_idx,
                final_plan=planner_last,
                final_critic=critic_last,
                decision_log=decision_log,
                root_cause=rc,
            )
        planner_last = planner_parsed.data

        # 2. Critic
        critic_prompt = build_critic_prompt(
            subtask_description=subtask_description,
            planner_output=planner_last,
            passed_reqs_snapshot=passed_reqs_snapshot,
            regression_playbook=regression_playbook,
            prior_counterexamples=prior_ces,
        )
        critic_result = await run_critic(
            runner=critic_runner,
            cwd=cwd,
            prompt=critic_prompt,
            cli_config=cli_config,
        )
        if not critic_result.ok:
            # Critic failure degrades to empty CEs + planner score so arbiter
            # can still pass if diff is tight.
            logger.warning(
                "[v126 T6] critic failed at iter %d (%s); treating as no CE",
                iter_idx, critic_result.error,
            )
            critic_last = {
                "counterexamples": [],
                "critic_score": planner_last.get("self_score", {}),
                "verdict": "critic_failed",
            }
        else:
            critic_last = critic_result.data

        # 3. Arbiter
        decision = arbitrate(
            iter_idx=iter_idx,
            planner_score=planner_last.get("self_score", {}),
            critic_score=critic_last.get("critic_score", {}),
            counterexamples=critic_last.get("counterexamples", []),
            cap=cap,
        )
        decision_log.append(decision)

        # T8: emit per-iter event + persist artifacts
        if event_sink is not None:
            try:
                await event_sink(build_iter_event(
                    round_id=round_id,
                    subtask_id=subtask_id,
                    iter_idx=iter_idx,
                    verdict=decision.verdict,
                    ce_count=decision.ce_count,
                ))
            except Exception as exc:
                logger.warning("[v126 T8] event_sink failed: %s", exc)
        if artifact_sink is not None:
            try:
                await artifact_sink("planner", iter_idx, planner_last)
                await artifact_sink("critic", iter_idx, critic_last or {})
            except Exception as exc:
                logger.warning("[v126 T8] artifact_sink failed: %s", exc)

        if decision.verdict == "pass":
            return AdversarialResult(
                verdict="pass",
                iterations=iter_idx,
                final_plan=planner_last,
                final_critic=critic_last,
                decision_log=decision_log,
            )
        if decision.verdict == "force_pass":
            rc = build_root_cause(
                planner_last=planner_last,
                critic_last=critic_last,
                iterations=iter_idx,
                failure_mode="cap_exhausted",
            )
            if artifact_sink is not None:
                try:
                    await artifact_sink("root_cause", iter_idx, rc)
                except Exception as exc:
                    logger.warning("[v126 T8] artifact_sink (root_cause) failed: %s", exc)
            return AdversarialResult(
                verdict="force_pass",
                iterations=iter_idx,
                final_plan=planner_last,
                final_critic=critic_last,
                decision_log=decision_log,
                root_cause=rc,
            )

        # 4. Feed CEs into next iteration for planner to address
        prior_ces = critic_last.get("counterexamples", [])

    # Unreachable: arbiter always returns a terminal verdict at iter == cap
    rc = build_root_cause(
        planner_last=planner_last,
        critic_last=critic_last,
        iterations=cap,
        failure_mode="cap_exhausted",
    )
    if artifact_sink is not None:
        try:
            await artifact_sink("root_cause", iter_idx, rc)
        except Exception as exc:
            logger.warning("[v126 T8] artifact_sink (root_cause) failed: %s", exc)
    return AdversarialResult(
        verdict="force_pass",
        iterations=cap,
        final_plan=planner_last,
        final_critic=critic_last,
        decision_log=decision_log,
        root_cause=rc,
    )


# ── v126 T8: observability helpers ──────────────────────────────────

_OSS_ARTIFACT_SLUGS = {
    "planner": "r{iter}_planner.json",
    "critic": "r{iter}_critic.json",
    "arbiter": "arbiter.jsonl",
    "root_cause": "root_cause.json",
}


def build_iter_event(
    round_id: str,
    subtask_id: str,
    iter_idx: int,
    verdict: str,
    ce_count: int,
) -> dict:
    """Shape a Redis pub/sub event for plan-critique progress.

    Matches the envelope shape used by other orchestrator events
    (`phase`, `round_id`, plus phase-specific fields).
    """
    return {
        "phase": "plan-critique",
        "round_id": round_id,
        "subtask_id": subtask_id,
        "iter": iter_idx,
        "verdict": verdict,
        "ce_count": ce_count,
    }


def build_oss_key(
    tenant: str,
    project: str,
    round_id: str,
    subtask_id: str,
    iter_idx: int,
    artifact: str,
) -> str:
    """OSS object key for plan-critique artifacts.

    artifact ∈ {"planner", "critic", "arbiter", "root_cause"}.
    arbiter & root_cause keys are iteration-independent (one per subtask).
    """
    slug_tmpl = _OSS_ARTIFACT_SLUGS[artifact]
    slug = slug_tmpl.format(iter=iter_idx)
    return (
        f"deliveries/{tenant}/{project}/{round_id}"
        f"/plan-critique/{subtask_id}/{slug}"
    )
