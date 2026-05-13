# chat-stream 4 路并行 + Reply Cache 复用 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把 chat-stream 后端的"plus 全字段一次输出"拆成 3 路并行 LLM 调用(`_requirement_worker` / `_blueprint_worker` / `_coupling_worker`),并把 `_reply_worker` 的 system prompt 切换到 FULL system_message 复用 DashScope server-side cache;预期 TTFT 9-44s → 4-8s,T3(需求确认按钮亮)30-90s → 17-37s。

**Architecture:** 4 worker(reply / requirement / blueprint / coupling)并行跑在 ThreadPoolExecutor 里,各自 publish 自己负责的 Centrifugo 事件,`_post_parallel_chat` merge 结果再发 `done`。`reqs_decisions_streaming` 复用现有 design query agentic loop(给 modify 场景用);`blueprint_streaming` 单次调用无 loop;`_coupling_worker` 直接调 `orchestration._coupling_estimator.estimate_sync()`(estimator prompt 加 STEP 5 让 B/C 等级填解耦建议)。`requirement_generate_streaming` 在切换调用方后无引用,删除。

**Tech Stack:** Django + Celery / Anthropic SDK(对接 DashScope `https://dashscope.aliyuncs.com/apps/anthropic`) / qwen3.5-plus + qwen3.5-flash / Centrifugo(SSE relay)/ pytest + unittest.mock

**Spec:** `docs/superpowers/specs/2026-05-06-chat-stream-4way-split-design.md`

---

## File Structure

### Modify

- `backend/api/chat_service.py`
  - Insert: 新 tool schema `SAVE_REQS_AND_DECISIONS_TOOL` / `INFER_BLUEPRINT_TOOL`(在 `FEATURE_DECISIONS_TOOL` 之后,line 309 附近)
  - Insert: 新类属性 `REQUIREMENT_RULE` / `BLUEPRINT_RULE`(在 `REPLY_SYSTEM_PROMPT` 之后,line 666 附近)
  - Insert: 新方法 `reqs_decisions_streaming` / `blueprint_streaming`(在 `requirement_generate_streaming` 之前,line 2599 附近)
  - Delete: `requirement_generate_streaming`(line 2599-2823 之后,Task 7 在所有调用切换完之后做)

- `backend/api/tasks/chat_tasks.py`
  - Modify: `_run_parallel_chat` 函数体(line 195-313)— reply_system 拼接 + worker 数 2→4 + 三个新 worker
  - Modify: `_post_parallel_chat` 函数(line 354)— merge a1+blueprint+coupling 结果 + req_error 早期 return

- `backend/orchestration/_coupling_estimator.py`
  - Modify: `_PROMPT` 字符串(line 37-139)— 在 STEP 4 后追加 STEP 5(解耦引导)

### Create

- `backend/tests/chat_split_tools_test.py` — 单元测试 `reqs_decisions_streaming` / `blueprint_streaming`(Task 2 / Task 3 创建)

### Modify(测试)

- `backend/tests/coupling_estimator_test.py` — 加 `split_recommendations` B/C 测试(Task 6)

### 不动(向后兼容)

- `backend/api/chat_service.py:FEATURE_DECISIONS_TOOL`(line 173-309)— 其他路径仍用
- `backend/api/chat_service.py:REPLY_SYSTEM_PROMPT`(line 652-666)— `_reply_worker` 拼接末尾
- `backend/api/chat_service.py:_ReqStreamParser` / `_DESIGN_QUERY_TOOLS` / `_execute_design_query_tool` / `_repair_json` — 新方法复用
- `backend/api/views.py:820`(`chat_sync` 调用)— 不动
- `backend/tests/test_parallel_chat.py`(stress test)— 本期保持不调,后续按需更新

---

### Task 1: 新增 2 个 tool schema + 2 个 system rule

**Files:**
- Modify: `backend/api/chat_service.py`(insert 在 line 309 / line 666 附近)

- [ ] **Step 1: 写 fail test — tool schema 存在性**

创建 `backend/tests/chat_split_tools_test.py`,内容:

```python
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


def test_requirement_rule_and_blueprint_rule_class_attributes():
    from api.chat_service import AAChatService

    assert hasattr(AAChatService, "REQUIREMENT_RULE")
    assert hasattr(AAChatService, "BLUEPRINT_RULE")
    assert "save_requirements_and_decisions" in AAChatService.REQUIREMENT_RULE
    assert "infer_blueprint" in AAChatService.BLUEPRINT_RULE
```

- [ ] **Step 2: 跑 test 验证 fail**

```bash
cd /Users/prayer/yiju/backend && python -m pytest tests/chat_split_tools_test.py -v 2>&1 | tail -15
```

Expected: 3 个测试全 FAIL,报 `ImportError: cannot import name 'SAVE_REQS_AND_DECISIONS_TOOL'` 或类似。

- [ ] **Step 3: 添加 SAVE_REQS_AND_DECISIONS_TOOL 和 INFER_BLUEPRINT_TOOL**

打开 `backend/api/chat_service.py`,在 `FEATURE_DECISIONS_TOOL` 定义结束的 `}` 之后(约 line 309)、`# OpenAI function calling 格式` 注释之前,插入:

