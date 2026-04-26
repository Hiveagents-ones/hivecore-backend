"""Tests for A2ACriticRunner adapter."""
import asyncio
import pytest

from orchestration._plan_critique_a2a import A2ACriticRunner


@pytest.mark.asyncio
async def test_run_returns_invoker_text_with_rc_zero():
    async def invoker(prompt: str) -> str:
        assert prompt == "critic prompt"
        return "counterexample 1: req-1 breaks at file:42"
    runner = A2ACriticRunner(invoker)
    result = await runner.run("critic prompt", cwd="/ignored", phase="x")
    assert result.text == "counterexample 1: req-1 breaks at file:42"
    assert result.return_code == 0
    assert result.success is True
    assert result.loop_detected is False
    assert result.idle_timeout is False


@pytest.mark.asyncio
async def test_run_empty_text_marks_idle_timeout():
    async def invoker(prompt: str) -> str:
        return ""
    runner = A2ACriticRunner(invoker)
    result = await runner.run("p", cwd="/ignored")
    assert result.text == ""
    assert result.return_code == -1
    assert result.success is False
    assert result.idle_timeout is True


@pytest.mark.asyncio
async def test_run_invoker_returns_none_treated_as_empty():
    async def invoker(prompt: str) -> str:
        return None
    runner = A2ACriticRunner(invoker)
    result = await runner.run("p", cwd="/ignored")
    assert result.text == ""
    assert result.return_code == -1


@pytest.mark.asyncio
async def test_run_ignores_extra_kwargs():
    """ClaudeRunner.run takes many kwargs (model, api_key, ...);
    adapter must accept and ignore them."""
    async def invoker(prompt: str) -> str:
        return "ok"
    runner = A2ACriticRunner(invoker)
    result = await runner.run(
        "p",
        cwd="/x",
        model="qwen3.5-plus",
        max_turns=20,
        idle_timeout=180,
        api_key="sk-x",
        base_url="https://x",
        phase="plan-critique-prose",
        disable_thinking=True,
        disallowed_tools=["Edit", "Write"],
    )
    assert result.text == "ok"


@pytest.mark.asyncio
async def test_run_invoker_exception_marks_idle_timeout():
    async def invoker(prompt: str) -> str:
        raise RuntimeError("a2a channel down")
    runner = A2ACriticRunner(invoker)
    result = await runner.run("p", cwd="/x")
    assert result.text == ""
    assert result.return_code == -1
    assert result.idle_timeout is True
    assert "a2a_invoker_exception" in result.loop_reason
    assert "a2a channel down" in result.loop_reason


@pytest.mark.asyncio
async def test_run_invoker_returns_non_str_coerces_to_str():
    async def invoker(prompt: str) -> str:
        return {"unexpected": "dict"}  # type: ignore[return-value]
    runner = A2ACriticRunner(invoker)
    result = await runner.run("p", cwd="/x")
    assert isinstance(result.text, str)
    # truthy non-str → str() conversion → non-empty → rc=0
    assert result.return_code == 0
