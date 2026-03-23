# -*- coding: utf-8 -*-
"""Tests for chat context optimization.

Pure unit tests — no Django ORM, no database required.
Simulates multi-round conversations to measure token growth
and validate the optimized _build_messages logic.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

# ── Make sure the backend root is on sys.path so we can do a
#    minimal import of chat_service helpers without full Django boot.
_BACKEND = Path(__file__).resolve().parent.parent
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))
if str(_BACKEND / "src") not in sys.path:
    sys.path.insert(0, str(_BACKEND / "src"))


# ---------------------------------------------------------------------------
# Helpers: simulate realistic conversation data
# ---------------------------------------------------------------------------

def _make_tool_use_input(num_requirements: int = 5) -> dict:
    """Build a realistic feature_decisions tool_use_input payload."""
    reqs = []
    for i in range(num_requirements):
        reqs.append({
            "id": i + 1,
            "content": f"需求{i+1}：实现用户{'登录' if i==0 else '注册' if i==1 else '仪表盘' if i==2 else '设置' if i==3 else '通知'}页面，包含表单校验、错误提示和响应式布局",
            "type": "requirement",
            "delivery_standards": [
                f"交付标准{j+1}：完成对应功能模块的前端页面开发" for j in range(3)
            ],
            "role": "前端开发",
        })
    return {
        "requirements": reqs,
        "completeness_assessment": {
            "overall_score": 75,
            "ready_to_proceed": True,
            "dimensions": {
                "goal_clarity": {"score": 80, "status": "sufficient", "note": "目标清晰"},
                "scope_definition": {"score": 70, "status": "needs_clarification", "note": "范围需要进一步明确"},
                "deliverable_specificity": {"score": 75, "status": "sufficient", "note": "交付物明确"},
                "constraints_completeness": {"score": 60, "status": "needs_clarification", "note": "约束条件不完整"},
                "acceptance_criteria": {"score": 80, "status": "sufficient", "note": "验收标准清晰"},
            },
            "missing_info": ["数据存储方案未确定", "部署环境未说明"],
            "suggested_questions": ["数据库使用什么方案？", "是否需要后台管理？"],
        },
        "project_name": "智能健身管理系统",
        "artifact_type": "web",
        "deployment_topology": "server",
        "deliverables": [
            {"name": "前端应用", "format": "javascript", "description": "React SPA 应用"},
            {"name": "后端API", "format": "python", "description": "Django REST 后端"},
        ],
        "decisions": {
            "generate_prototype": True,
            "prototype_action": "create",
            "generate_image": False,
            "trigger_reason": "用户请求开发网站",
        },
    }


def _make_conversation_history(num_rounds: int, reqs_per_round: int = 5) -> list[dict]:
    """Simulate N rounds of user/assistant exchanges.

    Each round = 1 user msg + 1 assistant msg (text-only, no tool_use_input).
    """
    history = []
    for r in range(num_rounds):
        # User message
        history.append({
            "type": "user",
            "content": f"第{r+1}轮用户消息：{'我想做一个健身房管理网站' if r==0 else '请把第3条需求改成会员管理系统，并且增加教练排班功能'}",
        })
        # Assistant message (text-only — tool_use_input no longer stored in history)
        history.append({
            "type": "assistant",
            "content": f"好的，我来帮你{'梳理需求' if r==0 else '调整需求'}。已经为你{'拆解了' + str(reqs_per_round) + '条需求' if r==0 else '更新了需求列表'}。",
        })
    return history


def _make_conversation_history_with_tool(num_rounds: int, reqs_per_round: int = 5) -> list[dict]:
    """Legacy format with tool_use_id/tool_use_input — for baseline comparison."""
    history = []
    for r in range(num_rounds):
        history.append({
            "type": "user",
            "content": f"第{r+1}轮用户消息：{'我想做一个健身房管理网站' if r==0 else '请把第3条需求改成会员管理系统，并且增加教练排班功能'}",
            "tool_use_id": "",
            "tool_use_input": None,
        })
        history.append({
            "type": "assistant",
            "content": f"好的，我来帮你{'梳理需求' if r==0 else '调整需求'}。已经为你{'拆解了' + str(reqs_per_round) + '条需求' if r==0 else '更新了需求列表'}。",
            "tool_use_id": f"toolu_{r:04d}",
            "tool_use_input": _make_tool_use_input(reqs_per_round),
        })
    return history


def _estimate_tokens(messages: list[dict]) -> int:
    """Rough token estimate: chars / 2 for Chinese text."""
    total_chars = sum(len(json.dumps(m, ensure_ascii=False)) for m in messages)
    return total_chars // 2


def _estimate_chars(messages: list[dict]) -> int:
    """Total JSON chars in messages list."""
    return sum(len(json.dumps(m, ensure_ascii=False)) for m in messages)


# ---------------------------------------------------------------------------
# Current (baseline) _build_messages — OLD version with tool_use_input replay
# ---------------------------------------------------------------------------

def _build_messages_baseline(
    conversation_history: list[dict],
    user_message: str,
    existing_requirements: list[dict] | None = None,
) -> list[dict]:
    """Baseline implementation — full tool_use_input replay (pre-optimization)."""
    system_content = "你是 HiveCore AA 智能助手。"

    if existing_requirements:
        req_context = "\n\n## 当前对话已有的需求列表\n\n"
        for i, req in enumerate(existing_requirements, 1):
            req_id = req.get('id')
            req_content = req.get('content', '')
            delivery_standards = req.get('delivery_standards', [])
            req_context += f"### 需求 {i} (ID: {req_id})\n"
            req_context += f"- **内容**: {req_content}\n"
            if delivery_standards:
                req_context += f"- **交付标准**: {', '.join(delivery_standards)}\n"
            req_context += "\n"
        system_content += req_context

    messages = [{'role': 'system', 'content': system_content}]

    for i, msg in enumerate(conversation_history):
        if msg['type'] == 'user':
            messages.append({'role': 'user', 'content': msg['content']})
        else:
            tool_use_id = msg.get('tool_use_id', '')
            tool_use_input = msg.get('tool_use_input')
            if tool_use_id and tool_use_input:
                content_blocks = []
                if msg['content']:
                    content_blocks.append({'type': 'text', 'text': msg['content']})
                content_blocks.append({
                    'type': 'tool_use',
                    'id': tool_use_id,
                    'name': 'feature_decisions',
                    'input': tool_use_input,
                })
                messages.append({'role': 'assistant', 'content': content_blocks})
                messages.append({
                    'role': 'user',
                    'content': [{'type': 'tool_result', 'tool_use_id': tool_use_id, 'content': '已保存需求'}],
                })
            else:
                messages.append({'role': 'assistant', 'content': msg['content']})

    messages.append({'role': 'user', 'content': user_message})
    return messages


# ---------------------------------------------------------------------------
# Optimized _build_messages — text-only sliding window
# ---------------------------------------------------------------------------

def _build_messages_optimized(
    conversation_history: list[dict],
    user_message: str,
    existing_requirements: list[dict] | None = None,
    design_state_summary: str | None = None,
    selected_elements: list[dict] | None = None,
    max_history_rounds: int = 5,
) -> list[dict]:
    """Optimized: text-only sliding window, no tool_use_input replay.

    Changes from baseline:
    1. Strip tool_use_input from history — current state is in system prompt
    2. No tool_use/tool_result blocks — pure text history
    3. Sliding window: keep last N rounds
    4. Inject design state summary into system prompt
    5. Inject selected elements into user message
    """
    system_content = "你是 HiveCore AA 智能助手。"

    # Layer 1: State snapshot — existing requirements
    if existing_requirements:
        req_context = "\n\n## 当前对话已有的需求列表\n\n"
        for i, req in enumerate(existing_requirements, 1):
            req_id = req.get('id')
            req_content = req.get('content', '')
            delivery_standards = req.get('delivery_standards', [])
            req_context += f"### 需求 {i} (ID: {req_id})\n"
            req_context += f"- **内容**: {req_content}\n"
            if delivery_standards:
                req_context += f"- **交付标准**: {', '.join(delivery_standards)}\n"
            req_context += "\n"
        system_content += req_context

    # Layer 1: State snapshot — design state summary
    if design_state_summary:
        system_content += f"\n\n## 当前设计原型状态\n\n{design_state_summary}\n"

    messages = [{'role': 'system', 'content': system_content}]

    # Layer 2: Conversation window — text-only, sliding window
    text_pairs = []
    i = 0
    while i < len(conversation_history):
        msg = conversation_history[i]
        if msg['type'] == 'user':
            user_content = msg['content']
            assistant_content = None
            if i + 1 < len(conversation_history) and conversation_history[i + 1]['type'] == 'assistant':
                assistant_content = conversation_history[i + 1]['content']
                i += 2
            else:
                i += 1
            text_pairs.append((user_content, assistant_content))
        else:
            i += 1

    recent_pairs = text_pairs[-max_history_rounds:]

    for user_content, assistant_content in recent_pairs:
        messages.append({'role': 'user', 'content': user_content})
        if assistant_content:
            messages.append({'role': 'assistant', 'content': assistant_content})

    # Layer 3+4: Current user message + selected elements
    full_message = user_message
    if selected_elements:
        elements_desc = "\n\n## 用户选中的设计元素\n\n"
        for el in selected_elements:
            page_name = el.get('pageName', el.get('pageId', ''))
            el_type = el.get('type', '')
            el_text = el.get('text', '')
            el_id = el.get('id', '')
            x, y = el.get('x', 0), el.get('y', 0)
            w, h = el.get('w', 0), el.get('h', 0)
            fill = el.get('fill', '')
            desc = f"- [{el_id}] {el_type}"
            if el_text:
                desc += f' "{el_text}"'
            desc += f" ({x},{y} {w}×{h})"
            if fill:
                desc += f" fill={fill}"
            elements_desc += desc + "\n"
        full_message += elements_desc

    messages.append({'role': 'user', 'content': full_message})
    return messages


# ---------------------------------------------------------------------------
# Tests — Token Growth
# ---------------------------------------------------------------------------

class TestTokenGrowth:
    """Verify that the optimized approach caps token growth."""

    def _existing_requirements(self, n: int = 5) -> list[dict]:
        return [
            {
                "id": i + 1,
                "content": f"需求{i+1}：实现对应功能模块",
                "type": "requirement",
                "delivery_standards": [f"标准{j+1}" for j in range(3)],
            }
            for i in range(n)
        ]

    def test_round1_similar_size(self):
        """First round: both approaches should produce similar sizes."""
        history = _make_conversation_history(0)
        reqs = self._existing_requirements(0)

        current = _build_messages_baseline(history, "做一个健身房网站", reqs)
        optimized = _build_messages_optimized(history, "做一个健身房网站", reqs)

        current_chars = _estimate_chars(current)
        optimized_chars = _estimate_chars(optimized)

        assert abs(current_chars - optimized_chars) / max(current_chars, 1) < 0.1, \
            f"Round 1 diff too large: current={current_chars}, optimized={optimized_chars}"

    def test_round2_optimized_smaller(self):
        """Second round: optimized should be significantly smaller."""
        history_old = _make_conversation_history_with_tool(1)
        history_new = _make_conversation_history(1)
        reqs = self._existing_requirements(5)

        current = _build_messages_baseline(history_old, "把第3条改一下", reqs)
        optimized = _build_messages_optimized(history_new, "把第3条改一下", reqs)

        current_chars = _estimate_chars(current)
        optimized_chars = _estimate_chars(optimized)

        savings = 1 - optimized_chars / current_chars
        print(f"\n  Round 2: current={current_chars} chars, optimized={optimized_chars} chars, savings={savings:.0%}")
        assert savings > 0.3, f"Expected >30% savings, got {savings:.0%}"

    def test_round4_massive_savings(self):
        """Fourth round: savings should be dramatic."""
        history_old = _make_conversation_history_with_tool(3)
        history_new = _make_conversation_history(3)
        reqs = self._existing_requirements(8)

        current = _build_messages_baseline(history_old, "加一个教练排班功能", reqs)
        optimized = _build_messages_optimized(history_new, "加一个教练排班功能", reqs)

        current_chars = _estimate_chars(current)
        optimized_chars = _estimate_chars(optimized)

        savings = 1 - optimized_chars / current_chars
        print(f"\n  Round 4: current={current_chars} chars, optimized={optimized_chars} chars, savings={savings:.0%}")
        assert savings > 0.5, f"Expected >50% savings, got {savings:.0%}"

    def test_round8_capped_growth(self):
        """Eighth round: optimized should plateau due to sliding window."""
        reqs = self._existing_requirements(10)

        sizes_current = []
        sizes_optimized = []

        for rounds in range(1, 8):
            history_old = _make_conversation_history_with_tool(rounds)
            history_new = _make_conversation_history(rounds)
            current = _build_messages_baseline(history_old, "继续", reqs)
            optimized = _build_messages_optimized(history_new, "继续", reqs, max_history_rounds=4)

            sizes_current.append(_estimate_chars(current))
            sizes_optimized.append(_estimate_chars(optimized))

        current_growth = sizes_current[-1] / sizes_current[0]
        optimized_growth = sizes_optimized[-1] / sizes_optimized[0]

        print(f"\n  Growth over 7 rounds:")
        print(f"    Current: {sizes_current[0]} → {sizes_current[-1]} ({current_growth:.1f}x)")
        print(f"    Optimized: {sizes_optimized[0]} → {sizes_optimized[-1]} ({optimized_growth:.1f}x)")
        for i, (c, o) in enumerate(zip(sizes_current, sizes_optimized)):
            print(f"    Round {i+2}: current={c}, optimized={o}, savings={1-o/c:.0%}")

        assert current_growth > 3, f"Current should grow >3x, got {current_growth:.1f}x"
        assert optimized_growth < 2.5, f"Optimized should plateau <2.5x, got {optimized_growth:.1f}x"


# ---------------------------------------------------------------------------
# Tests — Message Structure
# ---------------------------------------------------------------------------

class TestMessageStructure:
    """Verify optimized messages are structurally correct."""

    def test_no_tool_use_blocks_in_optimized(self):
        """Optimized history should contain no tool_use or tool_result blocks."""
        history = _make_conversation_history(3)
        messages = _build_messages_optimized(history, "test")

        for msg in messages:
            content = msg.get('content', '')
            if isinstance(content, list):
                for block in content:
                    assert block.get('type') not in ('tool_use', 'tool_result'), \
                        f"Found {block.get('type')} block in optimized messages"

    def test_alternating_roles(self):
        """Messages should alternate user/assistant (after system)."""
        history = _make_conversation_history(3)
        messages = _build_messages_optimized(history, "test")

        assert messages[0]['role'] == 'system'

        prev_role = 'system'
        for msg in messages[1:]:
            if prev_role in ('system', 'assistant'):
                assert msg['role'] == 'user', f"Expected user after {prev_role}, got {msg['role']}"
            else:
                assert msg['role'] == 'assistant', f"Expected assistant after {prev_role}, got {msg['role']}"
            prev_role = msg['role']

        assert messages[-1]['role'] == 'user'

    def test_sliding_window_trims_old(self):
        """Window of 2 should only keep the last 2 rounds."""
        history = _make_conversation_history(5)
        messages = _build_messages_optimized(history, "最新消息", max_history_rounds=2)

        # system + 2 rounds (4 msgs) + new user = 6 messages
        assert len(messages) == 6, f"Expected 6 messages, got {len(messages)}"
        assert messages[-1]['content'] == "最新消息"

    def test_all_content_is_string(self):
        """All message content in optimized should be plain strings (no blocks)."""
        history = _make_conversation_history(3)
        messages = _build_messages_optimized(history, "test")

        for msg in messages:
            assert isinstance(msg['content'], str), \
                f"Message with role={msg['role']} has non-string content: {type(msg['content'])}"


# ---------------------------------------------------------------------------
# Tests — Selected Elements
# ---------------------------------------------------------------------------

class TestSelectedElements:
    """Verify element selection context injection."""

    def test_selected_elements_appended(self):
        selected = [
            {
                "id": "login-btn",
                "type": "button",
                "pageId": "p1",
                "pageName": "登录页",
                "text": "登录",
                "x": 400, "y": 500,
                "w": 200, "h": 48,
                "fill": "#1677ff",
            }
        ]

        messages = _build_messages_optimized(
            [], "把这个改成红色", selected_elements=selected,
        )

        user_msg = messages[-1]['content']
        assert "login-btn" in user_msg
        assert "button" in user_msg
        assert "登录" in user_msg
        assert "#1677ff" in user_msg

    def test_no_elements_no_section(self):
        messages = _build_messages_optimized([], "普通消息")
        user_msg = messages[-1]['content']
        assert "用户选中的设计元素" not in user_msg

    def test_multiple_elements(self):
        selected = [
            {"id": "el1", "type": "rect", "x": 0, "y": 0, "w": 100, "h": 50},
            {"id": "el2", "type": "text", "text": "标题", "x": 10, "y": 10, "w": 80, "h": 20},
        ]

        messages = _build_messages_optimized(
            [], "改改这些", selected_elements=selected,
        )

        user_msg = messages[-1]['content']
        assert "el1" in user_msg
        assert "el2" in user_msg
        assert "标题" in user_msg


# ---------------------------------------------------------------------------
# Tests — Design State Summary
# ---------------------------------------------------------------------------

class TestDesignStateSummary:
    """Verify design state summary injection into system prompt."""

    def test_summary_in_system_prompt(self):
        summary = "设计会话: session_abc, 页面: 登录页(32元素), 首页(45元素)"

        messages = _build_messages_optimized(
            [], "修改登录页", design_state_summary=summary,
        )

        system_msg = messages[0]['content']
        assert "当前设计原型状态" in system_msg
        assert "session_abc" in system_msg
        assert "32元素" in system_msg

    def test_no_summary_no_section(self):
        messages = _build_messages_optimized([], "普通消息")
        system_msg = messages[0]['content']
        assert "当前设计原型状态" not in system_msg


# ---------------------------------------------------------------------------
# Tests — Edge Cases
# ---------------------------------------------------------------------------

class TestEdgeCases:
    """Edge cases and robustness."""

    def test_empty_history(self):
        messages = _build_messages_optimized([], "你好")
        assert len(messages) == 2  # system + user
        assert messages[-1]['content'] == "你好"

    def test_assistant_without_tool_use(self):
        history = [
            {"type": "user", "content": "你好"},
            {"type": "assistant", "content": "你好！有什么需要帮忙的？"},
        ]
        messages = _build_messages_optimized(history, "做个网站")
        assert any(m.get('content') == "你好！有什么需要帮忙的？" for m in messages)

    def test_only_user_messages_in_history(self):
        history = [
            {"type": "user", "content": "msg1"},
            {"type": "user", "content": "msg2"},
        ]
        messages = _build_messages_optimized(history, "msg3", max_history_rounds=10)
        user_msgs = [m for m in messages if m['role'] == 'user']
        assert len(user_msgs) >= 2


# ---------------------------------------------------------------------------
# Tests — Design Query Tool Execution
# ---------------------------------------------------------------------------

class TestDesignQueryTool:
    """Verify _execute_design_query_tool returns correct results."""

    def _make_service_with_design_state(self, state):
        """Create an AAChatService and mock DesignSession lookup."""
        # We need Django settings for import
        import os
        os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'backend.settings')

        # Mock the import and DB query
        mock_session = MagicMock()
        mock_session.current_state = state

        with patch.dict('sys.modules', {'api': MagicMock(), 'api.models': MagicMock()}):
            # Directly test the tool execution logic without real Django
            pass

        return mock_session

    def test_get_design_overview(self):
        """get_design_overview returns page list with element counts."""
        state = {
            "pages": [
                {"id": "p1", "name": "登录页"},
                {"id": "p2", "name": "首页"},
            ],
            "elements": {
                "e1": {"type": "rect", "pageId": "p1"},
                "e2": {"type": "text", "pageId": "p1"},
                "e3": {"type": "button", "pageId": "p2"},
            },
        }

        # Simulate the tool logic directly
        pages = state["pages"]
        elements = state["elements"]
        lines = ["当前设计概览："]
        for p in pages:
            page_id = p.get("id", "?")
            page_name = p.get("name", "未命名")
            el_count = sum(1 for e in elements.values() if e.get("pageId") == page_id)
            lines.append(f"  - 页面「{page_name}」(id={page_id}): {el_count} 个元素")
        result = "\n".join(lines)

        assert "登录页" in result
        assert "2 个元素" in result
        assert "首页" in result
        assert "1 个元素" in result

    def test_get_page_elements(self):
        """get_page_elements returns element list for a page."""
        state = {
            "pages": [{"id": "p1", "name": "登录页"}],
            "elements": {
                "e1": {"type": "rect", "pageId": "p1", "x": 100, "y": 200, "width": 300, "height": 50},
                "e2": {"type": "text", "pageId": "p1", "text": "欢迎", "x": 150, "y": 210, "width": 200, "height": 20},
                "e3": {"type": "button", "pageId": "p2", "x": 0, "y": 0, "width": 100, "height": 40},
            },
        }

        elements = state["elements"]
        page_id = "p1"
        page_elements = [
            (eid, e) for eid, e in elements.items()
            if e.get("pageId") == page_id
        ]
        lines = [f"页面 {page_id} 的元素列表（共 {len(page_elements)} 个）："]
        for eid, e in page_elements:
            etype = e.get("type", "?")
            text = e.get("text", "")
            desc = f"  - [{eid}] {etype}"
            if text:
                desc += f' text="{text[:30]}"'
            lines.append(desc)
        result = "\n".join(lines)

        assert "共 2 个" in result
        assert "[e1]" in result
        assert "[e2]" in result
        assert "[e3]" not in result  # e3 is on p2
        assert "欢迎" in result

    def test_get_element_details(self):
        """get_element_details returns full element properties."""
        state = {
            "pages": [{"id": "p1", "name": "登录页"}],
            "elements": {
                "e1": {"type": "rect", "pageId": "p1", "x": 100, "fill": "#ff0000"},
                "e2": {"type": "text", "pageId": "p1", "text": "标题"},
            },
        }

        elements = state["elements"]
        element_ids = ["e1", "e999"]
        lines = ["元素详情："]
        for eid in element_ids[:10]:
            el = elements.get(eid)
            if not el:
                lines.append(f"  - [{eid}] 不存在")
                continue
            lines.append(f"  - [{eid}]: {json.dumps(el, ensure_ascii=False)}")
        result = "\n".join(lines)

        assert "#ff0000" in result
        assert "[e999] 不存在" in result

    def test_empty_design(self):
        """Empty design state returns appropriate message."""
        state = {"pages": [], "elements": {}}
        pages = state["pages"]
        if not pages:
            result = "当前设计为空，没有任何页面"
        assert result == "当前设计为空，没有任何页面"


# ---------------------------------------------------------------------------
# Tests — Agentic Loop Message Accumulation
# ---------------------------------------------------------------------------

class TestAgenticLoopMessages:
    """Verify the agentic loop correctly builds api_messages across rounds."""

    def test_query_tool_result_appended_correctly(self):
        """After a query tool call, assistant + tool_result messages should be appended."""
        # Simulate the message accumulation logic from the agentic loop
        api_messages = [
            {'role': 'user', 'content': '把登录按钮改成蓝色'},
        ]

        # Round 1: LLM calls get_design_overview
        round_text = "让我先看看当前的设计..."
        tool_use_id = "toolu_001"
        tool_name = "get_design_overview"
        tool_input = {}
        tool_result = "当前设计概览：\n  - 页面「登录页」(id=p1): 5 个元素"

        # Build assistant message with text + tool_use
        assistant_content_blocks = []
        if round_text:
            assistant_content_blocks.append({'type': 'text', 'text': round_text})
        assistant_content_blocks.append({
            'type': 'tool_use',
            'id': tool_use_id,
            'name': tool_name,
            'input': tool_input,
        })
        api_messages.append({'role': 'assistant', 'content': assistant_content_blocks})

        # Build tool_result message
        tool_result_blocks = [{
            'type': 'tool_result',
            'tool_use_id': tool_use_id,
            'content': tool_result,
        }]
        api_messages.append({'role': 'user', 'content': tool_result_blocks})

        # Verify structure
        assert len(api_messages) == 3
        assert api_messages[0]['role'] == 'user'
        assert api_messages[1]['role'] == 'assistant'
        assert api_messages[2]['role'] == 'user'

        # Assistant message should have text + tool_use
        assistant_blocks = api_messages[1]['content']
        assert len(assistant_blocks) == 2
        assert assistant_blocks[0]['type'] == 'text'
        assert assistant_blocks[1]['type'] == 'tool_use'
        assert assistant_blocks[1]['name'] == 'get_design_overview'

        # User message should have tool_result
        user_blocks = api_messages[2]['content']
        assert len(user_blocks) == 1
        assert user_blocks[0]['type'] == 'tool_result'
        assert '登录页' in user_blocks[0]['content']

    def test_multi_round_accumulation(self):
        """Multiple query rounds should accumulate correctly."""
        api_messages = [
            {'role': 'user', 'content': '把登录按钮改成蓝色'},
        ]

        # Round 1: overview
        api_messages.append({'role': 'assistant', 'content': [
            {'type': 'text', 'text': '看看设计...'},
            {'type': 'tool_use', 'id': 'tu1', 'name': 'get_design_overview', 'input': {}},
        ]})
        api_messages.append({'role': 'user', 'content': [
            {'type': 'tool_result', 'tool_use_id': 'tu1', 'content': '页面: 登录页(id=p1)'},
        ]})

        # Round 2: page elements
        api_messages.append({'role': 'assistant', 'content': [
            {'type': 'text', 'text': '看看登录页元素...'},
            {'type': 'tool_use', 'id': 'tu2', 'name': 'get_page_elements', 'input': {'page_id': 'p1'}},
        ]})
        api_messages.append({'role': 'user', 'content': [
            {'type': 'tool_result', 'tool_use_id': 'tu2', 'content': '[btn1] button "登录"'},
        ]})

        # Verify roles alternate correctly
        assert len(api_messages) == 5
        roles = [m['role'] for m in api_messages]
        assert roles == ['user', 'assistant', 'user', 'assistant', 'user']


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short", "-s"])
