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
    snap_lines_parts = []
    for e in passed_reqs_snapshot:
        rid = e["req_id"]
        reason = e.get("reason", "")[:80]
        file_anchor = e.get("file") or ""
        # Render file as visible anchor (`证据`) so critic can
        # formulate concrete counterexamples like "plan step N
        # touches src/Foo.tsx where req-X anchors at file:42 — N
        # will break it because ...". Other hints (endpoint, etc)
        # remain in hints dict for completeness but are secondary.
        if file_anchor:
            snap_lines_parts.append(
                f"- {rid}: {reason}\n  证据: {file_anchor}"
            )
        else:
            other = {k: v for k, v in (e.get("hints") or {}).items() if v}
            tail = f" | hints={other}" if other else ""
            snap_lines_parts.append(f"- {rid}: {reason}{tail}")
    snap_lines = "\n".join(snap_lines_parts) or "(no passed reqs yet)"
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
## 你的输出要求(自由叙述)

用工具(Read/Grep/Bash)实际读代码,然后**用中文散文**报告:

1. **每条 counterexample**(可以 0 条,也可以多条)按以下结构写:
   - 攻击目标: req-xxx
   - 攻击维度: completeness / break_risk / complexity / test_coverage 中的一个
   - 证据: 在 `<file>:<line>` 看到 X,plan 的第 N 步会移除/改变 X,因此 req-xxx 的 [具体验证方式] 会失败 (必须给 file:line 或 symbol)
   - 严重性: high / medium / low

2. **打分(0-10)** 对 plan 的 4 个维度:
   - completeness: 计划是否完整
   - break_risk: 破坏 passed req 的风险
   - complexity: 改动幅度
   - test_coverage: 验证方式是否充分

3. **总判决**: 写一句话 — 是 "breaks N passed reqs" / "clean" / "divergent" 之一

## 规则

1. Counterexample 必须**具体**: 至少给出 file:line 或 symbol name, 不接受"可能会破坏"这种笼统说法
2. 如果 planner 声明了 mitigation, 你要验证 mitigation 是否真能闭合攻击; 若不能, 把理由写进 evidence
3. 如果你**找不到任何 counterexample**, 直接说"verdict: clean,counterexamples 0 条" —— **这是合法结果,不要凑数**
4. 用 Bash 子集查 imports / git blame / 依赖链以加强证据,不要纯靠推理
5. **不需要输出 JSON**,自由用中文散文表达,后续 formatter 会把你的散文整理成 JSON。
5b. **确认流程硬规则 (P4 守卫,优先级最高)**: 若 subtask 描述或其验收反馈中
   含有「request_confirmation」「向用户确认」「经用户确认后再实施」类要求,
   则 plan 的步骤中**必须**包含调用 `mcp__user-gate__request_confirmation` 工具并等待用户回复
   的步骤,且该步骤必须先于实施改动的步骤。缺失此步骤 = 无条件产出一条
   completeness counterexample(severity high, 证据引用需求/反馈原文),verdict
   必须为 "divergent" —— 不受 Scope 约束条款限制,不接受"文案已实现"作为豁免;
   验收侧有确定性守卫,缺确认步骤的实现无论质量如何都会被判 FAIL。
5c. **工具存在性免检**: `mcp__user-gate__request_confirmation` 是平台注入执行 agent sidecar 的
   MCP 工具,**在你(critic)的环境里不可见但真实存在**。严禁以「工具不存在/
   找不到该工具」为由攻击含 request_confirmation 步骤的 plan(round 800-2 实证:
   critic 因此误杀了唯一合规的 plan)。对该工具的调用步骤只做顺序检查
   (须先于实施步骤),不做存在性检查。
