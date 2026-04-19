# -*- coding: utf-8 -*-
"""v108 T7 — cross-agent action items → collaborative flag + Manager decompose.

When a single action item's ``affected_files`` map to multiple different
agents, we must NOT split the item into N independent sub-items — that
risks a half-done state (one side fixes, the other doesn't, overall
delivery still broken).  Instead the item gets a ``collaborative: True``
marker + ``involved_agents`` list, and the R2 Manager synthesis prompt
contains explicit instructions to decompose it into leader / follower
subtasks with fine_dep ordering.
"""

from __future__ import annotations


# ------------------------------------------------------------------
# _route_action_item: single-owner vs multi-owner routing
# ------------------------------------------------------------------


def test_single_owner_no_collaborative_flag() -> None:
    """One agent owns all affected files → single-owner routing, no flag."""
    from orchestration._acceptance import _route_action_item
    item = _route_action_item(
        {"affected_files": ["fe/a.ts"], "owner": "frontend"},
        {"fe/a.ts": "a1"},
        ["a1", "a2"],
    )
    assert item.get("collaborative") is not True
    assert item["owner_agent"] == "a1"
    assert "involved_agents" not in item
    # Original fields preserved.
    assert item["affected_files"] == ["fe/a.ts"]


def test_multi_owner_marked_collaborative() -> None:
    """Files owned by 2 different agents → single item, collaborative flag."""
    from orchestration._acceptance import _route_action_item
    item = _route_action_item(
        {"affected_files": ["fe/a.ts", "be/b.py"]},
        {"fe/a.ts": "a1", "be/b.py": "a2"},
        ["a1", "a2"],
    )
    assert item["collaborative"] is True
    assert item["involved_agents"] == ["a1", "a2"]
    # Multi-owner items do NOT carry the single-owner field —
    # Manager R2 synthesis is the one that picks the leader.
    assert "owner_agent" not in item
    # Must be a single dict (not split into 2 items).
    assert isinstance(item, dict)


def test_multi_owner_involved_agents_sorted() -> None:
    """involved_agents is sorted for deterministic Manager prompts."""
    from orchestration._acceptance import _route_action_item
    item = _route_action_item(
        {
            "affected_files": ["be/b.py", "fe/a.ts", "ui/c.css"],
        },
        {
            "be/b.py": "zebra-agent",
            "fe/a.ts": "alpha-agent",
            "ui/c.css": "mike-agent",
        },
        ["alpha-agent", "mike-agent", "zebra-agent"],
    )
    assert item["collaborative"] is True
    assert item["involved_agents"] == [
        "alpha-agent", "mike-agent", "zebra-agent",
    ]


def test_single_owner_from_round_robin_still_not_collaborative() -> None:
    """Last-resort round-robin picks exactly 1 agent → no collaborative flag."""
    from orchestration._acceptance import _route_action_item
    item = _route_action_item(
        {},  # no files, no owner
        {},
        ["a1"],
    )
    # 1 owner from round-robin → single-owner routing
    assert item.get("collaborative") is not True
    assert item["owner_agent"] == "a1"


# ------------------------------------------------------------------
# Manager R2 prompt: collaborative instruction wording
# ------------------------------------------------------------------


def test_manager_r2_collaborative_instruction_present() -> None:
    """The constant the consensus prompt appends must mention collaborative,
    leader, follower, and fine_dep."""
    from orchestration.container_orchestrator import (
        _MANAGER_R2_COLLABORATIVE_INSTRUCTION,
    )
    text = _MANAGER_R2_COLLABORATIVE_INSTRUCTION.lower()
    assert "collaborative" in text
    assert "leader" in text
    assert "follower" in text
    # Must mention the dep field name so Manager knows the hand-off channel.
    assert "fine_dep" in _MANAGER_R2_COLLABORATIVE_INSTRUCTION


def test_manager_r2_prompt_mentions_ask_peer() -> None:
    """Leader handshake relies on ask_peer A2A; Manager must know."""
    from orchestration.container_orchestrator import (
        _MANAGER_R2_COLLABORATIVE_INSTRUCTION,
    )
    assert "ask_peer" in _MANAGER_R2_COLLABORATIVE_INSTRUCTION


# ------------------------------------------------------------------
# _build_action_items integration — no more fullstack bucket
# ------------------------------------------------------------------


def test_build_action_items_emits_collaborative_for_multi_owner() -> None:
    """End-to-end: per-req failure whose files span 2 agents ends up as
    one collaborative item rather than a fullstack-bucket row."""
    from orchestration._acceptance import AcceptanceValidator
    acceptance: dict = {
        "per_requirement": {
            "req-1": {
                "score": 0.2,
                "passed": False,
                "reason": "端到端链路不通",
                "affected_files": ["fe/App.tsx", "be/views.py"],
            },
        },
    }
    ownership_map = {"fe/App.tsx": "a1", "be/views.py": "a2"}
    active_agents = [
        {"agent_id": "a1", "role": "frontend"},
        {"agent_id": "a2", "role": "backend"},
    ]
    AcceptanceValidator._build_action_items(
        acceptance,
        ux_report="",
        api_report="",
        ownership_map=ownership_map,
        active_agents=active_agents,
    )
    items = acceptance["action_items"]
    # Flatten to find the requirement_fail item.
    all_items = [
        it for lst in items.values() for it in lst
    ]
    req_fail = [
        it for it in all_items if it.get("type") == "requirement_fail"
    ]
    assert req_fail, "requirement_fail item missing"
    assert any(it.get("collaborative") is True for it in req_fail)
    collab = next(it for it in req_fail if it.get("collaborative"))
    assert set(collab["involved_agents"]) == {"a1", "a2"}


def test_build_action_items_single_owner_no_collaborative() -> None:
    """Per-req failure with files owned by 1 agent → owner_agent set, no flag."""
    from orchestration._acceptance import AcceptanceValidator
    acceptance: dict = {
        "per_requirement": {
            "req-1": {
                "score": 0.2,
                "passed": False,
                "reason": "前端路由缺失",
                "affected_files": ["fe/App.tsx", "fe/routes.ts"],
            },
        },
    }
    ownership_map = {"fe/App.tsx": "a1", "fe/routes.ts": "a1"}
    AcceptanceValidator._build_action_items(
        acceptance,
        ux_report="",
        api_report="",
        ownership_map=ownership_map,
        active_agents=["a1", "a2"],
    )
    items = acceptance["action_items"]
    all_items = [it for lst in items.values() for it in lst]
    req_fail = [
        it for it in all_items if it.get("type") == "requirement_fail"
    ]
    assert req_fail
    for it in req_fail:
        assert it.get("collaborative") is not True
        assert it.get("owner_agent") == "a1"


def test_build_action_items_still_works_without_ownership_map() -> None:
    """Backward compat: old callers pass no kwargs → no crash, no collab flag."""
    from orchestration._acceptance import AcceptanceValidator
    acceptance: dict = {
        "per_requirement": {
            "req-1": {
                "score": 0.3,
                "passed": False,
                "reason": "some failure",
            },
        },
    }
    # Legacy call — no ownership_map / active_agents kwargs.
    AcceptanceValidator._build_action_items(
        acceptance, ux_report="", api_report="",
    )
    items = acceptance["action_items"]
    assert isinstance(items, dict)
    all_items = [it for lst in items.values() for it in lst]
    # When no routing info available, items should NOT be flagged
    # collaborative (we can't know who's involved).
    for it in all_items:
        assert it.get("collaborative") is not True
