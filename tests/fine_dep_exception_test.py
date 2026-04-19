"""Unit tests for v106 fine-dep observability helpers."""

import asyncio

from orchestration.container_orchestrator import (
    _fine_dep_exception_summary,
    _should_skip_fine_dep,
)


def test_summary_includes_class_name():
    exc = TimeoutError()
    s = _fine_dep_exception_summary(exc)
    assert "TimeoutError" in s
    assert "<empty>" in s


def test_summary_includes_message():
    exc = ValueError("bad payload")
    s = _fine_dep_exception_summary(exc)
    assert "ValueError" in s
    assert "bad payload" in s


def test_summary_handles_empty_str_exception():
    class SilentExc(Exception):
        def __str__(self):
            return ""
    s = _fine_dep_exception_summary(SilentExc())
    assert "SilentExc" in s
    assert "<empty>" in s


def test_summary_caps_long_message():
    exc = RuntimeError("x" * 500)
    s = _fine_dep_exception_summary(exc)
    assert "RuntimeError" in s
    assert len(s) < 260


def test_summary_asyncio_timeout():
    exc = asyncio.TimeoutError()
    s = _fine_dep_exception_summary(exc)
    assert "TimeoutError" in s


def test_skip_when_no_subtasks():
    assert _should_skip_fine_dep([], ["peer1"]) is True


def test_skip_when_only_one_subtask():
    assert _should_skip_fine_dep([{"id": "t1"}], ["peer1"]) is True


def test_skip_when_two_subtasks():
    st = [{"id": "t1"}, {"id": "t2"}]
    assert _should_skip_fine_dep(st, ["peer1"]) is True


def test_skip_when_no_peers():
    st = [{"id": "t1"}, {"id": "t2"}, {"id": "t3"}]
    assert _should_skip_fine_dep(st, []) is True


def test_no_skip_when_three_subtasks_and_peer():
    st = [{"id": "t1"}, {"id": "t2"}, {"id": "t3"}]
    assert _should_skip_fine_dep(st, ["peer1"]) is False


def test_no_skip_when_six_subtasks_and_peer():
    st = [{"id": f"t{i}"} for i in range(6)]
    assert _should_skip_fine_dep(st, ["p1", "p2"]) is False
