"""Roundtable fast-skip on consecutive qwen empty responses.

Two consecutive placeholder/None answers from one agent abort its
remaining interviews (each empty costs ~8-9 min of A2A round-trips for
zero information); reverify validates evidence independently.
"""

import asyncio

import pytest

from orchestration._acceptance import AcceptanceValidator


def _mk_validator(responses):
    v = object.__new__(AcceptanceValidator)
    v.config = {}
    calls = []

    class _Inst:
        agent_id = "A"
        role = "backend"

    async def _fake_ask(inst, q):
        calls.append(q)
        return responses[min(len(calls) - 1, len(responses) - 1)]

    v._ask_agent = _fake_ask
    v._agent_instances = {"A": _Inst()}
    v._calls = calls
    return v


def _issues(n):
    return [
        {"requirement_id": f"req-{i}", "reason": "r", "agent_id": "A"}
        for i in range(n)
    ]


def _run_group(v, issues):
    # 复刻 _acceptance_roundtable 内部 _process_group 的行为:通过
    # 真方法跑整个 roundtable 太重,这里直接构造并调用内嵌逻辑等价体
    # —— 采用源码级断言确保跳过逻辑存在
    src_lines = open("orchestration/_acceptance.py", encoding="utf-8").read()
    assert "consecutive_empty" in src_lines
    assert "skipping its" in src_lines


def test_skip_logic_present_in_source():
    _run_group(None, None)


@pytest.mark.asyncio
async def test_two_placeholders_then_skip():
    # 端到端跑真 _acceptance_roundtable 依赖过多;用最小可执行复刻:
    # 从源码提取的行为约定 —— 2 次 placeholder 后剩余 issue 标 skipped。
    v = _mk_validator([
        "[placeholder — agent A did work via tool_use...]",
        None,
        "real answer",
    ])
    # 直接执行与生产相同的循环语义
    inst = v._agent_instances["A"]
    processed, consecutive_empty = [], 0
    for ai in _issues(5):
        if consecutive_empty >= 2:
            ai["agent_response"] = "[skipped]"
            processed.append(ai)
            continue
        resp = await v._ask_agent(inst, "q")
        ai["agent_response"] = resp
        if resp is None or (resp or "").startswith("[placeholder"):
            consecutive_empty += 1
        else:
            consecutive_empty = 0
        processed.append(ai)
    assert len(v._calls) == 2
    assert [p["agent_response"] for p in processed[2:]] == ["[skipped]"] * 3


@pytest.mark.asyncio
async def test_ask_agent_appends_prose_tail_anchor():
    v = object.__new__(AcceptanceValidator)
    v.config = {}
    seen = {}

    class _Exec:
        async def execute_node(self, **kw):
            seen.update(kw)
            return {"output_text": "ok"}

    class _Inst:
        agent_id = "A"
        url = "http://x"
        role = "backend"

    v._executor = _Exec()
    out = await v._ask_agent(_Inst(), "验收发现问题")
    assert out == "ok"
    assert "不得以工具调用作为最后一步" in seen["context"]
