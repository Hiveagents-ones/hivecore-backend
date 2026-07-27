"""Response-contract regression tests for container TeamSelector wiring."""

from __future__ import annotations

import json

from anthropic.types import Message, TextBlock, ToolUseBlock, Usage

from hivecore_core.aa import (
    AgentCapabilities,
    AgentProfile,
    CollaborationMode,
    Requirement,
    StaticScore,
    TeamSelector,
)


def _candidate(agent_id: str, name: str, tags: set[str]) -> AgentProfile:
    return AgentProfile(
        agent_id=agent_id,
        name=name,
        static_score=StaticScore(),
        capabilities=AgentCapabilities(tags=tags),
        s_base=0.8,
    )


def _team_json() -> str:
    return json.dumps(
        {
            "complexity": "high",
            "needs_collaboration": True,
            "required_agents": [
                {
                    "agent_id": "frontend-agent",
                    "role": "frontend_dev",
                    "reason": "Own the browser UI",
                },
                {
                    "agent_id": "backend-agent",
                    "role": "backend_dev",
                    "reason": "Own the API",
                },
            ],
            "optional_agents": [],
            "collaboration_mode": "parallel",
            "reasoning": "The UI and API can be implemented in parallel.",
            "new_agent_specs": [],
        }
    )


def _anthropic_message(*blocks: TextBlock | ToolUseBlock) -> Message:
    return Message(
        id="msg-team-selector-test",
        content=list(blocks),
        model="qwen3.5-plus",
        role="assistant",
        stop_reason=(
            "tool_use"
            if any(block.type == "tool_use" for block in blocks)
            else "end_turn"
        ),
        stop_sequence=None,
        type="message",
        usage=Usage(input_tokens=10, output_tokens=10),
    )


def test_text_only_model_response_keeps_two_agent_collaboration():
    """A model adapter exposing JSON via ``.text`` must not fall back."""

    class _TextOnlyResponse:
        def __init__(self, text: str) -> None:
            self.text = text

    def _model(messages: list, **kwargs) -> _TextOnlyResponse:
        return _TextOnlyResponse(_team_json())

    selector = TeamSelector(model=_model)
    selection = selector.select_team(
        requirement_id="req-contract",
        requirement=Requirement(
            tags={"frontend", "backend"},
            notes="Build a browser UI backed by an API.",
        ),
        candidates=[
            _candidate("frontend-agent", "Frontend", {"frontend"}),
            _candidate("backend-agent", "Backend", {"backend"}),
        ],
    )

    assert selection.agent_ids == ["frontend-agent", "backend-agent"]
    assert selection.collaboration_mode is CollaborationMode.PARALLEL
    assert selection.llm_analysis is not None


def test_container_adapter_round_trips_anthropic_tool_use(monkeypatch):
    """Anthropic tool_use must survive extraction and the next request."""
    from orchestration import _coupling_estimator
    from orchestration.container_orchestrator import ContainerOrchestrator

    class _FakeMessages:
        def __init__(self) -> None:
            self.calls: list[dict] = []

        def create(
            self,
            *,
            model: str,
            max_tokens: int,
            messages: list[dict],
            system: str | None,
            tools: list[dict] | None = None,
        ) -> Message:
            call = {
                "model": model,
                "max_tokens": max_tokens,
                "messages": messages,
                "system": system,
            }
            if tools is not None:
                call["tools"] = tools
            self.calls.append(call)

            tool_round = sum("tools" in item for item in self.calls)
            if tools is not None and tool_round == 1:
                return _anthropic_message(
                    TextBlock(type="text", text="I will search the registry."),
                    ToolUseBlock(
                        type="tool_use",
                        id="toolu-team-selector-1",
                        name="search_agents",
                        input={"keyword": "frontend"},
                    ),
                )
            if tools is not None:
                return _anthropic_message(
                    TextBlock(type="text", text=_team_json()),
                )
            return _anthropic_message(
                TextBlock(type="text", text='{"edges": []}'),
            )

    class _FakeClient:
        def __init__(self) -> None:
            self.messages = _FakeMessages()

    fake_client = _FakeClient()
    monkeypatch.setattr(
        _coupling_estimator,
        "_llm_client_and_model",
        lambda: (fake_client, "qwen3.5-plus"),
    )

    class _SSE:
        def set_agent_names(self, mapping: dict[str, str]) -> None:
            pass

    orchestrator = ContainerOrchestrator.__new__(ContainerOrchestrator)
    orchestrator.project_id = "team-selector-contract"
    orchestrator.requirement = ""
    orchestrator.config = {"team_members": []}
    orchestrator.sse = _SSE()

    graph_data, _agent_configs = orchestrator._build_graph_from_api_data(
        requirements_data=[
            {
                "id": "contract",
                "type": "requirement",
                "content": "Build a browser UI backed by an API.",
                "delivery_standards": [],
            }
        ],
        team_members=[
            {
                "agent": {
                    "agent_no": "frontend-agent",
                    "name": "前端工程师",
                    "duty": "frontend,React,CSS",
                }
            },
            {
                "agent": {
                    "agent_no": "backend-agent",
                    "name": "后端工程师",
                    "duty": "backend,API,database",
                }
            },
        ],
        project_description="Two-service application",
        artifact_type="code",
    )

    requirement_node = next(
        node for node in graph_data["nodes"]
        if node["node_id"] == "req-contract"
    )
    assert requirement_node["assigned_agent_ids"] == [
        "frontend-agent",
        "backend-agent",
    ]
    assert requirement_node["metadata"]["collaboration_mode"] == "parallel"

    tool_calls = [
        call for call in fake_client.messages.calls if "tools" in call
    ]
    assert len(tool_calls) == 2
    assert tool_calls[0]["tools"][0] == {
        "name": "search_agents",
        "description": (
            "搜索已注册的 Agent。"
            "支持模糊匹配 agent_id、名称、技能、"
            "领域、标签。"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "keyword": {
                    "type": "string",
                    "description": (
                        "搜索关键词，如 "
                        "'blockchain'、'后端'、'python'"
                    ),
                }
            },
            "required": ["keyword"],
        },
    }
    assert tool_calls[1]["messages"][-2] == {
        "role": "assistant",
        "content": [
            {"type": "text", "text": "I will search the registry."},
            {
                "type": "tool_use",
                "id": "toolu-team-selector-1",
                "name": "search_agents",
                "input": {"keyword": "frontend"},
            },
        ],
    }
    tool_result_message = tool_calls[1]["messages"][-1]
    assert tool_result_message["role"] == "user"
    assert len(tool_result_message["content"]) == 1
    assert tool_result_message["content"][0]["type"] == "tool_result"
    assert tool_result_message["content"][0]["tool_use_id"] == (
        "toolu-team-selector-1"
    )
    assert isinstance(tool_result_message["content"][0]["content"], str)
