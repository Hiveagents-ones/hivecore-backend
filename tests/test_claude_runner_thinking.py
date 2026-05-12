"""Test B+ T2: claude_runner extracts thinking block as fallback
when text block is empty (qwen3.5-plus drift mitigation).

Verifies the static parser _extract_text_from_stream_json:
- text block present → use text (clean output, no thinking pollution)
- text empty + thinking present → fallback to thinking with prefix
- both present → text only (正常情况, qwen 默认输出双 block)
"""
import os
import sys
import pytest

# Make claude_runner importable from deploy/agent (relative path so it
# works in CI and on other dev machines).
sys.path.insert(0, os.path.join(
    os.path.dirname(__file__), "..", "..", "deploy", "agent"
))


def test_extract_text_only():
    """正常: text block 有内容, 干净抽 text."""
    from claude_runner import _extract_text_from_stream_json

    raw = '\n'.join([
        '{"type": "assistant", "message": {"content": ['
        '{"type": "text", "text": "Hello world"}'
        ']}}',
    ])
    assert _extract_text_from_stream_json(raw) == "Hello world"


def test_extract_thinking_fallback_when_text_empty():
    """drift: 只有 thinking block 没 text → 用 thinking 兜底."""
    from claude_runner import _extract_text_from_stream_json

    raw = '\n'.join([
        '{"type": "assistant", "message": {"content": ['
        '{"type": "thinking", "thinking": "Let me reason about this..."}'
        ']}}',
    ])
    result = _extract_text_from_stream_json(raw)
    assert "[thinking-only fallback]" in result
    assert "Let me reason about this..." in result


def test_extract_text_preferred_over_thinking():
    """text 优先: 两 block 都有时, 只用 text (避免冗长 thinking 污染)."""
    from claude_runner import _extract_text_from_stream_json

    raw = '\n'.join([
        '{"type": "assistant", "message": {"content": ['
        '{"type": "thinking", "thinking": "Internal reasoning..."},'
        '{"type": "text", "text": "Final answer"}'
        ']}}',
    ])
    result = _extract_text_from_stream_json(raw)
    assert result == "Final answer"
    assert "Internal reasoning" not in result


def test_extract_empty_when_both_empty():
    """没 text 没 thinking → 空字符串 (维持现有行为)."""
    from claude_runner import _extract_text_from_stream_json

    raw = '\n'.join([
        '{"type": "assistant", "message": {"content": ['
        '{"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}'
        ']}}',
    ])
    assert _extract_text_from_stream_json(raw) == ""
