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


# ── Task 2: _invoke_agent_for_critic integration tests ──
import pytest
from unittest.mock import AsyncMock, MagicMock


@pytest.mark.asyncio
async def test_invoke_agent_for_critic_pushes_critic_metadata():
    """_invoke_agent_for_critic must push synthetic task with
    metadata.plan_critique_critic == 'true' and skip_plan_critique
    set so the sidecar doesn't recurse."""
    from orchestration.container_orchestrator import ContainerOrchestrator

    orch = ContainerOrchestrator.__new__(ContainerOrchestrator)
    inst = MagicMock()
    inst.url = "http://127.0.0.1:48001"
    orch._agent_instances = {"Agent-X": inst}
    orch.executor = MagicMock()
    orch.executor.push_tasks_to_agent = AsyncMock(return_value={"ok": True})
    orch.executor.execute_board = AsyncMock()
    orch._await_plan_reply = AsyncMock(return_value="critic prose output")

    result = await orch._invoke_agent_for_critic(
        agent_id="Agent-X",
        critic_prompt="attack this plan",
        timeout=10,
    )
    assert result == "critic prose output"

    pushed_tasks = orch.executor.push_tasks_to_agent.call_args[0][1]
    assert len(pushed_tasks) == 1
    task = pushed_tasks[0]
    assert task["description"] == "attack this plan"
    assert task["status"] == "pending"
    assert task["metadata"]["plan_critique_critic"] == "true"
    assert task["metadata"]["skip_plan_critique"] == "true"
    assert task["task_id"].startswith("plan-critique-critic-Agent-X-")


@pytest.mark.asyncio
async def test_invoke_agent_for_critic_returns_empty_when_agent_missing():
    from orchestration.container_orchestrator import ContainerOrchestrator
    orch = ContainerOrchestrator.__new__(ContainerOrchestrator)
    orch._agent_instances = {}
    result = await orch._invoke_agent_for_critic(
        agent_id="Agent-Missing", critic_prompt="x",
    )
    assert result == ""


@pytest.mark.asyncio
async def test_invoke_agent_for_critic_returns_empty_when_push_fails():
    """If push_tasks_to_agent returns None (board push failed),
    _invoke_agent_for_critic must short-circuit to empty string."""
    from orchestration.container_orchestrator import ContainerOrchestrator
    orch = ContainerOrchestrator.__new__(ContainerOrchestrator)
    inst = MagicMock()
    inst.url = "http://127.0.0.1:48001"
    orch._agent_instances = {"Agent-X": inst}
    orch.executor = MagicMock()
    orch.executor.push_tasks_to_agent = AsyncMock(return_value=None)
    result = await orch._invoke_agent_for_critic(
        agent_id="Agent-X", critic_prompt="x",
    )
    assert result == ""


@pytest.mark.asyncio
async def test_invoke_agent_for_critic_skips_rules_recap():
    """Critic prompt must NOT have _TASK_RULES_RECAP appended.
    _append_rules_recap must skip critic tasks (parallel to
    plan_critique_plan_only short-circuit)."""
    from orchestration.container_orchestrator import (
        ContainerOrchestrator, _append_rules_recap, _TASK_RULES_RECAP,
    )
    critic_task = {
        "task_id": "plan-critique-critic-Agent-X-abc",
        "description": "pure critic prompt",
        "metadata": {"plan_critique_critic": "true"},
    }
    out = _append_rules_recap(critic_task)
    assert _TASK_RULES_RECAP not in out["description"]
    assert out["description"] == "pure critic prompt"


@pytest.mark.asyncio
async def test_run_plan_critique_swap_uses_a2a_critic_runner(monkeypatch):
    """End-to-end test: _run_plan_critique_for_subtask creates an
    A2ACriticRunner (not ClaudeRunner) and the run_adversarial_loop
    receives it. Also verifies cli_config carries anthropic_api_key
    from acceptance_cfg overlay (regression test for v126 #168)."""
    from orchestration import container_orchestrator as co_mod
    from orchestration._plan_critique_a2a import A2ACriticRunner

    captured: dict = {}
    async def fake_run_adversarial_loop(**kwargs):
        captured.update(kwargs)
        return None

    monkeypatch.setattr(
        "orchestration._plan_critique.run_adversarial_loop",
        fake_run_adversarial_loop,
    )

    orch = co_mod.ContainerOrchestrator.__new__(co_mod.ContainerOrchestrator)
    orch.config = {
        "llm_config": {"model": "qwen3.5-plus"},
        "acceptance_llm_config": {
            "anthropic_api_key": "sk-test",
            "anthropic_base_url": "https://x.example.com",
        },
    }
    inst = MagicMock()
    inst.url = "http://127.0.0.1:48001"
    orch._agent_instances = {"Agent-X": inst}
    orch.sse = None

    await co_mod._run_plan_critique_for_subtask(
        orchestrator_self=orch,
        agent_id="Agent-X",
        subtask={"task_id": "t1", "description": "do thing"},
        passed_reqs_snapshot=[],
        regression_playbook=[],
        agent_repo_path="/workspace/agent-X",
    )

    # Critical: critic_runner is A2ACriticRunner, not ClaudeRunner
    assert isinstance(captured["critic_runner"], A2ACriticRunner)
    # cli_config carries Pass 2 formatter creds (regression v126 #168)
    cfg = captured["cli_config"]
    assert cfg["anthropic_api_key"] == "sk-test"
    assert cfg["anthropic_base_url"] == "https://x.example.com"
    assert cfg["disable_thinking"] is True
    assert cfg["model"] == "qwen3.5-plus"