6. **Scope 约束 (重要)**: 你只能攻击当前 subtask 责任范围内的回归。如果你想攻击的"缺失步骤"属于其他 subtask 的职责
   (例如「实现存储」子任务里你想攻击「没有重启服务后验证持久化」,但重启验证通常是后续验证子任务的事),
   不要在 completeness 维度攻击 —— acceptance 阶段会处理 cross-subtask 漏洞。判断标准: 若 evidence 需要
   touch 的 file 不在当前 subtask 描述提到的范围,且修复需要在其他 agent / 其他 subtask 才能完成,即视为越权,
   verdict 改为 clean。允许的攻击维度只剩 break_risk (plan 步骤会破坏 passed_reqs_snapshot 中已通过的 req)。

开始攻击。
"""


def build_formatter_prompt(critique_text: str) -> str:
    """Build a format-only prompt that converts the critic's prose into JSON.

    The critic LLM (qwen3.5-plus) reliably outputs Chinese prose but
    rarely emits a fenced JSON block. v120 split: critic stays in prose
    mode (round 1), this prompt feeds the prose to a second LLM call
    (round 2) whose only job is mechanical schema conversion.

    Round 2 prompt is short, has no thinking/tool component, and asks
    only for JSON — failure rate is empirically far below the
    combined "think + format" load placed on a single critic call.
    """
    return f"""\
将下列 critic 散文整理为严格 JSON。**只输出 JSON 块,不要任何解释文字**。

## Critic 散文

{critique_text}

## 输出 JSON 格式