```python
# =============================================================================
# Split tools: Plan B (4-way parallel chat-stream)
# =============================================================================
SAVE_REQS_AND_DECISIONS_TOOL = {
    "name": "save_requirements_and_decisions",
    "description": "拆解用户需求为可独立验收项 + 决定是否触发原型生成。",
    "input_schema": {
        "type": "object",
        "properties": {
            "requirement_operations":
                FEATURE_DECISIONS_TOOL["input_schema"]["properties"]["requirement_operations"],
            "decisions":
                FEATURE_DECISIONS_TOOL["input_schema"]["properties"]["decisions"],
        },
        "required": ["requirement_operations", "decisions"],
    },
}

INFER_BLUEPRINT_TOOL = {
    "name": "infer_blueprint",
    "description": "推断项目蓝图:类型 + 部署拓扑 + 文件清单。",
    "input_schema": {
        "type": "object",
        "properties": {
            "project_name":
                FEATURE_DECISIONS_TOOL["input_schema"]["properties"]["project_name"],
            "artifact_type":
                FEATURE_DECISIONS_TOOL["input_schema"]["properties"]["artifact_type"],
            "deployment_topology":
                FEATURE_DECISIONS_TOOL["input_schema"]["properties"]["deployment_topology"],
            "deliverables":
                FEATURE_DECISIONS_TOOL["input_schema"]["properties"]["deliverables"],
        },
        "required": ["project_name", "artifact_type",
                     "deployment_topology", "deliverables"],
    },
}
```

- [ ] **Step 4: 添加 REQUIREMENT_RULE 和 BLUEPRINT_RULE 到 AAChatService**

继续在 `chat_service.py` 找到 `class AAChatService`(line 648),在 `REPLY_SYSTEM_PROMPT = """..."""` 结束后(line 666)、`SYSTEM_PROMPT = """..."""` 之前,插入:

```python
    # ── Split worker prompts (Plan B) ─────────────────────────────
    REQUIREMENT_RULE = """## 你的职责

仅负责 (1) 把对话拆解为可独立验收的需求 (2) 决定是否触发原型生成。

直接调用 save_requirements_and_decisions 工具,不要输出文字。

每个需求必须有可验证的 delivery_standards;
不要把 AA 工作步骤当成需求。"""

    BLUEPRINT_RULE = """## 你的职责

仅负责推断项目蓝图:项目名 + artifact_type + deployment_topology + deliverables。

直接调用 infer_blueprint 工具,不要输出文字。

deliverables 数量与项目复杂度匹配,每个含 name(文件名)/format/description(10-30字)。"""

```

- [ ] **Step 5: 跑 test 验证 pass**

```bash
cd /Users/prayer/yiju/backend && python -m pytest tests/chat_split_tools_test.py -v 2>&1 | tail -15
```

Expected: 3 个测试全 PASS。

- [ ] **Step 6: Commit**

```bash
cd /Users/prayer/yiju/backend && git add api/chat_service.py tests/chat_split_tools_test.py && \
  git commit -m "feat(chat): add split tool schemas + system rules for 4-way parallel"
```

---

### Task 2: 实现 `reqs_decisions_streaming` 方法

**Files:**
- Modify: `backend/api/chat_service.py`(insert 新方法在 line 2599 `requirement_generate_streaming` 之前)
- Modify: `backend/tests/chat_split_tools_test.py`

- [ ] **Step 1: 写 fail test — `reqs_decisions_streaming` 输出 reqs + decisions**

在 `tests/chat_split_tools_test.py` 末尾追加:

```python
import os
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
```

- [ ] **Step 2: 跑 test 验证 fail**

```bash
cd /Users/prayer/yiju/backend && python -m pytest tests/chat_split_tools_test.py::test_reqs_decisions_streaming_returns_only_reqs_and_decisions -v 2>&1 | tail -15
```

Expected: FAIL `AttributeError: 'AAChatService' object has no attribute 'reqs_decisions_streaming'`

- [ ] **Step 3: 在 chat_service.py 加 `reqs_decisions_streaming` 方法**

在 `class AAChatService` 内,`requirement_generate_streaming` 方法定义之前(line 2599 附近)插入:

