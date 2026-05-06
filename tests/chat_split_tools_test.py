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


def test_run_parallel_chat_invokes_4_workers(monkeypatch):
    """4 worker(reply / requirement / blueprint / coupling)都应被调用."""
    from api.tasks import chat_tasks
    from api import chat_service as chat_service_mod

    # mock chat_service methods
    svc = chat_service_mod.AAChatService()
    svc._model = "qwen3.5-plus"
    svc._provider = "minimax"

    monkeypatch.setattr(svc, "_build_messages",
                        lambda *a, **kw: [
                            {"role": "system", "content": "FULL"},
                            {"role": "user", "content": "test"},
                        ])

    called = {}

    def _reply(*a, **kw):
        called["reply"] = True
        yield {"type": "token", "content": "hi"}

    def _reqs(system, msgs, conversation_id=None, on_req_event=None):
        called["requirement"] = True
        return {
            "requirement_operations": [],
            "decisions": {"generate_prototype": False},
        }

    def _blueprint(system, msgs):
        called["blueprint"] = True
        return {
            "project_name": "x", "artifact_type": "web",
            "deployment_topology": "static", "deliverables": [],
        }

    def _run_async_mock(coro):
        # Drain the coroutine so warning isn't issued; return mock dict
        try:
            coro.close()
        except Exception:
            pass
        called["coupling"] = True
        return {
            "tier": "S",
            "project_archetype": "spa_simple",
            "expected_convergence": "≥90%",
            "true_conflict_centrals": [],
            "reasoning": "ok",
            "split_recommendations": [],
        }

    async def _estimate_async(text):
        return None  # value ignored, _run_async_mock returns mock

    monkeypatch.setattr(svc, "reply_stream", _reply)
    monkeypatch.setattr(svc, "reqs_decisions_streaming", _reqs)
    monkeypatch.setattr(svc, "blueprint_streaming", _blueprint)
    monkeypatch.setattr("orchestration._coupling_estimator.estimate", _estimate_async)
    monkeypatch.setattr(chat_tasks, "_run_async_in_celery", _run_async_mock)

    # mock _post_parallel_chat 不实际写 DB
    monkeypatch.setattr(chat_tasks, "_post_parallel_chat", lambda **kw: None)

    class _Conv:
        id = 1
        completeness_assessment = None
        project = None
        project_id = None
        def save(self, **kw): pass

    class _Msg:
        id = 100

    pubs = []
    pub = lambda et, data: pubs.append((et, data))

    chat_tasks._run_parallel_chat(
        chat_service=svc,
        conversation=_Conv(),
        history=[],
        content="test message",
        attachments=None,
        aa_memory_context=None,
        existing_requirements=None,
        selected_elements=None,
        user_message=_Msg(),
        user_id="u1",
        tenant_id=None,
        pub=pub,
        channel="test",
        t_task_start=0.0,
        t_prepare_done=0.0,
    )

    assert called.get("reply"), "reply worker not called"
    assert called.get("requirement"), "requirement worker not called"
    assert called.get("blueprint"), "blueprint worker not called"
    assert called.get("coupling"), "coupling worker not called"


# Note: blueprint_failure fallback (when blueprint_result is empty) is covered by
# the simple `if blueprint_result.get(k) is not None: ...` guard in
# _post_parallel_chat. We don't add a separate test because mocking Django ORM
# (Message.objects.create / DBAAMemoryStore) without django.setup() proved
# disproportionately complex for the value gained — the guard is too simple to
# realistically break.
def test_post_parallel_chat_req_error_publishes_error_done(monkeypatch):
    from api.tasks import chat_tasks

    pubs = []
    pub = lambda et, data: pubs.append((et, data))

    class _Conv:
        id = 1
        completeness_assessment = None
        project = None
        project_id = None
        def save(self, **kw): pass

    class _Msg:
        id = 100

    chat_tasks._post_parallel_chat(
        conversation=_Conv(),
        req_result={},
        blueprint_result={},
        coupling_result={},
        req_error=RuntimeError("plus failed"),
        reply_content="",
        user_message=_Msg(),
        user_id="u1",
        tenant_id=None,
        content="test",
        pub=pub,
        channel="test",
        t_task_start=0.0,
        t_prepare_done=0.0,
        t_parallel_done=0.0,
    )

    done_events = [d for et, d in pubs if et == "done"]
    assert len(done_events) == 1, "should publish exactly one done event"
    assert "error" in done_events[0], "done should carry error field"


def test_requirement_generate_streaming_is_removed():
    from api.chat_service import AAChatService

    assert not hasattr(AAChatService, "requirement_generate_streaming"), \
        "requirement_generate_streaming should be removed in this version"