@pytest.mark.asyncio
async def test_run_plan_critique_appends_fix_strategy_to_playbook(monkeypatch, tmp_path):
    """Verify _run_plan_critique_for_subtask injects repos summary +
    fine_deps + contracts summary into regression_playbook before
    invoking run_adversarial_loop. critic running in sidecar may not
    see /workspace/shared, so prompt-injection is required."""
    from orchestration import container_orchestrator as co_mod

    captured: dict = {}
    async def fake_run_adversarial_loop(**kwargs):
        captured.update(kwargs)
        return None
    monkeypatch.setattr(
        "orchestration._plan_critique.run_adversarial_loop",
        fake_run_adversarial_loop,
    )

    # Stub api_spec.json under /tmp so the contracts summary can read it
    contracts_dir = tmp_path / "shared" / "contracts"
    contracts_dir.mkdir(parents=True)
    api_spec_path = contracts_dir / "api_spec.json"
    api_spec_path.write_text(
        '{"paths": {'
        '"/api/v1/tasks": {"get": {}, "post": {}},'
        '"/api/v1/tasks/{id}": {"get": {}, "put": {}, "delete": {}}'
        "}}",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "orchestration.container_orchestrator._API_SPEC_PATH",
        str(api_spec_path),
    )

    orch = co_mod.ContainerOrchestrator.__new__(co_mod.ContainerOrchestrator)
    orch.config = {"llm_config": {"model": "qwen3.5-plus"}}
    orch._fix_strategy = {
        "repos": [
            {"name": "backend", "framework": "Express", "port": 8000},
            {"name": "frontend", "framework": "Vite", "port": 5173},
        ],
    }
    inst = MagicMock()
    inst.url = "http://127.0.0.1:48001"
    orch._agent_instances = {"Agent-X": inst}
    orch.sse = None

    await co_mod._run_plan_critique_for_subtask(
        orchestrator_self=orch,
        agent_id="Agent-X",
        subtask={
            "task_id": "t1",
            "description": "do thing",
            "fine_dependencies": [
                {
                    "source": "Agent-X/task-2",
                    "target": "Agent-Y/task-1",
                    "why": "needs API contract from Y",
                },
            ],
        },
        passed_reqs_snapshot=[],
        regression_playbook=["existing pattern"],
        agent_repo_path="/workspace/agent-X",
    )
    pb = captured.get("regression_playbook") or []
    assert "existing pattern" in pb  # original entries preserved
    assert any("[fix_strategy]" in p and "backend" in p for p in pb), pb
    assert any("[fine_deps]" in p and "Agent-Y/task-1" in p for p in pb), pb
    assert any("[contracts]" in p and "/api/v1/tasks" in p for p in pb), pb


@pytest.mark.asyncio
async def test_run_plan_critique_handles_missing_contracts_gracefully(monkeypatch, tmp_path):
    """If api_spec.json doesn't exist, _run_plan_critique_for_subtask
    must NOT crash; it just skips the contracts entry."""
    from orchestration import container_orchestrator as co_mod

    captured: dict = {}
    async def fake_run_adversarial_loop(**kwargs):
        captured.update(kwargs)
        return None
    monkeypatch.setattr(
        "orchestration._plan_critique.run_adversarial_loop",
        fake_run_adversarial_loop,
    )
    monkeypatch.setattr(
        "orchestration.container_orchestrator._API_SPEC_PATH",
        str(tmp_path / "missing.json"),  # nonexistent
    )

    orch = co_mod.ContainerOrchestrator.__new__(co_mod.ContainerOrchestrator)
    orch.config = {"llm_config": {"model": "qwen3.5-plus"}}
    orch._fix_strategy = {}  # no repos
    inst = MagicMock()
    inst.url = "http://127.0.0.1:48001"
    orch._agent_instances = {"Agent-X": inst}
    orch.sse = None

    await co_mod._run_plan_critique_for_subtask(
        orchestrator_self=orch,
        agent_id="Agent-X",
        subtask={"task_id": "t1", "description": "do thing"},
        passed_reqs_snapshot=[],
        regression_playbook=[],
        agent_repo_path="/workspace/agent-X",
    )
    pb = captured.get("regression_playbook") or []
    # No fix_strategy, no contracts → playbook stays empty
    assert pb == []