```python
    def reqs_decisions_streaming(
        self,
        system_message: str,
        api_messages: list[dict],
        conversation_id: int | None = None,
        on_req_event: Any | None = None,
    ) -> dict:
        """需求拆解 + 原型决策 路 (Plan B 主路).

        与 :meth:`requirement_generate_streaming` 相比只输出 2 个字段
        (requirement_operations + decisions),不输出 completeness /
        metadata / deliverables。保留 design query agentic loop
        (_MAX_LOOPS=6)给 modify 场景用。

        Args:
            system_message (`str`): 完整 system prompt(由 caller 拼接 REQUIREMENT_RULE)。
            api_messages (`list[dict]`): user/assistant 消息历史。
            conversation_id (`int | None`, optional): 用于 design query tool。
            on_req_event: ``callback(event_type, data)`` 流式推送回调。

        Returns:
            `dict`: {
                'requirement_operations': [...],
                'decisions': {...},
                'tool_use_id': str,
                'tool_use_input': dict,
            } 或 {'error': '...'} on failure.
        """
        import json
        client, provider = self._get_llm()
        if client is None:
            return {"requirement_operations": [], "error": "LLM not configured"}

        if provider not in ('zhipu-anthropic', 'minimax', 'anthropic', 'siliconflow'):
            # 非 Anthropic 兼容 provider:走非流式 fallback
            # (与 requirement_generate_streaming 一致)
            return self.requirement_generate(
                system_message, api_messages, conversation_id,
            )

        req_system = system_message + (
            "\n\n## 重要:直接调用工具\n"
            "不需要输出任何文字,直接调用 save_requirements_and_decisions 工具即可。"
        )

        all_tools = [SAVE_REQS_AND_DECISIONS_TOOL] + list(_DESIGN_QUERY_TOOLS)
        _MAX_LOOPS = 6
        loop_messages = list(api_messages)

        for loop_idx in range(_MAX_LOOPS):
            tool_name = None
            tool_id = None
            accumulated_json = ""
            parser = _ReqStreamParser()
            try:
                with client.messages.stream(
                    model=self._model,
                    system=req_system,
                    messages=loop_messages,
                    max_tokens=4096,
                    tools=all_tools,
                    tool_choice=self._get_tool_choice({"type": "any"}),
                ) as stream:
                    for event in stream:
                        if event.type == "content_block_start":
                            block = event.content_block
                            if block.type == "tool_use":
                                tool_name = block.name
                                tool_id = block.id
                                accumulated_json = ""
                        elif event.type == "content_block_delta":
                            delta = event.delta
                            if (
                                hasattr(delta, 'partial_json')
                                and delta.partial_json is not None
                            ):
                                chunk = delta.partial_json
                                accumulated_json += chunk
                                if (
                                    tool_name == "save_requirements_and_decisions"
                                    and on_req_event
                                ):
                                    for evt_type, evt_data in parser.feed(chunk):
                                        try:
                                            on_req_event(evt_type, evt_data)
                                        except Exception:
                                            pass
                    try:
                        final_msg = stream.get_final_message()
                    except Exception:
                        final_msg = None

                if tool_name == "save_requirements_and_decisions":
                    if accumulated_json:
                        try:
                            tool_input = json.loads(accumulated_json)
                        except (json.JSONDecodeError, ValueError):
                            tool_input = _repair_json(accumulated_json)
                    else:
                        tool_input = {}

                    if (
                        isinstance(tool_input, dict)
                        and 'raw_arguments' in tool_input
                        and 'requirement_operations' not in tool_input
                    ):
                        tool_input = _repair_json(tool_input['raw_arguments'])

                    reqs = tool_input.get("requirement_operations", [])
                    if not isinstance(reqs, list):
                        if isinstance(reqs, str):
                            try:
                                parsed = json.loads(reqs)
                                reqs = parsed if isinstance(parsed, list) else []
                            except (json.JSONDecodeError, ValueError):
                                reqs = []
                        else:
                            reqs = []

                    # post-hoc emit fallback (parser 没出事件时)
                    if on_req_event and reqs and parser._req_idx == 0:
                        for idx, req in enumerate(reqs):
                            is_imp = bool(req.get("is_implicit"))
                            try:
                                on_req_event('requirement_start',
                                             {'index': idx, 'is_implicit': is_imp})
                                on_req_event('requirement_token',
                                             {'content': json.dumps(
                                                 req, ensure_ascii=False),
                                              'index': idx})
                                on_req_event('requirement_end',
                                             {'index': idx, 'is_implicit': is_imp})
                            except Exception:
                                pass

                    return {
                        "requirement_operations": reqs,
                        "decisions": tool_input.get("decisions", {}),
                        "tool_use_id": tool_id,
                        "tool_use_input": tool_input,
                    }

                elif tool_name in _DESIGN_QUERY_TOOL_NAMES:
                    try:
                        tool_input = json.loads(accumulated_json) if accumulated_json else {}
                    except (json.JSONDecodeError, ValueError):
                        tool_input = {}
                    result_text = self._execute_design_query_tool(
                        tool_name, tool_input, conversation_id,
                    )
                    loop_messages.append({
                        "role": "assistant",
                        "content": (
                            final_msg.content if final_msg
                            else [{"type": "tool_use", "id": tool_id,
                                   "name": tool_name, "input": tool_input}]
                        ),
                    })
                    loop_messages.append({
                        "role": "user",
                        "content": [{"type": "tool_result",
                                     "tool_use_id": tool_id,
                                     "content": result_text}],
                    })
                    continue

                else:
                    logger.warning(
                        "[reqs_decisions_streaming] No tool call in round %d",
                        loop_idx + 1,
                    )
                    continue

            except Exception as e:
                logger.error(
                    "[reqs_decisions_streaming] Error in loop %d: %s",
                    loop_idx + 1, e,
                )
                break

        logger.error("[reqs_decisions_streaming] Failed after %d loops", _MAX_LOOPS)
        return {"requirement_operations": [], "error": "Failed to generate"}
```

- [ ] **Step 4: 跑 test 验证 pass**

```bash
cd /Users/prayer/yiju/backend && python -m pytest tests/chat_split_tools_test.py -v 2>&1 | tail -15
```

Expected: 4 个测试全 PASS。

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/backend && git add api/chat_service.py tests/chat_split_tools_test.py && \
  git commit -m "feat(chat): add reqs_decisions_streaming for Plan B main path"
```

---

### Task 3: 实现 `blueprint_streaming` 方法

**Files:**
- Modify: `backend/api/chat_service.py`(insert 新方法,在 `reqs_decisions_streaming` 之后)
- Modify: `backend/tests/chat_split_tools_test.py`

- [ ] **Step 1: 写 fail test — `blueprint_streaming` 输出 4 字段**

在 `tests/chat_split_tools_test.py` 末尾追加:

```python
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
```

- [ ] **Step 2: 跑 test 验证 fail**

```bash
cd /Users/prayer/yiju/backend && python -m pytest tests/chat_split_tools_test.py::test_blueprint_streaming_returns_metadata_and_deliverables -v 2>&1 | tail -10
```

Expected: FAIL `AttributeError: 'AAChatService' object has no attribute 'blueprint_streaming'`

- [ ] **Step 3: 加 `blueprint_streaming` 方法**

在 `chat_service.py` 的 `reqs_decisions_streaming` 方法之后插入:

```python
    def blueprint_streaming(
        self,
        system_message: str,
        api_messages: list[dict],
    ) -> dict:
        """项目蓝图 路 (Plan B 副路).

        单次 LLM 调用,无 design query agentic loop,无流式增量推送。
        输出 4 个项目级字段。

        Args:
            system_message (`str`): 完整 system prompt(caller 拼接 BLUEPRINT_RULE)。
            api_messages (`list[dict]`): 对话历史。

        Returns:
            `dict`: {
                'project_name': str,
                'artifact_type': str,
                'deployment_topology': str,
                'deliverables': [...],
            } 或 {} on failure.
        """
        import json
        client, provider = self._get_llm()
        if client is None:
            return {}

        if provider not in ('zhipu-anthropic', 'minimax', 'anthropic', 'siliconflow'):
            return {}

        bp_system = system_message + (
            "\n\n## 重要:直接调用工具\n"
            "不需要输出任何文字,直接调用 infer_blueprint 工具即可。"
        )

        try:
            create_kwargs = dict(
                model=self._model,
                system=bp_system,
                messages=api_messages,
                max_tokens=2048,
                tools=[INFER_BLUEPRINT_TOOL],
                tool_choice=self._get_tool_choice({"type": "any"}),
            )
            if self._supports_thinking_param():
                create_kwargs["thinking"] = {"type": "disabled"}
            resp = client.messages.create(**create_kwargs)
        except Exception as e:
            logger.error("[blueprint_streaming] LLM call failed: %s", e)
            return {}

        for block in resp.content:
            if getattr(block, "type", "") == "tool_use" and block.name == "infer_blueprint":
                tool_input = block.input or {}
                return {
                    "project_name": tool_input.get("project_name"),
                    "artifact_type": tool_input.get("artifact_type"),
                    "deployment_topology": tool_input.get("deployment_topology"),
                    "deliverables": tool_input.get("deliverables", []),
                    "tool_use_id": block.id,
                }

        logger.warning("[blueprint_streaming] No infer_blueprint tool_use in response")
        return {}
