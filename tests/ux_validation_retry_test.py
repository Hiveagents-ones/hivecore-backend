"""Tests for the three-state retry logic in ``_run_ux_validation``.

A crashed UX runner (non-zero return_code) must trigger a checkpoint
retry (up to 2x); exhausting the retries marks the measurement invalid
(``self._ux_measurement_valid = False``) rather than returning a
truncated report as if it were a real UX failure.
"""
import sys
import types

import pytest

from orchestration._acceptance import AcceptanceValidator


class _FakeResult:
    def __init__(self, return_code=0, turn_count=3, text="ok"):
        self.return_code = return_code
        self.turn_count = turn_count
        self.text = text
        self.tool_history = []
        self.usage = {}


class _FakeRunner:
    """Yields a queued sequence of results across successive run() calls."""

    def __init__(self, results):
        self._results = list(results)
        self.calls = []

    def __call__(self, *a, **kw):  # ClaudeRunner(sse=...) constructor
        return self

    async def run(self, prompt, **kw):
        self.calls.append(prompt)
        if self._results:
            return self._results.pop(0)
        return _FakeResult()


class _NullSSE:
    def on_agent_status(self, *a, **kw):
        pass

    def on_progress(self, *a, **kw):
        pass


def _make_validator(runner):
    """Bare validator wired with a fake claude_runner module + stubs."""
    fake_mod = types.ModuleType("claude_runner")
    fake_mod.ClaudeRunner = runner
    sys.modules["claude_runner"] = fake_mod

    v = object.__new__(AcceptanceValidator)
    v.sse = _NullSSE()
    v.requirement = "demo requirement"
    v._service_url = "http://localhost:3000"
    v._all_service_urls = [{"name": "web", "url": "http://localhost:3000"}]
    v._raw_manifests = []
    v.current_inner_round = 0
    v.workspace = types.SimpleNamespace(repo_dir="/tmp")
    # Instance-level stubs shadowing real methods.
    v._build_cli_mcp_config = lambda phase="": "{}"
    v._capture_screenshots_from_evt = lambda *a, **kw: None
    return v


@pytest.mark.asyncio
async def test_healthy_run_keeps_measurement_valid():
    runner = _FakeRunner([_FakeResult(return_code=0, turn_count=5)])
    v = _make_validator(runner)
    await v._run_ux_validation({}, "web", "reqs", "prep")
    assert v._ux_measurement_valid is True
    assert len(runner.calls) == 1  # no retry


@pytest.mark.asyncio
async def test_crash_then_recover_retries_and_stays_valid():
    runner = _FakeRunner([
        _FakeResult(return_code=-2, turn_count=4, text="✅ 首页 通过"),
        _FakeResult(return_code=0, turn_count=6, text="ok"),
    ])
    v = _make_validator(runner)
    await v._run_ux_validation({}, "web", "reqs", "prep")
    assert v._ux_measurement_valid is True
    assert len(runner.calls) == 2  # one retry
    # The retry prompt carried the checkpoint prefix.
    assert "断点续验" in runner.calls[1]


@pytest.mark.asyncio
async def test_persistent_crash_exhausts_retries_and_marks_invalid():
    runner = _FakeRunner([
        _FakeResult(return_code=-2, turn_count=1, text="✅ 首页 通过"),
        _FakeResult(return_code=-2, turn_count=1, text="✅ 首页 通过"),
        _FakeResult(return_code=-2, turn_count=1, text="✅ 首页 通过"),
    ])
    v = _make_validator(runner)
    await v._run_ux_validation({}, "web", "reqs", "prep")
    assert v._ux_measurement_valid is False
    assert v._ux_measurement_invalid_reason
    # initial run + 2 retries.
    assert len(runner.calls) == 3
