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
async def test_invoke_agent_for_critic_uses_tagged_direct_a2a():
    """Critic work must bypass the shared worker task board.

    Batched critique requests target the same sidecar concurrently.  Pushing
    them onto the worker board and sending an untagged wake message starts
    multiple board executors which race on ``current_task_id``.  A direct,
    tagged A2A request routes to the dedicated read-only critic handler.
    """
    from orchestration.container_orchestrator import ContainerOrchestrator

    orch = ContainerOrchestrator.__new__(ContainerOrchestrator)
    inst = MagicMock()
    inst.url = "http://127.0.0.1:48001"
    orch._agent_instances = {"Agent-X": inst}
    orch.executor = MagicMock()
    orch.executor.execute_node = AsyncMock(return_value={
        "success": True,
        "output_text": "critic prose output",
        "error": "",
    })

    result = await orch._invoke_agent_for_critic(
        agent_id="Agent-X",
        critic_prompt="attack this plan",
        timeout=10,
    )
    assert result == "critic prose output"

    call = orch.executor.execute_node.call_args.kwargs
    assert call["agent_url"] == "http://127.0.0.1:48001"
    assert call["agent_role"] == "Agent-X"
    assert call["context"] == "attack this plan"
    assert call["metadata"]["plan_critique_critic"] == "true"
    assert call["metadata"]["skip_plan_critique"] == "true"
    assert call["node_id"].startswith("plan-critique-critic-Agent-X-")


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
async def test_invoke_agent_for_critic_returns_empty_when_a2a_fails():
    """A failed direct A2A response degrades to an empty critic reply."""
    from orchestration.container_orchestrator import ContainerOrchestrator
    orch = ContainerOrchestrator.__new__(ContainerOrchestrator)
    inst = MagicMock()
    inst.url = "http://127.0.0.1:48001"
    orch._agent_instances = {"Agent-X": inst}
    orch.executor = MagicMock()
    orch.executor.execute_node = AsyncMock(return_value={
        "success": False,
        "output_text": "",
        "error": "sidecar unavailable",
    })
    result = await orch._invoke_agent_for_critic(
        agent_id="Agent-X", critic_prompt="x",
    )
    assert result == ""


@pytest.mark.asyncio
async def test_invoke_agent_for_plan_uses_tagged_direct_a2a():
    """Planner work also bypasses the shared worker task board."""
    from orchestration.container_orchestrator import ContainerOrchestrator

    orch = ContainerOrchestrator.__new__(ContainerOrchestrator)
    inst = MagicMock()
    inst.url = "http://127.0.0.1:48001"
    orch._agent_instances = {"Agent-X": inst}
    orch.executor = MagicMock()
    orch.executor.confirmation_notice = "\nCONFIRM FIRST\n"
    orch._round_preflight_gate = {
        "state": "approved",
        "answer": "yes",
        "request_id": "central-gate",
    }
    orch.executor.execute_node = AsyncMock(return_value={
        "success": True,
        "output_text": '{"steps": ["confirm", "edit"]}',
        "error": "",
    })

    result = await orch._invoke_agent_for_plan(
        agent_id="Agent-X",
        planner_prompt="plan this change",
        timeout=10,
    )
    assert result == '{"steps": ["confirm", "edit"]}'

    call = orch.executor.execute_node.call_args.kwargs
    assert call["agent_url"] == "http://127.0.0.1:48001"
    assert call["agent_role"] == "Agent-X"
    assert call["context"].startswith("plan this change")
    assert "CONFIRM FIRST" not in call["context"]
    assert "中央预检" in call["context"]
    assert "不得在计划阶段调用" in call["context"]
    assert "计划中不得加入" in call["context"]
    assert call["metadata"]["plan_critique_plan_only"] == "true"
    assert call["metadata"]["skip_plan_critique"] == "true"
    assert call["node_id"].startswith("plan-critique-Agent-X-")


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
    """Verify fix_strategy.json (from _shared_dir) and api_spec.json
    summaries are injected into regression_playbook before
    run_adversarial_loop."""
    from orchestration import container_orchestrator as co_mod

    # Stub fix_strategy.json + api_spec.json in tmp shared dir
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "fix_strategy.json").write_text(
        '{"repos": ['
        '{"name": "backend", "framework": "Express", "port": 8000},'
        '{"name": "frontend", "framework": "Vite", "port": 5173}'
        "]}",
        encoding="utf-8",
    )
    contracts_dir = shared / "contracts"
    contracts_dir.mkdir()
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

    captured: dict = {}
    async def fake_run_adversarial_loop(**kwargs):
        captured.update(kwargs)
        return None
    monkeypatch.setattr(
        "orchestration._plan_critique.run_adversarial_loop",
        fake_run_adversarial_loop,
    )

    orch = co_mod.ContainerOrchestrator.__new__(co_mod.ContainerOrchestrator)
    orch.config = {"llm_config": {"model": "qwen3.5-plus"}}
    orch._shared_dir = str(shared)
    inst = MagicMock()
    inst.url = "http://127.0.0.1:48001"
    orch._agent_instances = {"Agent-X": inst}
    orch.sse = None

    await co_mod._run_plan_critique_for_subtask(
        orchestrator_self=orch,
        agent_id="Agent-X",
        subtask={"task_id": "t1", "description": "do thing"},
        passed_reqs_snapshot=[],
        regression_playbook=["existing pattern"],
        agent_repo_path="/workspace/agent-X",
    )
    pb = captured.get("regression_playbook") or []
    assert "existing pattern" in pb
    assert any("[fix_strategy]" in p and "backend" in p and "Express" in p for p in pb), pb
    assert any("[contracts]" in p and "/api/v1/tasks" in p for p in pb), pb