```

- [ ] **Step 4: 跑 test 验证 pass**

```bash
cd /Users/prayer/yiju/backend && python -m pytest tests/chat_split_tools_test.py -v 2>&1 | tail -10
```

Expected: 5 个测试全 PASS。

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/backend && git add api/chat_service.py tests/chat_split_tools_test.py && \
  git commit -m "feat(chat): add blueprint_streaming for Plan B blueprint path"
```

---

### Task 4: 改 `chat_tasks._run_parallel_chat` 使用 4 路 worker

**Files:**
- Modify: `backend/api/tasks/chat_tasks.py`(改 `_run_parallel_chat` line 195-313)

- [ ] **Step 1: 写 fail test — 4 worker 都被调用**

在 `tests/chat_split_tools_test.py` 末尾追加:

```python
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

    def _est(text):
        called["coupling"] = True
        return {
            "tier": "S",
            "project_archetype": "spa_simple",
            "expected_convergence": "≥90%",
            "true_conflict_centrals": [],
            "reasoning": "ok",
            "split_recommendations": [],
        }

    monkeypatch.setattr(svc, "reply_stream", _reply)
    monkeypatch.setattr(svc, "reqs_decisions_streaming", _reqs)
    monkeypatch.setattr(svc, "blueprint_streaming", _blueprint)
    monkeypatch.setattr("orchestration._coupling_estimator.estimate_sync", _est)
    monkeypatch.setattr(chat_service_mod, "get_chat_service", lambda: svc)

    # mock conversation 和 user_message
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

    # 调 _run_parallel_chat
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
```

注:实际测试可能需要进一步 mock(_post_parallel_chat 内部 DB 操作)— 把 `_post_parallel_chat` 也 monkey-patch 成 noop:

```python
    monkeypatch.setattr(chat_tasks, "_post_parallel_chat",
                        lambda **kw: None)
```

(在 `chat_tasks._run_parallel_chat` 调用前加)

- [ ] **Step 2: 跑 test 验证 fail**

```bash
cd /Users/prayer/yiju/backend && python -m pytest tests/chat_split_tools_test.py::test_run_parallel_chat_invokes_4_workers -v 2>&1 | tail -15
```

Expected: FAIL,可能因为 `reqs_decisions_streaming / blueprint_streaming / estimate_sync` 还没被 worker 调用(_run_parallel_chat 现在只调 `requirement_generate_streaming`)。

- [ ] **Step 3: 改 `_run_parallel_chat`**

打开 `backend/api/tasks/chat_tasks.py`,定位 `_run_parallel_chat` 函数(line 195)。

(a)**改 reply_system 拼接**(替换 line 240-252):

```python
    # ── reply_system: 复用 system_message 共享 DashScope server-side cache ──
    # (Plan 1) 取消 mem_marker 截取逻辑;直接拼 FULL system_message + REPLY 后缀
    reply_system = (
        system_message
        + "\n\n## 回复风格补充\n"
        + chat_service.REPLY_SYSTEM_PROMPT
    )
```

(b)**新增/替换 worker 函数定义**(替换 line 254-299 的 `req_result / req_error / _reply_worker / _requirement_worker` 块):