```json
{{
  "counterexamples": [
    {{
      "target_req": "req-xxx",
      "attack_dim": "completeness|break_risk|complexity|test_coverage",
      "evidence": "在 <file>:<line> 依赖 X, plan 的第 N 步会移除/改变 X, 因此 req-xxx 的 [验证方式] 会失败",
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

- 完整提取散文里所有 counterexample(0 条则数组留空)
- 4 个维度评分必须填(散文没说就推断填 5)
- verdict 必须填,优先用散文里出现的判决词
- 直接输出 ```json fenced 块,不要 preamble / 解释 / markdown 标题
"""


async def run_critic(
    runner: Any,
    cwd: str,
    prompt: str,
    cli_config: dict,
    max_turns: int = 20,
    idle_timeout: int = 180,
) -> CriticResult:
    """Invoke critic in two passes (v120): freeform prose → JSON formatter.

    v119.18 history: critic LLM (qwen3.5-plus) returned prose 116/142
    times in round 168, all 3 retries also produced prose, so all 3
    retries failed parse. Forcing the same model to "think + emit
    JSON" in one shot is fundamentally fragile.

    v120 split:
        Pass 1: ClaudeRunner with tool access (Read/Grep/Bash) — let
                the critic explore the codebase and write Chinese prose
                naturally, no JSON pressure.
        Pass 2: A short anthropic SDK call (no tools, no thinking) that
                converts the prose to a strict JSON schema. This is
                a mechanical translation and reliably succeeds.

    Args:
        runner: ClaudeRunner instance for Pass 1.
        cwd: Agent workspace path.
        prompt: Critic prompt (from build_critic_prompt) — already
            instructs the LLM to output prose, not JSON.
        cli_config: Dict with model, anthropic_api_key, anthropic_base_url,
            optional disable_thinking.
        max_turns / idle_timeout: ClaudeRunner params for Pass 1.

    Returns:
        CriticResult with parsed data on success, error on failure.
    """
    # ── Pass 1: critic LLM produces freeform prose with tools ──
    pass1_result = await runner.run(
        prompt,
        cwd=cwd,
        model=cli_config.get("model", ""),
        max_turns=max_turns,
        idle_timeout=idle_timeout,
        api_key=cli_config.get("anthropic_api_key", ""),
        base_url=cli_config.get("anthropic_base_url", ""),
        phase="plan-critique-prose",
        disable_thinking=cli_config.get("disable_thinking", False),
        disallowed_tools=CRITIC_DISALLOWED_TOOLS,
    )
    prose_text = (pass1_result.text or "").strip()

    if not prose_text:
        return CriticResult(
            ok=False,
            raw_text="",
            error="empty_prose_from_pass1",
        )

    # ── Pass 2: short anthropic call converts prose → JSON ──
    formatter_prompt = build_formatter_prompt(prose_text)
    json_text = ""
    try:
        import anthropic
        client = anthropic.AsyncAnthropic(
            base_url=cli_config.get("anthropic_base_url", ""),
            api_key=cli_config.get("anthropic_api_key", ""),
        )
        msg = await client.messages.create(
            model=cli_config.get("model", ""),
            max_tokens=2048,
            messages=[{"role": "user", "content": formatter_prompt}],
            extra_body={"thinking": {"type": "disabled"}},
        )
        # Concatenate text content blocks
        for block in (msg.content or []):
            t = getattr(block, "text", "") or ""
            if t:
                json_text += t
    except Exception as exc:
        logger.warning(
            "[v126 T5] critic formatter (Pass 2) failed: %s", exc,
        )
        return CriticResult(
            ok=False,
            raw_text=prose_text,
            error=f"formatter_call_failed: {exc}",
        )

    parsed = parse_critic_output(json_text)
    if parsed.ok:
        logger.info(
            "[v126 T5] critic two-pass ok (prose=%d chars, json=%d chars)",
            len(prose_text), len(json_text),
        )
        return CriticResult(
            ok=True,
            data=parsed.data,
            raw_text=prose_text,
        )

    # Last-resort: try parsing the raw prose itself in case Pass 1
    # actually emitted JSON despite the prose-mode prompt.
    parsed_fallback = parse_critic_output(prose_text)
    if parsed_fallback.ok:
        logger.info(
            "[v126 T5] critic prose contained JSON (formatter "
            "skipped) — using prose JSON",
        )
        return CriticResult(
            ok=True,
            data=parsed_fallback.data,
            raw_text=prose_text,
        )

    logger.warning(
        "[v126 T5] critic two-pass failed: pass1_prose_chars=%d "
        "pass2_json_chars=%d parse_err=%s",
        len(prose_text), len(json_text), parsed.error,
    )
    return CriticResult(
        ok=False,
        raw_text=prose_text,
        error=f"two_pass_format_failed: {parsed.error}",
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


def build_planner_formatter_prompt(prose_text: str) -> str:
    """v142: Convert planner prose into strict JSON via second LLM call.

    Mirrors `build_formatter_prompt` (critic side).  The prose-writing
    LLM (sidecar worker, qwen3.5-plus) reliably produces 中文散文 with
    expanded mitigation reasoning, but cannot be coerced into a clean
    JSON schema in one shot — round b71ce205 showed 3/3 retries copied
    `mitigations:{}` despite a 30-char-min rule.  This second pass is
    a mechanical translation: short prompt, no thinking, no tools.
    """
    return f"""\
将下列 planner 散文整理为严格 JSON。**只输出 JSON 块,不要任何解释文字**。

## Planner 散文

{prose_text}

## 输出 JSON 格式

```json
{{
  "plan": [
    {{"step": 1, "action": "edit|create|delete|read|bash", "file": "<path>", "what": "<具体改动>"}}
  ],
  "mitigations": {{
    "<target_req_or_passed_req_id>": "<对应散文段的内容,必须 30+ 字,接受 OUT_OF_SCOPE: 前缀>"
  }},
  "self_score": {{
    "completeness": 0-10,
    "break_risk": 0-10,
    "complexity": 0-10,
    "test_coverage": 0-10
  }},
  "rationale": "<散文里的总结句>"
}}
```

## 规则

- 完整提取散文里所有 plan 步骤,按出现顺序编号
- mitigations 的 key 是 target_req (上一轮 critic 攻击点) 或 passed_req_id (作者主动提到的影响),
  value 是散文里对该 req 的回应段落 (保留原话,可以裁剪到 200 字以内)
