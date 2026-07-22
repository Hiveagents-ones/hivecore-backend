# -*- coding: utf-8 -*-
"""Tail anchors against qwen tool-call drift in the acceptance chain.

qwen probabilistically stops on its last tool call without emitting a
closing message; an explicit "the last step must be X" instruction at the
prompt tail eliminates it (ablation 3/6 → 0/6, memory
roundtable_0_chars_rca; shipped on peer queries in commit 35e1cc18).

These guards assert the anchor sentences are present in the prompt-building
source of the two forced-tool_use extractors and the two validation runners
so a refactor cannot silently drop them.
"""
import inspect

from orchestration._acceptance import AcceptanceValidator


def _src(method_name: str) -> str:
    return inspect.getsource(getattr(AcceptanceValidator, method_name))


def test_extract_api_results_prompt_anchors_tool_use():
    src = _src("_extract_api_results")
    assert "唯一允许的结束方式" in src
    assert "api_results" in src


def test_extract_ux_verdict_prompt_anchors_tool_use():
    src = _src("_extract_ux_verdict")
    assert "唯一允许的结束方式" in src
    assert "ux_verdict" in src


def test_api_validation_runner_anchors_prose_report_tail():
    src = _src("_run_api_validation")
    assert "不得以工具调用" in src
    assert "作为最后一步" in src


def test_ux_validation_runner_anchors_prose_report_tail():
    src = _src("_run_ux_validation")
    assert "不得以工具调用" in src
    assert "作为最后一步" in src
    # v113 protocol prefix must remain intact (prepended, so the anchor is
    # still the true tail).
    assert "v113 UX 验收协议硬约束" in src
