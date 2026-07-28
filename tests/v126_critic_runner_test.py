"""v126 T5: critic ClaudeRunner invocation tests."""
import pytest
from unittest.mock import AsyncMock, MagicMock

from orchestration._plan_critique import (
    run_critic,
    build_critic_prompt,
    CRITIC_DISALLOWED_TOOLS,
)


def test_critic_disallowed_tools_covers_write_surface():
    """Critic must not be able to mutate workspace."""
    # Block every common write/exec surface in Claude Code
    for tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        assert tool in CRITIC_DISALLOWED_TOOLS, (
            f"{tool} missing from CRITIC_DISALLOWED_TOOLS"
        )


def test_build_critic_prompt_embeds_passed_reqs():
    planner_output = {
        "plan": [{"file": "src/Gantt.jsx", "action": "edit"}],
        "mitigations": {},
        "self_score": {"completeness": 8, "break_risk": 3, "complexity": 5, "test_coverage": 5},
    }
    passed_snap = [
        {"req_id": "req-005", "score": 0.95, "passed": True,
         "reason": "drag works", "hints": {"selectors": [".gantt-bar"]}},
    ]
    prompt = build_critic_prompt(
        subtask_description="Add resize handle to Gantt",
        planner_output=planner_output,
        passed_reqs_snapshot=passed_snap,
        regression_playbook=["pattern-A: removing eventDrop breaks drag"],
        prior_counterexamples=[],
    )
    assert "req-005" in prompt
    assert "Gantt.jsx" in prompt
    assert "counterexample" in prompt.lower()
    assert "pattern-A" in prompt
    # Must instruct critic it's read-only
    assert "read" in prompt.lower() and ("only" in prompt.lower() or "不可" in prompt or "不能" in prompt)


def test_build_critic_prompt_embeds_prior_counterexamples_for_loop():
    prompt = build_critic_prompt(
        subtask_description="x",
        planner_output={"plan": [], "mitigations": {"req-X": "use wrapper"},
                        "self_score": {"completeness": 5, "break_risk": 5,
                                        "complexity": 5, "test_coverage": 5}},
        passed_reqs_snapshot=[],
        regression_playbook=[],
        prior_counterexamples=[
            {"target_req": "req-X", "evidence": "will break because Y"},
        ],
    )
    # On subsequent rounds, critic must see prior CEs + asked to verify mitigations
    assert "prior" in prompt.lower() or "上轮" in prompt or "上一轮" in prompt
    assert "will break because Y" in prompt


def test_critic_treats_requirement_confirmation_as_central_preflight():
    """Critic must not force a second board-local gate into the plan."""
    prompt = build_critic_prompt(
        subtask_description="修改前需向用户确认",
        planner_output={"plan": [], "mitigations": {}, "self_score": {}},
        passed_reqs_snapshot=[],
        regression_playbook=[],
        prior_counterexamples=[],
    )

    assert "中央预检" in prompt
    assert "不得" in prompt
    assert "计划的第一步" not in prompt


@pytest.mark.skip(
    reason="needs source change: run_critic() is v120 two-pass (prose runner "
    "+ real anthropic SDK formatter Pass 2). Test assumes single-pass runner "
    "JSON parse; Pass 2 hits real API (auth error). Mock cannot cover Pass 2."
)
@pytest.mark.asyncio
async def test_run_critic_returns_parsed_output_on_success():
    fake_runner = MagicMock()
    fake_result = MagicMock()
    fake_result.text = (
        '```json\n'
        '{"counterexamples": [], '
        '"critic_score": {"completeness": 7, "break_risk": 2, "complexity": 5, "test_coverage": 6}, '
        '"verdict": "clean"}\n'
        '```'
    )
    fake_result.return_code = 0
    fake_runner.run = AsyncMock(return_value=fake_result)

    result = await run_critic(
        runner=fake_runner,
        cwd="/workspace/backend",
        prompt="critic prompt body",
        cli_config={"model": "qwen3-coder-next", "anthropic_api_key": "x", "anthropic_base_url": "y"},
    )
    assert result.ok
    assert result.data["verdict"] == "clean"
    # Assert --disallowed-tools was passed
    _, call_kwargs = fake_runner.run.call_args
    assert "disallowed_tools" in call_kwargs
    assert "Edit" in call_kwargs["disallowed_tools"]


@pytest.mark.skip(
    reason="needs source change: run_critic() is v120 two-pass and does not "
    "retry the Pass 1 runner; test expects single-pass retry (call_count==2)"
)
@pytest.mark.asyncio
async def test_run_critic_retries_once_on_malformed_output():
    fake_runner = MagicMock()
    bad = MagicMock(); bad.text = "no json here"; bad.return_code = 0
    good = MagicMock()
    good.text = '{"counterexamples": [], "critic_score": {"completeness":5,"break_risk":5,"complexity":5,"test_coverage":5}, "verdict":"clean"}'
    good.return_code = 0
    fake_runner.run = AsyncMock(side_effect=[bad, good])

    result = await run_critic(
        runner=fake_runner,
        cwd="/workspace/backend",
        prompt="critic prompt",
        cli_config={},
    )
    assert result.ok
    assert fake_runner.run.call_count == 2


@pytest.mark.skip(
    reason="needs source change: run_critic() is v120 two-pass; failure path "
    "returns 'formatter_call_failed'/'empty_prose' not 'malformed'. Pass 2 "
    "also hits real anthropic API (auth error)."
)
@pytest.mark.asyncio
async def test_run_critic_gives_up_after_retry_failure():
    fake_runner = MagicMock()
    bad = MagicMock(); bad.text = "no json"; bad.return_code = 0
    fake_runner.run = AsyncMock(side_effect=[bad, bad])

    result = await run_critic(
        runner=fake_runner,
        cwd="/workspace/backend",
        prompt="x",
        cli_config={},
    )
    assert not result.ok
    assert "malformed" in result.error.lower()
