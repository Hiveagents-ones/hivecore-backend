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
    ParseResult,
    parse_critic_output,
    parse_planner_output,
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
