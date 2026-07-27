"""Regression coverage for in-container planning launch config."""

from __future__ import annotations

import asyncio

import pytest


@pytest.mark.django_db(transaction=True)
def test_in_container_planning_forwards_round_requirement(monkeypatch):
    """The ECI orchestrator must receive the round's original requirement."""
    from api.models import Project
    from execution.models import ExecutionRound
    from orchestration import sse_bridge, tasks
    from orchestration.eci_launcher import AgentInstance
    from tenants.models import Tenant

    tenant = Tenant.objects.create(
        name="Round 13 config test",
        slug="round-13-config-test",
    )
    project = Project.objects.create(
        name="Round 13 project",
        tenant=tenant,
        llm_config={
            "api_key": "test-key",
            "base_url": "https://example.invalid",
            "model": "test-model",
        },
    )
    requirement = "修改首页公告；实施前必须先向我确认。"
    execution_round = ExecutionRound.objects.create(
        project=project,
        tenant=tenant,
        requirement_text=requirement,
        options={"in_container_planning": True},
    )
    captured = {}

    class _QuietSSEBridge:
        def __init__(
            self,
            execution_round_id: str,
            tenant_id: str,
            project_id: str | None = None,
        ) -> None:
            pass

        def on_progress(
            self,
            phase: str,
            *,
            current_agent: str = "",
            progress_percent: int = 0,
            completed_tasks: int = 0,
            total_tasks: int = 0,
            message: str = "",
        ) -> None:
            pass

    class _RelayTask:
        def delay(self, execution_round_id: str) -> None:
            pass

    class _Request:
        id = "round-13-test-task"

    class _CeleryTask:
        request = _Request()

    async def _capture_launch(
        config: dict,
        execution_round_id: str,
        tenant_id: str,
    ) -> AgentInstance:
        captured["config"] = config
        return AgentInstance(
            agent_id="orchestrator",
            role="orchestrator",
            container_group_id="eci-round-13-test",
        )

    monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
    monkeypatch.setenv("CLOUD_PROVIDER", "aliyun")
    monkeypatch.setattr(sse_bridge, "SSEBridge", _QuietSSEBridge)
    monkeypatch.setattr(tasks, "_get_acceptance_llm_config", lambda: {})
    monkeypatch.setattr(tasks, "_launch_orchestrator_eci", _capture_launch)
    monkeypatch.setattr(tasks, "relay_redis_centrifugo_task", _RelayTask())

    result = asyncio.run(
        tasks._execute_a2a_async(str(execution_round.id), _CeleryTask())
    )

    assert result["success"] is True
    assert captured["config"]["requirement"] == requirement


def test_graph_planning_keeps_original_round_requirement(monkeypatch):
    """Planning may derive an utterance but must not replace gate source text."""
    from hivecore_core.ones.intent import AssistantOrchestrator
    from orchestration import _coupling_estimator
    from orchestration.container_orchestrator import ContainerOrchestrator

    original_requirement = (
        "请把首页顶部公告条文案替换；实施前必须先向我确认，确认后再实施。"
    )
    parent_content = "修改首页顶部公告条文案"
    planning_inputs = []
    original_plan_strategy = AssistantOrchestrator.plan_strategy

    def _capture_planning_input(self, intent, acceptance):
        planning_inputs.append(intent.utterance)
        return original_plan_strategy(self, intent, acceptance)

    def _disable_dependency_llm():
        raise RuntimeError("dependency LLM disabled in behavior test")

    class _SSE:
        def set_agent_names(self, mapping: dict[str, str]) -> None:
            pass

    orchestrator = ContainerOrchestrator.__new__(ContainerOrchestrator)
    orchestrator.project_id = "project-round-13"
    orchestrator.requirement = original_requirement
    orchestrator.config = {"team_members": []}
    orchestrator.sse = _SSE()

    monkeypatch.setattr(
        AssistantOrchestrator,
        "plan_strategy",
        _capture_planning_input,
    )
    monkeypatch.setattr(
        _coupling_estimator,
        "_llm_client_and_model",
        _disable_dependency_llm,
    )

    graph_data, _agent_configs = orchestrator._build_graph_from_api_data(
        requirements_data=[{
            "id": 13,
            "type": "requirement",
            "content": parent_content,
            "delivery_standards": [{
                "content": "实施前必须先向我确认，确认后再实施",
            }],
        }],
        team_members=[{
            "agent": {
                "agent_no": "Agent-round13-frontend",
                "name": "前端工程师",
                "duty": "前端",
            },
        }],
        project_description="公告更新",
        artifact_type="web",
    )

    assert planning_inputs == [f"1. {parent_content}"]
    assert graph_data["nodes"][0]["requirement"]["notes"] == (
        f"{parent_content}\n\n"
        "Delivery standards: 实施前必须先向我确认，确认后再实施"
    )
    assert orchestrator.requirement == original_requirement
