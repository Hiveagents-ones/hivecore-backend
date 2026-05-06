# -*- coding: utf-8 -*-
"""Unit tests for chat_service split tools (Plan B + Plan 1)."""
import pytest


def test_save_reqs_and_decisions_tool_exists_and_has_required_fields():
    from api.chat_service import SAVE_REQS_AND_DECISIONS_TOOL

    assert SAVE_REQS_AND_DECISIONS_TOOL["name"] == "save_requirements_and_decisions"
    schema = SAVE_REQS_AND_DECISIONS_TOOL["input_schema"]
    assert set(schema["required"]) == {"requirement_operations", "decisions"}
    # 字段定义复用自 FEATURE_DECISIONS_TOOL
    assert "requirement_operations" in schema["properties"]
    assert "decisions" in schema["properties"]


def test_infer_blueprint_tool_exists_and_has_required_fields():
    from api.chat_service import INFER_BLUEPRINT_TOOL

    assert INFER_BLUEPRINT_TOOL["name"] == "infer_blueprint"
    schema = INFER_BLUEPRINT_TOOL["input_schema"]
    assert set(schema["required"]) == {
        "project_name", "artifact_type",
        "deployment_topology", "deliverables",
    }
    assert "project_name" in schema["properties"]
    assert "artifact_type" in schema["properties"]
    assert "deployment_topology" in schema["properties"]
    assert "deliverables" in schema["properties"]


def test_requirement_rule_and_blueprint_rule_class_attributes():
    from api.chat_service import AAChatService

    assert hasattr(AAChatService, "REQUIREMENT_RULE")
    assert hasattr(AAChatService, "BLUEPRINT_RULE")
    assert "save_requirements_and_decisions" in AAChatService.REQUIREMENT_RULE
    assert "infer_blueprint" in AAChatService.BLUEPRINT_RULE


from types import SimpleNamespace
from unittest.mock import MagicMock, patch


def _mock_anthropic_stream_response(tool_input: dict, tool_id: str = "tu1"):
    """Build a fake Anthropic streaming response with single tool_use block."""
    final_msg = SimpleNamespace(
        content=[SimpleNamespace(
            type="tool_use",
            id=tool_id,
            name="save_requirements_and_decisions",
            input=tool_input,
        )],
        usage=SimpleNamespace(input_tokens=500, output_tokens=300),
    )

    class _FakeStream:
        def __enter__(self_):
            return self_

        def __exit__(self_, *a):
            pass

        def __iter__(self_):
            import json as _json
            yield SimpleNamespace(
                type="content_block_start",
                content_block=SimpleNamespace(
                    type="tool_use", id=tool_id,
                    name="save_requirements_and_decisions",
                ),
            )
            yield SimpleNamespace(
                type="content_block_delta",
                delta=SimpleNamespace(
                    partial_json=_json.dumps(tool_input, ensure_ascii=False),
                ),
            )

        def get_final_message(self_):
            return final_msg

    return _FakeStream()


@pytest.fixture(autouse=True)
def _agent_llm_env(monkeypatch):
    monkeypatch.setenv("AGENT_LLM_PROVIDER", "minimax")
    monkeypatch.setenv("AGENT_LLM_API_KEY", "test-key")
    monkeypatch.setenv("AGENT_LLM_BASE_URL", "https://example.test/anthropic")
    monkeypatch.setenv("AGENT_LLM_MODEL", "qwen3.5-plus")


def test_reqs_decisions_streaming_returns_only_reqs_and_decisions():
    from api.chat_service import AAChatService

    fake_input = {
        "requirement_operations": [
            {"action": "create", "content": "需求1",
             "type": "requirement",
             "delivery_standards": ["验收 A"]},
        ],
        "decisions": {"generate_prototype": False},
    }
    fake_client = MagicMock()
    fake_client.messages.stream.return_value = _mock_anthropic_stream_response(
        fake_input,
    )

    svc = AAChatService()
    with patch.object(svc, "_get_llm",
                      return_value=(fake_client, "minimax")):
        svc._model = "qwen3.5-plus"
        svc._provider = "minimax"
        result = svc.reqs_decisions_streaming(
            "system msg",
            [{"role": "user", "content": "想做 todo app"}],
        )

    assert result["requirement_operations"] == fake_input["requirement_operations"]
    assert result["decisions"] == fake_input["decisions"]
    # 不再含 metadata / completeness / deliverables
    assert "completeness_assessment" not in result
    assert "project_name" not in result
    assert "deliverables" not in result


def test_blueprint_streaming_returns_metadata_and_deliverables():
    from api.chat_service import AAChatService

    fake_input = {
        "project_name": "待办管家",
        "artifact_type": "web",
        "deployment_topology": "static",
        "deliverables": [
            {"name": "index.html", "format": "html",
             "description": "任务列表入口"},
        ],
    }
    fake_resp = SimpleNamespace(
        content=[SimpleNamespace(
            type="tool_use",
            id="tu_blueprint",
            name="infer_blueprint",
            input=fake_input,
        )],
        usage=SimpleNamespace(input_tokens=400, output_tokens=200),
    )
    fake_client = MagicMock()
    fake_client.messages.create.return_value = fake_resp

    svc = AAChatService()
    with patch.object(svc, "_get_llm",
                      return_value=(fake_client, "minimax")):
        svc._model = "qwen3.5-plus"
        svc._provider = "minimax"
        result = svc.blueprint_streaming(
            "system msg",
            [{"role": "user", "content": "想做 todo app"}],
        )

    assert result["project_name"] == "待办管家"
    assert result["artifact_type"] == "web"
    assert result["deployment_topology"] == "static"
    assert len(result["deliverables"]) == 1
    # 不含 reqs / decisions
    assert "requirement_operations" not in result
    assert "decisions" not in result