@pytest.mark.asyncio
async def test_run_plan_critique_handles_missing_files_gracefully(monkeypatch, tmp_path):
    """Both fix_strategy.json and api_spec.json missing → no crash,
    no extra playbook entries."""
    from orchestration import container_orchestrator as co_mod
    monkeypatch.setattr(
        "orchestration.container_orchestrator._API_SPEC_PATH",
        str(tmp_path / "missing.json"),
    )
    captured: dict = {}
    async def fake_run_adversarial_loop(**kwargs):
        captured.update(kwargs)
        return None
    monkeypatch.setattr(
        "orchestration._plan_critique.run_adversarial_loop",
        fake_run_adversarial_loop,
    )
    orch = co_mod.ContainerOrchestrator.__new__(co_mod.ContainerOrchestrator)
    orch.config = {"llm_config": {"model": "qwen3.5-plus"}}
    orch._shared_dir = str(tmp_path / "missing_shared")  # also missing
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
    assert pb == []


@pytest.mark.asyncio
async def test_run_plan_critique_handles_malformed_paths(monkeypatch, tmp_path):
    """api_spec.json with paths as list (not dict), or repos with
    non-dict elements, must not crash."""
    from orchestration import container_orchestrator as co_mod
    shared = tmp_path / "shared"
    shared.mkdir()
    # Malformed: repos has non-dict element + paths is list not dict
    (shared / "fix_strategy.json").write_text(
        '{"repos": ['
        '{"name": "backend"},'
        '"not-a-dict",'
        'null'
        "]}",
        encoding="utf-8",
    )
    api_spec_path = shared / "api_spec.json"
    api_spec_path.write_text('{"paths": ["not", "a", "dict"]}', encoding="utf-8")
    monkeypatch.setattr(
        "orchestration.container_orchestrator._API_SPEC_PATH",
        str(api_spec_path),
    )
    captured: dict = {}
    async def fake_run_adversarial_loop(**kwargs):
        captured.update(kwargs)
        return None
    monkeypatch.setattr(
        "orchestration._plan_critique.run_adversarial_loop",
        fake_run_adversarial_loop,
    )
    orch = co_mod.ContainerOrchestrator.__new__(co_mod.ContainerOrchestrator)
    orch.config = {"llm_config": {"model": "qwen3.5-plus"}}
    orch._shared_dir = str(shared)
    inst = MagicMock()
    inst.url = "http://127.0.0.1:48001"
    orch._agent_instances = {"Agent-X": inst}
    orch.sse = None
    # Must not raise — defensive isinstance guards skip malformed
    await co_mod._run_plan_critique_for_subtask(
        orchestrator_self=orch,
        agent_id="Agent-X",
        subtask={"task_id": "t1", "description": "do thing"},
        passed_reqs_snapshot=[],
        regression_playbook=[],
        agent_repo_path="/workspace/agent-X",
    )
    pb = captured.get("regression_playbook") or []
    # repos has 1 valid dict ({name:backend}), so [fix_strategy] entry exists
    assert any("[fix_strategy]" in p and "backend" in p for p in pb), pb
    # paths is list not dict → contracts skipped silently
    assert not any("[contracts]" in p for p in pb), pb