```python
    # ── Shared state for 4 workers ────────────────────────────────
    reply_content = ""
    reply_error = None
    reply_content_parts = []

    req_result: dict = {}
    req_error: Exception | None = None

    blueprint_result: dict = {}
    blueprint_error: Exception | None = None

    coupling_result: dict = {}
    coupling_error: Exception | None = None

    def _reply_worker():
        nonlocal reply_content, reply_error
        try:
            pub('status', {'phase': 'streaming', 'message': '正在生成回复...'})
            first_token = True
            for event in chat_service.reply_stream(reply_system, api_messages):
                if event['type'] == 'token':
                    if first_token:
                        t_ft = time.monotonic()
                        logger.info(
                            "[parallel_chat][perf] TTFT: %.2fs (conv=%d)",
                            t_ft - t_stream_start, conversation_id,
                        )
                        first_token = False
                    reply_content_parts.append(event['content'])
                    pub('token', {'content': event['content']})
        except Exception as e:
            logger.error("[parallel_chat] Reply worker error: %s", e)
            reply_error = e

    def _requirement_worker():
        nonlocal req_result, req_error
        try:
            pub('status', {'phase': 'extracting', 'message': '正在提取需求...'})
            req_result = chat_service.reqs_decisions_streaming(
                system_message + "\n\n" + chat_service.REQUIREMENT_RULE,
                api_messages,
                conversation_id=conversation_id,
                on_req_event=lambda evt_type, evt_data: pub(evt_type, evt_data),
            )
            t_done = time.monotonic()
            logger.info(
                "[parallel_chat][perf] requirement_done: %.2fs, reqs=%d (conv=%d)",
                t_done - t_stream_start,
                len(req_result.get("requirement_operations", [])),
                conversation_id,
            )
            pub('requirement_done', {})
        except Exception as e:
            logger.error("[parallel_chat] Requirement worker error: %s", e)
            req_error = e

    def _blueprint_worker():
        nonlocal blueprint_result, blueprint_error
        try:
            blueprint_result = chat_service.blueprint_streaming(
                system_message + "\n\n" + chat_service.BLUEPRINT_RULE,
                api_messages,
            )
            t_done = time.monotonic()
            logger.info(
                "[parallel_chat][perf] blueprint_done: %.2fs, deliverables=%d (conv=%d)",
                t_done - t_stream_start,
                len(blueprint_result.get("deliverables", [])),
                conversation_id,
            )
            pub('blueprint', {
                'project_name': blueprint_result.get('project_name'),
                'artifact_type': blueprint_result.get('artifact_type'),
                'deployment_topology': blueprint_result.get('deployment_topology'),
                'deliverables': blueprint_result.get('deliverables', []),
            })
            pub('blueprint_done', {})
        except Exception as e:
            logger.error("[parallel_chat] Blueprint worker error: %s", e)
            blueprint_error = e

    def _coupling_worker():
        nonlocal coupling_result, coupling_error
        try:
            from orchestration._coupling_estimator import estimate_sync
            coupling_result = estimate_sync(content)
            t_done = time.monotonic()
            logger.info(
                "[parallel_chat][perf] coupling_done: %.2fs, tier=%s (conv=%d)",
                t_done - t_stream_start,
                coupling_result.get('tier'),
                conversation_id,
            )
            pub('coupling_estimate', {
                'tier': coupling_result.get('tier'),
                'archetype': coupling_result.get('project_archetype'),
                'expected_convergence': coupling_result.get('expected_convergence'),
                'tcc_count': len(coupling_result.get('true_conflict_centrals', [])),
                'reasoning': coupling_result.get('reasoning', ''),
                'split_recommendations': coupling_result.get('split_recommendations', []),
                'require_user_confirmation': coupling_result.get('tier') == 'C',
            })
            pub('coupling_done', {})
        except Exception as e:
            logger.error("[parallel_chat] Coupling worker error: %s", e)
            coupling_error = e
```

(c)**改 ThreadPoolExecutor 块**(替换 line 301-309):

```python
    # ── Run 4 workers in parallel ─────────────────────────────────
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        reply_future = pool.submit(_reply_worker)
        req_future = pool.submit(_requirement_worker)
        blueprint_future = pool.submit(_blueprint_worker)
        coupling_future = pool.submit(_coupling_worker)
        concurrent.futures.wait([
            reply_future, req_future, blueprint_future, coupling_future,
        ])

    reply_content = "".join(reply_content_parts)
    t_parallel_done = time.monotonic()
    logger.info(
        "[parallel_chat][perf] PARALLEL_TOTAL: %.2fs (conv=%d)",
        t_parallel_done - t_stream_start, conversation_id,
    )
```

(d)**改 `_post_parallel_chat` 调用**(line 325)— 加 `blueprint_result` / `coupling_result` 参数:

```python
    try:
        _post_parallel_chat(
            conversation=conversation,
            req_result=req_result,
            blueprint_result=blueprint_result,
            coupling_result=coupling_result,
            req_error=req_error,
            reply_content=reply_content,
            user_message=user_message,
            user_id=user_id,
            tenant_id=tenant_id,
            content=content,
            pub=pub,
            channel=channel,
            t_task_start=t_task_start,
            t_prepare_done=t_prepare_done,
            t_parallel_done=t_parallel_done,
        )
        return
    except Exception:
        ...  # 现有 except 块不变
```

- [ ] **Step 4: 跑 test 验证 pass**

```bash
cd /Users/prayer/yiju/backend && python -m pytest tests/chat_split_tools_test.py -v 2>&1 | tail -15
```

Expected: 6 个测试全 PASS,4 worker 都被调用。

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/backend && git add api/tasks/chat_tasks.py tests/chat_split_tools_test.py && \
  git commit -m "feat(chat): _run_parallel_chat 4-way (reply/requirement/blueprint/coupling)"
```

---

### Task 5: 改 `_post_parallel_chat` merge + req_error 早期 return

**Files:**
- Modify: `backend/api/tasks/chat_tasks.py`(改 `_post_parallel_chat` 函数)

- [ ] **Step 1: 写 fail test — req_error 时整流程失败**

在 `tests/chat_split_tools_test.py` 末尾追加:

```python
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


