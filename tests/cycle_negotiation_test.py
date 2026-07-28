# -*- coding: utf-8 -*-
"""Unit tests for the circular-dependency roundtable negotiation.

Covers the three standard exits (contract-first / split / accept), the
unparseable-reply fallback to mechanical cut, and the module-level
helpers that apply exits to plan data.
"""
from __future__ import annotations

import asyncio
import logging

import pytest

from orchestration.container_orchestrator import (
    _apply_negotiation_exit,
    _build_cycle_negotiation_prompt,
    _inject_contract_hint,
    _make_cycle_negotiation_tool,
    _merge_subtasks,
    _negotiate_cycles,
    _node_agent,
    _node_task_desc,
    _parse_negotiation_exit,
    _remove_agent_deps_to_peer,
)

_LOG = logging.getLogger("cycle_negotiation_test")


def _plans():
    """Two agents in a mutual 2-cycle A→B and B→A."""
    return {
        "Agent-A-1": {
            "subtasks": [
                {"id": "ta", "description": "构建订单页", "files": ["a.py"]},
            ],
            "_fine_deps": [
                {"my_task": "ta", "depends_on": "Agent-B-1/tb",
                 "reason": "need orders api"},
            ],
        },
        "Agent-B-1": {
            "subtasks": [
                {"id": "tb", "description": "实现订单接口", "files": ["b.py"]},
            ],
            "_fine_deps": [
                {"my_task": "tb", "depends_on": "Agent-A-1/ta",
                 "reason": "need page shape"},
            ],
        },
    }


# ── module-level helpers ─────────────────────────────────────────────


def test_node_agent_and_desc():
    assert _node_agent("Agent-A-1/ta") == "Agent-A-1"
    assert _node_agent("bare") == "bare"
    plans = _plans()
    assert _node_task_desc("Agent-A-1/ta", plans) == "构建订单页"
    assert _node_task_desc("Agent-A-1/missing", plans) == ""


def test_parse_negotiation_exit():
    assert _parse_negotiation_exit(None) is None
    assert _parse_negotiation_exit("nope") is None
    assert _parse_negotiation_exit({"exit": "bogus"}) is None
    ok = _parse_negotiation_exit(
        {"exit": "contract-first", "endpoint": "GET /orders"},
    )
    assert ok["exit"] == "contract-first"
    assert ok["endpoint"] == "GET /orders"
    assert ok["new_subtasks"] == []


def test_remove_agent_deps_to_peer_fuzzy():
    plans = _plans()
    # peer given in a different trailing-digit form still matches
    # (canonicalize strips trailing digits + lowercases)
    removed = _remove_agent_deps_to_peer(plans, "Agent-A-1", "Agent-B-9")
    assert removed == 1
    assert plans["Agent-A-1"]["_fine_deps"] == []


def test_merge_subtasks_dedup():
    plan = {"subtasks": [{"id": "x"}]}
    added = _merge_subtasks(
        plan, [{"id": "x"}, {"id": "y"}, "junk", {"id": "z"}],
    )
    assert added == 2
    assert {s["id"] for s in plan["subtasks"]} == {"x", "y", "z"}


def test_inject_contract_hint():
    plans = _plans()
    _inject_contract_hint(plans, "Agent-B-1", "GET /orders")
    assert "契约先行" in plans["Agent-B-1"]["subtasks"][0]["description"]
    assert "GET /orders" in plans["Agent-B-1"]["subtasks"][0]["description"]


def test_apply_exit_accept():
    plans = _plans()
    out = _apply_negotiation_exit(
        plans, "Agent-A-1", "Agent-B-1", {"exit": "accept"},
    )
    assert out == "negotiated-accept"
    assert plans["Agent-A-1"]["_fine_deps"] == []


def test_apply_exit_no_edge_returns_none():
    plans = _plans()
    plans["Agent-A-1"]["_fine_deps"] = []
    out = _apply_negotiation_exit(
        plans, "Agent-A-1", "Agent-B-1", {"exit": "accept"},
    )
    assert out is None


def test_negotiation_tool_schema():
    tool = _make_cycle_negotiation_tool()
    assert tool["name"] == "submit_negotiation"
    enum = tool["input_schema"]["properties"]["exit"]["enum"]
    assert enum == ["contract-first", "split", "accept"]
    new_subtask = tool["input_schema"]["properties"]["new_subtasks"][
        "items"
    ]
    assert {"target_service", "deployment_effect"}.issubset(
        set(new_subtask["required"]),
    )


