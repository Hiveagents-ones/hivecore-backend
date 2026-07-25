# -*- coding: utf-8 -*-
"""Prompt-hardening assertions for acceptance sub-validators (round 12cfc381).

Two residual defects escaped a 97% round and were only caught manually:

- A write endpoint answered ``{"success": true}`` while the read
  endpoint's envelope for the same resource diverged; api-validation
  never re-read the resource after mutating calls, and contract-check
  only matches path/method. Fix: a mandatory "write-then-read
  consistency" section in the api-validation prompt.
- A thumbnail fell back to a non-existent placeholder path; asset
  integrity was only enforced for content images. Fix: a full-page
  asset-integrity section (every ``img``, any ``naturalWidth==0``)
  plus a "suspected test residue" listing rule in the UX prompt.

Both fixes are prompt-text additions built inline inside
``AcceptanceValidator._run_api_validation`` and
``AcceptanceValidator._run_ux_validation``. The tests capture the
final prompt handed to the runner by stubbing the lazily-imported
``claude_runner`` module and driving each method with a minimal fake
``self`` (``AcceptanceValidator.__new__`` + attribute stubs).
"""
import asyncio
import sys
import types
from types import SimpleNamespace

import pytest

from orchestration._acceptance import AcceptanceValidator


class _FakeRunResult:
    """Minimal stand-in for the runner result consumed by the callers."""

    def __init__(self) -> None:
        self.text = "报告"
        self.usage = {}
        self.return_code = 0
        self.turn_count = 1
        self.tool_history = []


def _install_fake_claude_runner(monkeypatch, captured: list) -> None:
    """Install a stub ``claude_runner`` module into ``sys.modules``.

    Args:
        monkeypatch (`pytest.MonkeyPatch`):
            The active monkeypatch fixture, used so the stub is
            removed after the test.
        captured (`list`):
            Output list; every prompt passed to ``ClaudeRunner.run``
            is appended to it.
    """
    mod = types.ModuleType("claude_runner")

    class ClaudeRunner:
        def __init__(self, sse=None) -> None:
            self._sse = sse

        async def run(self, prompt, **kwargs):
            captured.append(prompt)
            return _FakeRunResult()

    mod.ClaudeRunner = ClaudeRunner
    monkeypatch.setitem(sys.modules, "claude_runner", mod)


def _make_validator() -> AcceptanceValidator:
    """Build a minimal fake validator without running ``__init__``.

    Returns:
        `AcceptanceValidator`:
            An instance carrying only the attributes the two prompt
            builders touch; helper methods that would hit external
            state are shadowed with instance-level stubs.
    """
    v = AcceptanceValidator.__new__(AcceptanceValidator)
    v.sse = SimpleNamespace(on_agent_status=lambda *a, **k: None)
    v.current_inner_round = 1
    v.requirement = "构建一个带清单管理的示例应用"
    v._all_service_urls = []
    v._service_url = "http://localhost:8000"
    v._raw_manifests = []
    v._shared_dir = ""
    v.workspace = SimpleNamespace(repo_dir="/tmp")
    # Instance attributes shadow the class methods (external state).
    v._load_contracts_section = lambda max_chars=4000: ""
    v._build_cli_mcp_config = lambda phase="acceptance": "{}"
    return v


@pytest.fixture()
def api_prompt(monkeypatch) -> str:
    """The exact prompt ``_run_api_validation`` hands to the runner."""
    captured: list = []
    _install_fake_claude_runner(monkeypatch, captured)
    v = _make_validator()
    asyncio.run(v._run_api_validation(
        {}, "web 应用", "- [req-1] 条目的增删改查", "",
    ))
    assert len(captured) == 1
    return captured[0]


@pytest.fixture()
def ux_prompt(monkeypatch) -> str:
    """The exact prompt ``_run_ux_validation`` hands to the runner."""
    captured: list = []
    _install_fake_claude_runner(monkeypatch, captured)
    v = _make_validator()
    asyncio.run(v._run_ux_validation(
        {}, "web 应用", "- [req-1] 条目的增删改查", "",
    ))
    assert len(captured) == 1
    return captured[0]


# ---------------------------------------------------------------------------
# A1: api-validation write-then-read consistency
# ---------------------------------------------------------------------------


def test_api_prompt_has_write_readback_section(api_prompt):
    assert "写后重读一致性" in api_prompt
    assert "GET 重读" in api_prompt


def test_api_prompt_fails_unconfirmed_success_envelope(api_prompt):
    # A bare success confirmation whose state did not change must fail
    # the endpoint and be flagged with the exact report label.
    assert '{"success": true}' in api_prompt
    assert "写后读不一致" in api_prompt
    assert "判定失败" in api_prompt


def test_api_prompt_reports_envelope_divergence(api_prompt):
    # Write/read envelope divergence for the same resource must be
    # listed for the frontend to reconcile.
    assert "写接口响应体与读接口" in api_prompt
    assert "供前端对照" in api_prompt


def test_api_prompt_keeps_existing_write_protocol(api_prompt):
    # Guard: the new section extends, not replaces, sections 6/7.
    assert "写操作隔离协议" in api_prompt
    assert "写操作台账" in api_prompt


# ---------------------------------------------------------------------------
# A2: UX asset integrity (all pages) + suspected test residue
# ---------------------------------------------------------------------------


def test_ux_prompt_has_full_page_asset_integrity(ux_prompt):
    assert "资源完整性" in ux_prompt
    assert "naturalWidth==0" in ux_prompt
    assert "不限于内容图" in ux_prompt
    assert "browser_evaluate" in ux_prompt


def test_ux_prompt_grades_content_vs_non_content(ux_prompt):
    assert "内容图 broken = 对应需求判 fail" in ux_prompt
    assert "非内容图 broken = UX 扣分项" in ux_prompt


def test_ux_prompt_treats_missing_placeholder_as_broken(ux_prompt):
    # A fallback that references a non-existent placeholder file path
    # counts as broken.
    assert "/placeholder-*.jpg" in ux_prompt
    assert "视同 broken" in ux_prompt


def test_ux_prompt_lists_suspected_test_residue(ux_prompt):
    assert "疑似测试残留" in ux_prompt
    assert "疑似测试残留待清理" in ux_prompt
    # Listing is advisory: it must not deduct points directly.
    assert "不直接扣分" in ux_prompt


def test_ux_prompt_allows_browser_evaluate(ux_prompt):
    # The integrity check mandates browser_evaluate, so the allow-list
    # in the hard-rules section must include it.
    assert "browser_select_option、browser_evaluate" in ux_prompt


def test_ux_prompt_keeps_route_convention(ux_prompt):
    # Guard: new sections are appended after, not instead of, the
    # existing route-testing convention.
    assert "路由测试约定" in ux_prompt