def test_post_parallel_chat_blueprint_failure_uses_fallback(monkeypatch):
    """blueprint_result 为空 dict 时,project 字段不应被覆盖."""
    from api.tasks import chat_tasks
    from api.models import Project

    # mock DB save 不发生实际写
    saved_fields = []
    class _Project:
        id = "proj1"
        name = "项目 1"  # 自动名,会被覆盖如果有 project_name
        artifact_type = "web"
        deployment_topology = "static"
        tenant_id = None
        main_conversation_id = None
        def save(self, update_fields=None):
            if update_fields:
                saved_fields.extend(update_fields)

    class _Conv:
        id = 1
        completeness_assessment = None
        project = _Project()
        project_id = "proj1"
        def save(self, **kw): pass

    class _Msg:
        id = 100

    monkeypatch.setattr(chat_tasks, "Message", MagicMock())
    # blueprint_result 为空 → 不应触发 project.name 改名 / 不应改 artifact_type
    pubs = []
    pub = lambda et, data: pubs.append((et, data))

    chat_tasks._post_parallel_chat(
        conversation=_Conv(),
        req_result={"requirement_operations": []},
        blueprint_result={},
        coupling_result={},
        req_error=None,
        reply_content="ok",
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

    # 自动名"项目 1"未被改
    assert "name" not in saved_fields
```

- [ ] **Step 2: 跑 test 验证 fail**

```bash
cd /Users/prayer/yiju/backend && python -m pytest tests/chat_split_tools_test.py::test_post_parallel_chat_req_error_publishes_error_done -v 2>&1 | tail -15
```

Expected: FAIL — 现在 `_post_parallel_chat` 没有 `req_error` 参数。

- [ ] **Step 3: 改 `_post_parallel_chat` 函数签名 + req_error 早期 return + merge blueprint**

打开 `backend/api/tasks/chat_tasks.py`,改 `_post_parallel_chat`(line 354)。

(a)**改函数签名**(line 354-368):

```python
def _post_parallel_chat(
    *,
    conversation,
    req_result,
    blueprint_result,
    coupling_result,
    req_error,
    reply_content,
    user_message,
    user_id,
    tenant_id,
    content,
    pub,
    channel,
    t_task_start,
    t_prepare_done,
    t_parallel_done,
):
    """Post-parallel processing: save requirements, create message, publish done.

    Extracted so _run_parallel_chat can wrap it in try/except and guarantee
    the done event is always published.
    """
    from api.models import DeliveryStandard, Message, Project, Requirement

    conversation_id = conversation.id

    # ── req_error: 整流程失败,提前发 done 带 error ─────────────────
    if req_error is not None:
        pub('done', {
            'user_message': {'id': user_message.id, 'type': 'user', 'content': content},
            'assistant_message': None,
            'requirements_created': [],
            'requirements_updated': [],
            'error': 'Requirement generation failed',
        })
        return

    # ── Merge blueprint_result fields into req_result for backward
    # compatibility with downstream code (project.name update, etc.) ──
    for k in ('project_name', 'artifact_type',
              'deployment_topology', 'deliverables'):
        if blueprint_result.get(k) is not None:
            req_result[k] = blueprint_result[k]

    # 后续代码不变 — req_result 现在包含 reqs + decisions(来自 A1)+
    # blueprint 字段(merge 进来)+ 不再有 completeness_assessment
```

(b)**注**:`completeness_assessment` 现在不再由 LLM 生成。`_post_parallel_chat` 第 460 行 `completeness_assessment = req_result.get("completeness_assessment")` 会拿到 None,后续逻辑(line 466 `assessment = completeness_assessment or conversation.completeness_assessment or {}`)用现有 DB 值,正确。本期此处**不动**。

(c)**注**:`coupling_result` 本期暂不存 DB(沿用现状,coupling_estimate 只在 SSE 推送),不需要在 `_post_parallel_chat` 里处理。本期此处**不动**。

- [ ] **Step 4: 跑 test 验证 pass**

```bash
cd /Users/prayer/yiju/backend && python -m pytest tests/chat_split_tools_test.py -v 2>&1 | tail -15
```

Expected: 8 个测试全 PASS。

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/backend && git add api/tasks/chat_tasks.py tests/chat_split_tools_test.py && \
  git commit -m "feat(chat): _post_parallel_chat merge blueprint + req_error early return"
```

---

### Task 6: estimator prompt 加 STEP 5(解耦引导)

**Files:**
- Modify: `backend/orchestration/_coupling_estimator.py`(改 `_PROMPT` 字符串)
- Modify: `backend/tests/coupling_estimator_test.py`(扩 split_recommendations 测试)

- [ ] **Step 1: 写 fail test — split_recommendations 在 B/C 级 prompt 包含规则**

在 `tests/coupling_estimator_test.py` 末尾追加:

```python
def test_prompt_contains_split_recommendations_step():
    """estimator prompt 必须包含 STEP 5 解耦引导规则."""
    from orchestration import _coupling_estimator as est

    assert "STEP 5" in est._PROMPT
    assert "split_recommendations" in est._PROMPT
    # 必填条件(B/C 级)
    assert "tier ∈ {B, C}" in est._PROMPT or "tier=B/C" in est._PROMPT
```

- [ ] **Step 2: 跑 test 验证 fail**

```bash
cd /Users/prayer/yiju/backend && python -m pytest tests/coupling_estimator_test.py::test_prompt_contains_split_recommendations_step -v 2>&1 | tail -10
```

Expected: FAIL — _PROMPT 里没 "STEP 5"。

- [ ] **Step 3: 加 STEP 5 到 _PROMPT**

打开 `backend/orchestration/_coupling_estimator.py`,定位 `_PROMPT` 字符串末尾(line 137-139 `## 你的任务` 块之前)。

在 `## STEP 4: 校准 few-shot...` 块之后、`## 项目需求` 之前,插入:

```
## STEP 5: 解耦引导(tier=B/C 时必须填 split_recommendations)

当 tier ∈ {B, C} 时,split_recommendations 必填 2-5 条具体可执行的拆分建议。

每条建议明确指出:
- 哪些 req 属于"主期"(可独立交付)
- 哪些 req 应该推迟为"次期"或拆出独立项目
- 中枢冲突文件(TCC)如何解开,例如"App.tsx 中央路由用 file-based router 替代"

示例(tier=C 大型 loan H5,79 reqs):
✅ "把'管理后台 4 项需求'拆为独立项目第二期,本期只保留前端 H5"
✅ "App.tsx 用 Next.js file-based router 替代,降低中枢冲突"
✅ "数据看板与基础下载追踪解耦:本期只做下载追踪,看板放第二期"
❌ "需求拆分一下"(太抽象)
❌ "解耦组件"(没说怎么解)

tier ∈ {S, A} 时 split_recommendations 可为空数组。

```

确保插入位置在 STEP 4 块的最后一行 `- ❌ 不要把 routes/api.ts / types.ts 算 TCC,除非它们有顺序敏感的全局逻辑` 之后,`## 项目需求` 之前。

- [ ] **Step 4: 跑 test 验证 pass**

```bash
cd /Users/prayer/yiju/backend && python -m pytest tests/coupling_estimator_test.py -v 2>&1 | tail -15
```

Expected: 全部 PASS(原有 11 + 新加 1 = 12 个)。

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/backend && git add orchestration/_coupling_estimator.py tests/coupling_estimator_test.py && \
  git commit -m "feat(coupling): prompt STEP 5 split_recommendations for tier B/C"
```

---

### Task 7: 删除 `requirement_generate_streaming`

**Files:**
- Modify: `backend/api/chat_service.py`(删 line 2599-2823 的 `requirement_generate_streaming` 方法)

- [ ] **Step 1: 写 fail test — 该方法不应再存在**

在 `tests/chat_split_tools_test.py` 末尾追加:

```python
def test_requirement_generate_streaming_is_removed():
    from api.chat_service import AAChatService

    assert not hasattr(AAChatService, "requirement_generate_streaming"), \
        "requirement_generate_streaming should be removed in this version"
```

- [ ] **Step 2: 跑 test 验证 fail(因为函数还在)**

```bash
cd /Users/prayer/yiju/backend && python -m pytest tests/chat_split_tools_test.py::test_requirement_generate_streaming_is_removed -v 2>&1 | tail -10
```

Expected: FAIL — `assert not hasattr(...)` failed,函数仍存在。

- [ ] **Step 3: 验证无其他调用方**

```bash
cd /Users/prayer/yiju/backend && grep -rn "requirement_generate_streaming" --include="*.py" 2>/dev/null | grep -v ".worktrees" | grep -v "test_requirement_generate_streaming_is_removed"
```

Expected: 只有 `api/chat_service.py:NNNN` 行的定义本身(以及该测试断言的字面量),无其他调用方。如有其他调用方(本期未预期到的)— **不要执行 Step 4**,先回报问题。

- [ ] **Step 4: 删除 `requirement_generate_streaming` 方法**

打开 `backend/api/chat_service.py`,删除从 `def requirement_generate_streaming(` 开始的整个方法定义(到下一个 `def` / class boundary 之前)。原代码大约在 line 2599-2823,~225 行。

- [ ] **Step 5: 跑测试 verify 全部 pass(包括 chat_split_tools_test 和 coupling_estimator_test)**

```bash
cd /Users/prayer/yiju/backend && python -m pytest tests/chat_split_tools_test.py tests/coupling_estimator_test.py -v 2>&1 | tail -20
```

Expected: 全部 PASS。

- [ ] **Step 6: 跑 import 健康检查(确保没漏改 import)**

```bash
cd /Users/prayer/yiju/backend && python -c "from api.chat_service import AAChatService; svc = AAChatService(); print('OK:', hasattr(svc, 'reqs_decisions_streaming'), hasattr(svc, 'blueprint_streaming'), not hasattr(svc, 'requirement_generate_streaming'))"
```

Expected: `OK: True True True`

- [ ] **Step 7: Commit**

```bash
cd /Users/prayer/yiju/backend && git add api/chat_service.py tests/chat_split_tools_test.py && \
  git commit -m "refactor(chat): remove dead code requirement_generate_streaming after Plan B switch"
```

---

### Task 8: 集成验证(本地完整 chat-stream 流程)

**Files:**
- 仅运行测试,无新文件

- [ ] **Step 1: 跑全量后端单测**

```bash
cd /Users/prayer/yiju/backend && python -m pytest tests/ -x --ignore=tests/stress -q 2>&1 | tail -30
```

Expected: 全部 PASS。如有 pre-existing failure(非本次改动引入),记录但不阻塞。

- [ ] **Step 2: import 链路检查**

```bash
cd /Users/prayer/yiju/backend && python -c "
from api.tasks.chat_tasks import _run_parallel_chat, _post_parallel_chat
from api.chat_service import (
    AAChatService, SAVE_REQS_AND_DECISIONS_TOOL, INFER_BLUEPRINT_TOOL,
    FEATURE_DECISIONS_TOOL, REPLY_SYSTEM_PROMPT,
)
from orchestration._coupling_estimator import estimate_sync, _PROMPT
print('imports OK')
print('STEP 5 in prompt:', 'STEP 5' in _PROMPT)
print('AAChatService methods:',
      hasattr(AAChatService, 'reqs_decisions_streaming'),
      hasattr(AAChatService, 'blueprint_streaming'),
      not hasattr(AAChatService, 'requirement_generate_streaming'))
"
```

Expected:
```
imports OK
STEP 5 in prompt: True
AAChatService methods: True True True
```

- [ ] **Step 3: Commit(若 Step 1-2 中有任何小修复)**

如果 Step 1-2 发现需要补丁(import 链 / 命名错 / 等),修完后:

```bash
cd /Users/prayer/yiju/backend && git add -A && \
  git commit -m "fix(chat): integration verification fixes"
```

否则跳过。

---

### Task 9: 部署 staging + Playwright E2E 验收

**Files:**
- 仅运行命令和验证

- [ ] **Step 1: push 到 aliyun 分支**

```bash
cd /Users/prayer/yiju/backend && git push origin aliyun
```

Expected: push 成功。

- [ ] **Step 2: 部署到 staging server**

```bash
STAGING_IP=<REDACTED_SERVER_IP> bash /Users/prayer/yiju/scripts/staging-services.sh deploy
```

Expected: 输出 deploy success,`hivecore-celery-chat` service 重启成功。

- [ ] **Step 3: 注入登录验证码到 staging**

```bash
ssh -i ~/.ssh/aliyun-hivecore.pem root@<REDACTED_SERVER_IP> \
  "cd /opt/hivecore-backend && source /opt/miniconda3/bin/activate venv-uv && \
   DJANGO_SETTINGS_MODULE=backend.settings \
   python -c \"from django.core.cache import cache; cache.set('sms_verification_code:15312909181', '888888', 300); print('OK')\""
```

Expected: 输出 `OK`。

- [ ] **Step 4: 跑 Playwright E2E**

派遣一个 general-purpose subagent 用 `superpowers:test-e2e` 思路对 staging 跑 simple/medium/complex 三场景(测到 T3 即停)。

注:staging 域名是 `https://teststaging.yisuitec.com`(或具体看 `STAGING_IP=<REDACTED_SERVER_IP>` 对应的域名,实际部署时确认),不是 production `bit.yisuitec.com`。

记录每场景:
- TTFT(reply 第一个字)
- T3(需求确认按钮亮)
- 4 路 worker 全部完成时间(查 `journalctl -u hivecore-celery-chat`)

```bash
ssh -i ~/.ssh/aliyun-hivecore.pem root@<REDACTED_SERVER_IP> \
  "journalctl -u hivecore-celery-chat -n 200 --no-pager 2>&1 | \
   grep -E 'TTFT|requirement_done|blueprint_done|coupling_done|PARALLEL_TOTAL'" | tail -20
```

- [ ] **Step 5: 对比 production baseline 数据**

| 场景 | production T3(实测) | staging T3(改后) | 期望 |
|------|---------------------|---------------------|------|
| simple | 30-46s | ?(填测得) | ≤25s |
| medium | 46.3s | ? | ≤30s |
| complex | 41.0s | ? | ≤40s |
| TTFT | 13-27s | ? | ≤8s |

如果 staging 数据明显劣于 production(例如 T3 反而变慢),停止 production promote,排查后再来。

---

### Task 10: Production promote

**Files:**
- 仅运行命令

- [ ] **Step 1: production 服务部署**

```bash
ssh aliyun-hivecore "cd /opt/hivecore-backend && git pull origin aliyun && \
  sudo systemctl restart hivecore-celery-chat"
```

Expected: 输出无 error,service 状态 active(running)。

- [ ] **Step 2: 验证 service 状态**

```bash
ssh aliyun-hivecore "systemctl status hivecore-celery-chat --no-pager | head -20"
```

Expected: `Active: active (running)`,无 ERROR 行。

- [ ] **Step 3: 检查 production 日志确认 4 路 worker 都跑**

```bash
ssh aliyun-hivecore "journalctl -u hivecore-celery-chat --since '5 min ago' --no-pager 2>&1 | \
  grep -E 'TTFT|requirement_done|blueprint_done|coupling_done|PARALLEL_TOTAL' | tail -20"
```

Expected: 看到 TTFT / requirement_done / blueprint_done / coupling_done 4 类日志(部分场景可能没 coupling_done 如果 estimator 失败,但应大多数对话都有)。

- [ ] **Step 4: production 主页打开冒烟测试**

打开 production https://bit.yisuitec.com,登录后随便发一句话,看:
1. TTFT 是否明显变快(肉眼感觉 < 10s 对话气泡出文字)
2. 需求确认按钮在合理时间内亮起(< 40s)
3. 没有 500 / SSE 关流 / done 缺字段等异常

如果发现回归 → 立即:

```bash
ssh aliyun-hivecore "cd /opt/hivecore-backend && git revert HEAD --no-edit && \
  sudo systemctl restart hivecore-celery-chat"
```

- [ ] **Step 5: 30 分钟后再看一次 production 日志**

```bash
ssh aliyun-hivecore "journalctl -u hivecore-celery-chat --since '30 min ago' --no-pager 2>&1 | \
  grep -E 'ERROR|Exception|Traceback' | tail -30"
```

Expected: 无新增 error spike(LLM 偶发 timeout 等历史 baseline 错误正常)。

---

## Self-Review

### Spec coverage

| Spec 章节 | 实现 task |
|----------|----------|
| 新增 SAVE_REQS_AND_DECISIONS_TOOL / INFER_BLUEPRINT_TOOL | Task 1 |
| 新增 REQUIREMENT_RULE / BLUEPRINT_RULE | Task 1 |
| reqs_decisions_streaming(含 design query loop) | Task 2 |
| blueprint_streaming(单次,无 loop) | Task 3 |
| _reply_worker reply_system 切到 FULL | Task 4 (Step 3a) |
| 4 worker 并行(reply / requirement / blueprint / coupling) | Task 4 |
| _post_parallel_chat merge blueprint_result | Task 5 |
| _post_parallel_chat req_error 早期 return | Task 5 |
| coupling_worker 调 estimate_sync | Task 4 |
| coupling_estimate 事件 payload(含 require_user_confirmation) | Task 4 |
| estimator prompt STEP 5(B/C 必填 split_recommendations) | Task 6 |
| 删 requirement_generate_streaming | Task 7 |
| Centrifugo 新事件契约(requirement_done / blueprint / blueprint_done / coupling_estimate / coupling_done) | Task 4 |
| `done` event 字段保留向后兼容 | Task 5(merge 后仍发原 done)|
| Staging 部署 + Playwright E2E | Task 9 |
| Production promote | Task 10 |
| `_team_worker` 第 5 路扩展入口 | spec 后续章节,本期不实施 |

无遗漏。

### Placeholder scan

无 TBD / TODO 占位、无 "implement later"、所有代码块都有完整实现。

### Type consistency

- `reqs_decisions_streaming` 返回 dict 含 `requirement_operations` / `decisions` / `tool_use_id` / `tool_use_input` — Task 2 与 Task 4 用法一致。
- `blueprint_streaming` 返回 dict 含 `project_name` / `artifact_type` / `deployment_topology` / `deliverables` — Task 3 与 Task 4 用法一致。
- `_post_parallel_chat` 函数签名 — Task 5 改动后新增 `blueprint_result` / `coupling_result` / `req_error`,Task 4 调用时传入,一致。
- `coupling_result` schema — Task 4 (Step 3b) 用 `tier` / `project_archetype` / `expected_convergence` / `true_conflict_centrals` / `reasoning` / `split_recommendations`,与 `_coupling_estimator._TOOL.input_schema` 一致。

无类型 / 命名不一致。