- 散文里写 "OUT_OF_SCOPE: ..." 的,value 也要包含 OUT_OF_SCOPE 前缀
- 4 个评分维度从散文提取,散文没说就推断填 5
- rationale 用散文里的"一句话总结"句,没找到就用最后一段第一句
- 直接输出 ```json fenced 块,不要 preamble / 解释 / markdown 标题
"""


async def _format_planner_prose(
    prose_text: str,
    cli_config: dict,
) -> ParseResult:
    """v142: Pass 2 of planner two-pass — prose → JSON.

    Calls anthropic SDK directly from orchestrator container (no tool
    access needed; this is a mechanical schema conversion). Mirrors
    the Pass 2 path inside `run_critic`.
    """
    if not prose_text.strip():
        return ParseResult(ok=False, error="empty_prose")
    formatter_prompt = build_planner_formatter_prompt(prose_text)
    try:
        import anthropic
        client = anthropic.AsyncAnthropic(
            base_url=cli_config.get("anthropic_base_url", ""),
            api_key=cli_config.get("anthropic_api_key", ""),
        )
        msg = await client.messages.create(
            model=cli_config.get("model", ""),
            max_tokens=4096,
            messages=[{"role": "user", "content": formatter_prompt}],
            extra_body={"thinking": {"type": "disabled"}},
        )
        json_text = ""
        for block in (msg.content or []):
            t = getattr(block, "text", "") or ""
            if t:
                json_text += t
    except Exception as exc:
        logger.warning("[v142] planner formatter (Pass 2) failed: %s", exc)
        return ParseResult(ok=False, error=f"formatter_call_failed:{exc}")
    parsed = parse_planner_output(json_text)
    if parsed.ok:
        logger.info(
            "[v142] planner two-pass ok (prose=%d chars, json=%d chars)",
            len(prose_text), len(json_text),
        )
    else:
        logger.warning(
            "[v142] planner formatter parse failed: %s; json=%r",
            parsed.error, json_text[:300],
        )
    return parsed


# v164: action verbs that count as a real code change. A plan with
# only read/grep steps is treated as empty (worker gets no guidance).
_ACTIONABLE_ACTIONS = {"edit", "create", "delete", "write", "bash"}


def _planner_output_gaps(
    data: dict | None,
    required_targets: set,
) -> tuple[list, bool]:
    """Return (missing_mitigations, empty_plan) for a parsed planner dict.

    Shared gap check used by both the forced-tool_use primary path and
    the prose two-pass fallback so their acceptance criteria stay
    identical.

    Args:
        data (`dict | None`):
            Parsed planner output (plan / mitigations / self_score).
        required_targets (`set`):
            target_req ids from prior critic CEs that must be mitigated.

    Returns:
        `tuple[list, bool]`:
            (missing target_reqs, empty_plan flag). ``empty_plan`` is
            True when there is no actionable (edit/create/delete/write/
            bash) step.
    """
    data = data or {}
    mitigations = data.get("mitigations") or {}
    missing = [
        t for t in required_targets
        if not str(mitigations.get(t, "")).strip()
    ] if required_targets else []
    plan_steps = data.get("plan") or []
    actionable = [
        s for s in plan_steps
        if isinstance(s, dict)
        and str(s.get("action", "")).lower() in _ACTIONABLE_ACTIONS
    ]
    empty_plan = not (isinstance(plan_steps, list) and len(actionable) > 0)
    return missing, empty_plan


def _make_planner_plan_tool() -> dict:
    """v164: anthropic tool schema forcing structured planner output.

    Replaces the prose→JSON two-pass in the common case. ``mitigations``
    is required (may be an empty object, but the field must be present)
    so the planner cannot silently drop it — the exact failure the
    two-pass path fought with prompt rules that qwen ignored.

    Returns:
        `dict`:
            Anthropic tool definition for ``submit_plan_critique``.
    """
    return {
        "name": "submit_plan_critique",
        "description": (
            "提交 fix-round plan-critique 的结构化计划。plan 必须包含至少 "
            "1 个 action 为 edit/create/delete/bash 的改动步骤;"
            "mitigations 字段必填(可为空对象但字段必须存在),key 是 "
            "target_req 或 passed_req_id,value 是消解说明(接受 "
            "'OUT_OF_SCOPE: <原因>' 前缀)。"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "plan": {
                    "type": "array",
                    "description": "有序修改步骤",
                    "items": {
                        "type": "object",
                        "properties": {
                            "step": {"type": "integer"},
                            "action": {
                                "type": "string",
                                "enum": [
                                    "edit", "create", "delete",
                                    "write", "bash", "read",
                                ],
                            },
                            "file": {"type": "string"},
                            "what": {"type": "string"},
                        },
                        "required": ["action", "what"],
                    },
                },
                "mitigations": {
                    "type": "object",
                    "description": (
                        "req_id → 消解说明;对每个 prior CE 的 target_req "
                        "必须有条目"
                    ),
                    "additionalProperties": {"type": "string"},
                },
                "self_score": {
                    "type": "object",
                    "properties": {
                        "completeness": {"type": "integer"},
                        "break_risk": {"type": "integer"},
                        "complexity": {"type": "integer"},
                        "test_coverage": {"type": "integer"},
                    },
                },
                "rationale": {"type": "string"},
            },
            "required": ["plan", "mitigations", "self_score"],
        },
    }


def _unwrap_planner_tool_input(data: Any) -> Any:
    """Unwrap DashScope ``raw_arguments`` wrapping from tool_use input.

    Mirrors the orchestrator's ``_unwrap_tool_input`` for the subset
    relevant to the planner tool; kept local so this module stays
    importable without pulling in ``container_orchestrator``.
    """
    if not isinstance(data, dict) or "raw_arguments" not in data:
        return data
    raw = data["raw_arguments"]
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return data
    import re as _re
    raw = _re.sub(r"</?(?:tool_call|function[^>]*)>", "", raw).strip()
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        m = _re.search(r"\{[\s\S]*\}", raw)
        if m:
            try:
                return json.loads(m.group())
            except (json.JSONDecodeError, ValueError):
                pass
    return data


async def _invoke_planner_tool_use(
    prompt: str,
    cli_config: dict,
) -> ParseResult:
    """v164: primary planner path — single forced tool_use call.

    Direct structured output via ``submit_plan_critique`` with
    ``tool_choice`` forced and thinking disabled (qwen requires
    thinking=disabled to honor a forced tool_choice — see the coupling
    estimator / LLM-enrichment tool_use paths). On any failure this
    returns ``ok=False`` and the caller falls back to the prose
    two-pass path (which retains sidecar file exploration).

    Args:
        prompt (`str`):
            The planner prompt (same one used for the prose path).
        cli_config (`dict`):
            Keys: model, anthropic_api_key, anthropic_base_url.

    Returns:
        `ParseResult`:
            Parsed + schema-normalized planner dict, or ok=False.
    """
    try:
        import anthropic
        client = anthropic.AsyncAnthropic(
            base_url=cli_config.get("anthropic_base_url", ""),
            api_key=cli_config.get("anthropic_api_key", ""),
        )
        msg = await client.messages.create(
            model=cli_config.get("model", ""),
            max_tokens=4096,
            messages=[{"role": "user", "content": prompt}],
            tools=[_make_planner_plan_tool()],
            tool_choice={"type": "any"},
            extra_body={"thinking": {"type": "disabled"}},
        )
    except Exception as exc:
        logger.warning("[v164] planner tool_use call failed: %s", exc)
        return ParseResult(ok=False, error=f"tool_use_call_failed:{exc}")
    tool_input = None
    for block in (msg.content or []):
        if getattr(block, "type", None) == "tool_use":
            tool_input = _unwrap_planner_tool_input(
                getattr(block, "input", None)
            )
            break
    if not isinstance(tool_input, dict):
        return ParseResult(ok=False, error="tool_use_no_input")
    # Reuse the schema-tolerant normalization (fills defaults, clamps
    # scores) so downstream arbiter sees the same shape as the prose
    # path produces.
    return parse_planner_output(json.dumps(tool_input, ensure_ascii=False))


async def _invoke_planner_with_retry(
    planner_invoker: Any,
    prompt: str,
    max_retries: int = 3,
    prior_ces: list[dict] | None = None,
    cli_config: dict | None = None,
) -> ParseResult:
    """Call planner; retry up to `max_retries` times on malformed output.

    v119.18: bumped retries 1 → 3.  qwen3.5-plus has stochastic JSON
    output quality (round 167 had 9 missing-field warnings); a third
    attempt frequently lands a complete schema.  Combined with the
    parse_planner_output schema-tolerant fallback in _plan_arbiter,
    most loops should now reach the critic stage instead of force_pass.

    v141: when `prior_ces` is non-empty (prior critic round attacks),
    enforce that `mitigations` covers every CE's target_req.  Round
    323 v140 evidence: planner ran 5 cap_exhausted iterations on
    task-2/4/5 with `mitigations: {}` every iteration — silent
    refusal.  Coverage check forces the planner to either acknowledge
    the attack (write a real mitigation) or explicitly mark it
    OUT_OF_SCOPE — both are accountable, mute refusal is not.

    Args:
        planner_invoker: Async callable(prompt_str) -> raw_llm_text.
        prompt (`str`):
            The planner prompt to send.
        max_retries (`int`, optional):
            Total attempts (initial + retries).  Default 3.
        prior_ces (`list[dict] | None`, optional):
            Counterexamples from the previous critic iteration.  When
            non-empty, the planner output must mitigate each one (or
            mark OUT_OF_SCOPE).  Pass None on iter=1.

    Returns:
        `ParseResult`:
            ParseResult with ok=True on first success, ok=False after
            all attempts failed.
    """
    prior_ces = prior_ces or []
    required_targets = {
        c.get("target_req") for c in prior_ces
        if isinstance(c, dict) and c.get("target_req")
    }
    cli_config = cli_config or {}
    last_result: ParseResult | None = None
    enriched_prompt = prompt

    # v164 (P0 perf) — primary path: single forced tool_use call.
    # 335 smoke R2/R3 evidence: the prose two-pass path (sidecar prose
    # Pass 1 + orchestrator formatter Pass 2) burned 45-60 min per
    # round because every empty-plan / missing-mitigation gap forced a
    # full sidecar re-invocation (8× "[v148] planner gap" + 9×
    # "PERSISTED after 3 attempts" in one run).  A forced tool_use call
    # guarantees the schema in one shot; only when it fails or produces
    # a gapped plan do we fall back to the (slower) prose two-pass.
    tool_result = await _invoke_planner_tool_use(prompt, cli_config)
    if tool_result.ok:
        missing, empty_plan = _planner_output_gaps(
            tool_result.data, required_targets,
        )
        if not missing and not empty_plan:
            logger.info(
                "[v164] planner tool_use ok (plan=%d steps) — "
                "skipped prose two-pass",
                len((tool_result.data or {}).get("plan", []) or []),
            )
            return tool_result
        logger.warning(
            "[v164] planner tool_use gapped (missing=%s empty_plan=%s) "
            "— falling back to prose two-pass",
            missing[:3], empty_plan,
        )
    else:
        logger.warning(
            "[v164] planner tool_use unavailable (%s) — "
            "falling back to prose two-pass", tool_result.error,
        )

    for attempt in range(1, max_retries + 1):
        # v142: Pass 1 — sidecar worker writes Chinese prose (no JSON
        # pressure).  Pass 2 — orchestrator-side anthropic call extracts
        # the structured fields via build_planner_formatter_prompt.
        raw = await planner_invoker(enriched_prompt)
        prose = (raw or "").strip()
        if not prose:
            r = ParseResult(ok=False, error="empty_prose_from_pass1")
        else:
            r = await _format_planner_prose(prose, cli_config)
        if r.ok:
            # v148 (P0) — gap REJECT (was warn-only in v141).
            # 335 round 95c2cf8d R3 RCA: planner's first 3 attempts
            # returned mitigations:{} or plan:[], warn-only branch let
            # them ride through; worker reverse-engineered and broke
            # req-1566.a.  Now any of the two gaps forces a corrective
            # retry:
            #   - mitigation gap (only when prior_ces present)
            #   - empty plan (always — even iter 1 with no prior CEs)
            #
            # v150 — empty_plan now also catches "read-only" plans.
            # 335 round 68e58cb7 R3 trace: planner's prose was just
            # "我已经了解了完整的项目状态" + a list of Read steps,
            # producing a non-empty plan that contained zero edits.
            # Worker received `plan_block` with 4 read items, did
            # nothing, fix round failed.  An action-set check that
            # requires at least one edit/create/delete/bash step
            # rejects this pattern even when len(plan) > 0.
            missing, empty_plan = _planner_output_gaps(
                r.data, required_targets,
            )

            if missing or empty_plan:
                if attempt < max_retries:
                    logger.warning(
                        "[v148] planner gap on attempt %d/%d: "
                        "missing_mitigations=%s empty_plan=%s — "
                        "retrying with inlined corrective prompt",
                        attempt, max_retries,
                        missing[:3], empty_plan,
                    )
                    gap_lines = []
                    if missing:
                        gap_lines.append(
                            "## 上次输出缺失的 mitigation\n"
                            "你**必须**对以下每个 target_req 写一段 "
                            "mitigation (≥30 字, 或显式标 "
                            "'OUT_OF_SCOPE: <原因>'):"
                        )
                        for t in missing:
                            gap_lines.append(f"- {t}")
                    if empty_plan:
                        gap_lines.append(
                            "## 上次 plan 没有任何改动步骤\n"
                            "你**必须**给出至少 1 个 action 是 "
                            "**edit / create / delete / bash** 的步骤。"
                            "上次只有 read/grep 步骤,等于探查代码后"
                            "就停止——worker 拿到这种 plan 会无指引,"
                            "触发自由发挥并破坏已通过 req。\n"
                            "**禁止**用「我已经了解了状态」这种探查"
                            "总结作为 plan,必须给出具体改动: "
                            "「edit X.ts 的 fooBar() 函数,改成…」"
                            "或「create Y.tsx 包含…」。"
                        )
                    enriched_prompt = (
                        prompt + "\n\n" + "\n".join(gap_lines)
                    )
                    continue
                else:
                    logger.warning(
                        "[v148] planner gap PERSISTED after %d "
                        "attempts: missing=%s empty_plan=%s — "
                        "downstream arbiter P1 will loop on empty plan",
                        max_retries, missing[:3], empty_plan,
                    )
            if attempt > 1:
                logger.info(
                    "[v126 T6] planner recovered on attempt %d", attempt,
                )
            return r
        last_result = r
        if attempt < max_retries:
            logger.warning(
                "[v126 T6] planner malformed (%s) attempt %d/%d, retrying",
                r.error, attempt, max_retries,
            )
    return last_result or ParseResult(ok=False, error="no_result")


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
        ce_lines = []
        for ce in prior_counterexamples:
            tgt = ce.get("target_req", "?")
            dim = ce.get("attack_dim", "?")
            ev = ce.get("evidence", "")[:200]
            ce_lines.append(f"- target={tgt} dim={dim}: {ev}")
        prior_block = (
            "\n\n## 上一轮 critic 攻击点 (你必须逐条回应)\n\n"
            + "\n".join(ce_lines)
            + "\n"
        )
    # v142: switched from JSON schema-forced output to prose+formatter
    # two-pass.  Pass 1 (this prompt) lets planner write Chinese prose
    # naturally — no JSON pressure, mitigation paragraphs expand on
    # their own.  Pass 2 (build_planner_formatter_prompt) extracts the
    # structured fields mechanically.  Reason: v141 evidence on round
    # b71ce205 showed sidecar worker ignored "must populate mitigations"
    # JSON rule and copied `mitigations:{}` across all 3 retries.  When
    # asked to write prose ("explain how each plan step impacts each
    # passed req"), the same model produces 5+ sentence paragraphs.
    return (
        "[PLAN_CRITIQUE_REQUIRED]\n\n"
        "你是 fix-round plan 对抗系统的 **planner (蓝队)**。critic 会读你写的 plan "
        "并攻击,你需要让 plan 既能完成 subtask,又不破坏已通过的 requirements。\n\n"
        "你**只能规划,不能改**: 不要调用 Edit/Write/MultiEdit/Bash 修改文件。"
        "可以用 Read/Grep 查文件确认状态,但 Read/Grep 只是辅助,**不算 plan 步骤**。\n\n"
        f"## 当前 subtask\n\n{subtask_description}\n\n"
        f"## 已通过的 requirements (你不能破坏这些)\n\n{snap_lines}\n"
        f"{prior_block}"
        "## 你的输出要求 (自由叙述,不用 JSON)\n\n"
        "用**中文散文**报告以下内容,后续会有 formatter 把你的散文整理成 JSON:\n\n"
        "1. **修改 plan**: 列出每一步,精确到 file:function/字段。\n"
        "   **硬约束**: plan 必须包含至少 1 个改动步骤,**action 是 "
        "edit / create / delete / bash 中的一个**。\n"
        "   只写 `action: read` 的 plan 等于没 plan,worker 不会做任何修改,"
        "fix round 失败。**不允许**只写「我已经了解了状态」这种探查总结。\n"
        "   建议格式:\n"
        "   - 第 1 步: edit `path/to/file.ts` 的 `funcX` —— 改成 ...\n"
        "   - 第 2 步: create `path/to/new.ts` —— 包含 ... 内容\n"
        "   - 第 3 步: bash 启动服务 svc-start ...(如需运行时验证)\n\n"
        "2. **对每条 passed req 的影响分析**: 对 passed_reqs_snapshot 里**可能受你"
        "改动影响**的 req,逐条说明你的 plan 如何不破坏它(改了哪个 file/symbol、避开了"
        "什么、做了什么 mitigation 步骤)。无影响的 req 不用提。\n\n"
        "3. **如果上面有「上一轮 critic 攻击点」**: 对每个 target_req 写一段:\n"
        "   - 如果你接受攻击: 解释你 plan 怎么具体消解(改哪个 step / file / 避开"
        "哪个 symbol)\n"
        "   - 如果你认为攻击越权 (该问题属于其他 subtask): 写明 'OUT_OF_SCOPE: "
        "<原因>',例如「该攻击点属于验证子任务范围,我的 subtask 仅负责实现」\n"
        "   - 不允许敷衍跳过,每个 target_req 都要回应一次\n\n"
        "4. **自我评分** (0-10 各 4 个维度,中文给出): completeness 完整度 / break_risk "
        "破坏风险 / complexity 改动幅度 / test_coverage 验证充分度。\n\n"
        "5. **一句话总结**: 整体思路 (rationale)。**rationale 不能是**"
        "「我已经了解了完整状态」这种探查总结,**必须**说明你打算怎么修。\n\n"
        "## 规则\n\n"
        "- 自由用中文散文,不需要 JSON 代码块,formatter 会负责结构化\n"
        "- plan 步骤具体: 给 file + symbol + 改什么,不接受「修复 bug」这种笼统话\n"
        "- 每个 prior CE 的 target_req 必须独立段落回应 (接受 / OUT_OF_SCOPE)\n"
        "- 一律不调用 Edit/Write/MultiEdit/Bash 写操作; Read/Grep 读操作可以,但"
        "**最终 plan 至少 1 个 edit/create/delete/bash 步骤**\n"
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
            prior_ces=prior_ces, cli_config=cli_config,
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
            plan_steps=planner_last.get("plan", []),  # v148 P1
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