def test_build_prompt_contains_edges():
    p = _build_cycle_negotiation_prompt(
        "Agent-A-1/ta", "Agent-B-1/tb", "构建订单页", "实现订单接口",
        "Agent-B-1",
    )
    assert "Agent-A-1/ta" in p and "Agent-B-1/tb" in p
    assert "contract-first" in p and "split" in p and "accept" in p


# ── _negotiate_cycles orchestration (mocked replies) ─────────────────


def _run(coro):
    return asyncio.run(coro)


def test_negotiate_contract_first():
    plans = _plans()
    edges = [("Agent-A-1/ta", "Agent-B-1/tb")]

    async def neg(agent_id, prompt):
        if agent_id == "Agent-A-1":
            return {"exit": "contract-first", "endpoint": "GET /orders"}
        return None

    resolved = _run(_negotiate_cycles(edges, plans, neg, _LOG))
    assert resolved == {("Agent-A-1/ta", "Agent-B-1/tb")}
    # A dropped its edge to B; B got a contract hint.
    assert plans["Agent-A-1"]["_fine_deps"] == []
    assert "契约先行" in plans["Agent-B-1"]["subtasks"][0]["description"]


def test_negotiate_split():
    plans = _plans()
    edges = [("Agent-A-1/ta", "Agent-B-1/tb")]

    async def neg(agent_id, prompt):
        if agent_id == "Agent-A-1":
            return {
                "exit": "split",
                "new_subtasks": [
                    {"id": "ta-nodep", "description": "订单页静态骨架"},
                ],
            }
        return None

    resolved = _run(_negotiate_cycles(edges, plans, neg, _LOG))
    assert resolved == {("Agent-A-1/ta", "Agent-B-1/tb")}
    assert plans["Agent-A-1"]["_fine_deps"] == []
    ids = {s["id"] for s in plans["Agent-A-1"]["subtasks"]}
    assert "ta-nodep" in ids


def test_negotiate_accept_via_peer():
    """First agent yields nothing usable; peer accepts and breaks it."""
    plans = _plans()
    edges = [("Agent-A-1/ta", "Agent-B-1/tb")]

    async def neg(agent_id, prompt):
        if agent_id == "Agent-A-1":
            return None  # unparseable / no exit
        return {"exit": "accept"}

    resolved = _run(_negotiate_cycles(edges, plans, neg, _LOG))
    assert resolved == {("Agent-A-1/ta", "Agent-B-1/tb")}
    # B dropped its edge to A.
    assert plans["Agent-B-1"]["_fine_deps"] == []


def test_negotiate_unparseable_fallback():
    plans = _plans()
    edges = [("Agent-A-1/ta", "Agent-B-1/tb")]

    async def neg(agent_id, prompt):
        return None  # both sides unparseable

    resolved = _run(_negotiate_cycles(edges, plans, neg, _LOG))
    assert resolved == set()  # nothing resolved → mechanical cut fallback
    # Edges untouched by negotiation.
    assert plans["Agent-A-1"]["_fine_deps"]
    assert plans["Agent-B-1"]["_fine_deps"]


def test_negotiate_call_exception_fallback():
    plans = _plans()
    edges = [("Agent-A-1/ta", "Agent-B-1/tb")]

    async def neg(agent_id, prompt):
        raise RuntimeError("llm down")

    resolved = _run(_negotiate_cycles(edges, plans, neg, _LOG))
    assert resolved == set()


def test_negotiate_intra_agent_skipped():
    plans = {"Agent-A-1": {"subtasks": [], "_fine_deps": []}}
    edges = [("Agent-A-1/t1", "Agent-A-1/t2")]
    calls = []

    async def neg(agent_id, prompt):
        calls.append(agent_id)
        return {"exit": "accept"}

    resolved = _run(_negotiate_cycles(edges, plans, neg, _LOG))
    assert resolved == set()
    assert calls == []  # intra-agent cycle never negotiated


def test_negotiate_budget_one_call_each():
    """When the first agent resolves, the peer is not called."""
    plans = _plans()
    edges = [("Agent-A-1/ta", "Agent-B-1/tb")]
    calls = []

    async def neg(agent_id, prompt):
        calls.append(agent_id)
        return {"exit": "accept"}

    _run(_negotiate_cycles(edges, plans, neg, _LOG))
    assert calls == ["Agent-A-1"]  # peer skipped once actor resolved