# ── _await_plan_reply: sidecar 协议契约 ──────────────────────────────
# round 797 实测:旧代码 GET /taskboard/tasks/{id} 每次都拿到 405,
# 每个 plan-critique subtask 干等 timeout 秒,容器累计死锁 5h+。
# sidecar (agent_server/taskboard_routes.py) 暴露的是 GET /taskboard
# 整板 + PATCH /taskboard/tasks/{id},没有 GET 单任务。

@pytest.mark.asyncio
async def test_await_plan_reply_polls_full_board_not_single_task():
    """orchestrator 必须 GET /taskboard 整板再本地过滤,而不是
    GET /taskboard/tasks/{id} (该路径 sidecar 不存在,永远 405)。"""
    from unittest.mock import AsyncMock, MagicMock
    from orchestration.container_orchestrator import ContainerOrchestrator

    orch = ContainerOrchestrator.__new__(ContainerOrchestrator)
    inst = MagicMock()
    inst.url = "http://127.0.0.1:48001"
    orch._agent_instances = {"Agent-X": inst}

    requested_paths: list[str] = []

    async def fake_get(url, *args, **kwargs):
        requested_paths.append(url)
        resp = MagicMock()
        resp.status_code = 200
        resp.json = lambda: {
            "agent_id": "Agent-X",
            "agent_name": "x",
            "role": "r",
            "status": "ok",
            "current_task_id": None,
            "tasks": [
                {"task_id": "other-task", "status": "running"},
                {
                    "task_id": "plan-critique-Agent-X-1",
                    "status": "success",
                    "output": "plan prose body",
                },
            ],
            "completion_rate": 0.5,
        }
        return resp

    client = MagicMock()
    client.get = AsyncMock(side_effect=fake_get)
    orch.executor = MagicMock()
    orch.executor._get_http_client = AsyncMock(return_value=client)

    result = await orch._await_plan_reply(
        agent_id="Agent-X",
        task_id="plan-critique-Agent-X-1",
        timeout=2.0,
    )
    assert result == "plan prose body"
    # 必须只打 /taskboard,不能打 /taskboard/tasks/{id}
    assert all(
        p.endswith("/taskboard") for p in requested_paths
    ), requested_paths
    assert not any(
        "/taskboard/tasks/" in p for p in requested_paths
    ), requested_paths


@pytest.mark.asyncio
async def test_await_plan_reply_returns_empty_on_failed_status():
    from unittest.mock import AsyncMock, MagicMock
    from orchestration.container_orchestrator import ContainerOrchestrator

    orch = ContainerOrchestrator.__new__(ContainerOrchestrator)
    inst = MagicMock()
    inst.url = "http://127.0.0.1:48001"
    orch._agent_instances = {"Agent-X": inst}

    resp = MagicMock()
    resp.status_code = 200
    resp.json = lambda: {
        "agent_id": "Agent-X", "agent_name": "x", "role": "r",
        "status": "ok", "current_task_id": None,
        "tasks": [{"task_id": "t1", "status": "failed", "error": "boom"}],
        "completion_rate": 0.0,
    }
    client = MagicMock()
    client.get = AsyncMock(return_value=resp)
    orch.executor = MagicMock()
    orch.executor._get_http_client = AsyncMock(return_value=client)

    result = await orch._await_plan_reply(
        agent_id="Agent-X", task_id="t1", timeout=2.0,
    )
    assert result == ""


@pytest.mark.asyncio
async def test_await_plan_reply_times_out_when_task_never_appears():
    from unittest.mock import AsyncMock, MagicMock
    from orchestration.container_orchestrator import ContainerOrchestrator

    orch = ContainerOrchestrator.__new__(ContainerOrchestrator)
    inst = MagicMock()
    inst.url = "http://127.0.0.1:48001"
    orch._agent_instances = {"Agent-X": inst}

    resp = MagicMock()
    resp.status_code = 200
    resp.json = lambda: {
        "agent_id": "Agent-X", "agent_name": "x", "role": "r",
        "status": "ok", "current_task_id": None,
        "tasks": [], "completion_rate": 0.0,
    }
    client = MagicMock()
    client.get = AsyncMock(return_value=resp)
    orch.executor = MagicMock()
    orch.executor._get_http_client = AsyncMock(return_value=client)

    result = await orch._await_plan_reply(
        agent_id="Agent-X", task_id="never-appears", timeout=0.5,
    )
    assert result == ""
