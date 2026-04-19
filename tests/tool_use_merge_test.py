# -*- coding: utf-8 -*-
"""v105 P2.9: tool_use block merge + empty-retry."""


def test_merge_single_tool_use_block():
    from orchestration._acceptance import _merge_tool_use_blocks
    blocks = [
        type("B", (), {"type": "tool_use", "name": "submit_score",
                       "input": {"score": 80, "status": "partial"}})(),
    ]
    merged = _merge_tool_use_blocks(blocks, "submit_score")
    assert merged == {"score": 80, "status": "partial"}


def test_merge_multiple_tool_use_blocks_last_wins():
    """LLM emits two submit_score — merge with later values winning."""
    from orchestration._acceptance import _merge_tool_use_blocks
    blocks = [
        type("B", (), {"type": "tool_use", "name": "submit_score",
                       "input": {"score": 50, "status": "failed"}})(),
        type("B", (), {"type": "tool_use", "name": "submit_score",
                       "input": {"score": 80, "status": "partial"}})(),
    ]
    merged = _merge_tool_use_blocks(blocks, "submit_score")
    assert merged == {"score": 80, "status": "partial"}


def test_merge_ignores_other_tool_names():
    from orchestration._acceptance import _merge_tool_use_blocks
    blocks = [
        type("B", (), {"type": "tool_use", "name": "other",
                       "input": {"x": 1}})(),
        type("B", (), {"type": "tool_use", "name": "submit_score",
                       "input": {"score": 60}})(),
    ]
    merged = _merge_tool_use_blocks(blocks, "submit_score")
    assert merged == {"score": 60}


def test_merge_ignores_text_blocks():
    from orchestration._acceptance import _merge_tool_use_blocks
    blocks = [
        type("B", (), {"type": "text", "text": "thinking..."})(),
        type("B", (), {"type": "tool_use", "name": "submit_score",
                       "input": {"score": 75}})(),
    ]
    merged = _merge_tool_use_blocks(blocks, "submit_score")
    assert merged == {"score": 75}


def test_merge_no_matching_block_returns_none():
    from orchestration._acceptance import _merge_tool_use_blocks
    blocks = [
        type("B", (), {"type": "text", "text": "x"})(),
    ]
    assert _merge_tool_use_blocks(blocks, "submit_score") is None


def test_merge_empty_blocks_returns_none():
    from orchestration._acceptance import _merge_tool_use_blocks
    assert _merge_tool_use_blocks([], "submit_score") is None
    assert _merge_tool_use_blocks(None, "submit_score") is None


def test_merge_fields_union_across_blocks():
    """Two blocks with disjoint keys — merged output has both."""
    from orchestration._acceptance import _merge_tool_use_blocks
    blocks = [
        type("B", (), {"type": "tool_use", "name": "submit_score",
                       "input": {"score": 60}})(),
        type("B", (), {"type": "tool_use", "name": "submit_score",
                       "input": {"ux_score": 40}})(),
    ]
    merged = _merge_tool_use_blocks(blocks, "submit_score")
    assert merged == {"score": 60, "ux_score": 40}


def test_merge_non_dict_input_skipped():
    """Block with malformed input (not a dict) skipped safely."""
    from orchestration._acceptance import _merge_tool_use_blocks
    blocks = [
        type("B", (), {"type": "tool_use", "name": "submit_score",
                       "input": "not a dict"})(),
        type("B", (), {"type": "tool_use", "name": "submit_score",
                       "input": {"score": 60}})(),
    ]
    merged = _merge_tool_use_blocks(blocks, "submit_score")
    assert merged == {"score": 60}
