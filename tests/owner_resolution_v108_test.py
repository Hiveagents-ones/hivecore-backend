# -*- coding: utf-8 -*-
"""v108 T6 — owner resolution never falls through to fullstack.

The new resolver ``_resolve_owners`` returns ``list[str]`` of agent_ids
with a 4-tier priority chain:

1. Exact match on rdata.affected_files via ownership_map
2. Prefix / pattern match against ownership_map keys
3. rdata.owner role → first active agent with matching role
4. Round-robin over active agents (last resort)

Never returns an empty list; never returns the string ``"fullstack"``.
"""


def test_single_owner_from_affected_files():
    """Tier 1 — exact file match picks the unique agent."""
    from orchestration._acceptance import _resolve_owners
    ownership = {"frontend/src/App.tsx": "agent-1"}
    rdata = {"affected_files": ["frontend/src/App.tsx"]}
    assert _resolve_owners(rdata, ownership, ["agent-1", "agent-2"]) == [
        "agent-1",
    ]


def test_multi_owner_from_files():
    """Tier 1 — multiple files touching different agents returns both."""
    from orchestration._acceptance import _resolve_owners
    ownership = {"fe/a.ts": "agent-1", "be/b.py": "agent-2"}
    rdata = {"affected_files": ["fe/a.ts", "be/b.py"]}
    result = set(
        _resolve_owners(rdata, ownership, ["agent-1", "agent-2"]),
    )
    assert result == {"agent-1", "agent-2"}


def test_role_fallback_when_no_files():
    """Tier 3 — no files → use owner role enum against active roles."""
    from orchestration._acceptance import _resolve_owners
    active = [
        {"agent_id": "a1", "role": "frontend"},
        {"agent_id": "a2", "role": "backend"},
    ]
    rdata = {"owner": "backend"}
    assert _resolve_owners(rdata, {}, active) == ["a2"]


def test_role_fallback_frontend():
    from orchestration._acceptance import _resolve_owners
    active = [
        {"agent_id": "a1", "role": "frontend"},
        {"agent_id": "a2", "role": "backend"},
    ]
    assert _resolve_owners({"owner": "frontend"}, {}, active) == ["a1"]


def test_role_fallback_ui_maps_to_design_agent():
    """'ui' role alias matches an agent whose role contains 'design'."""
    from orchestration._acceptance import _resolve_owners
    active = [
        {"agent_id": "a3", "role": "design"},
        {"agent_id": "a1", "role": "frontend"},
    ]
    assert _resolve_owners({"owner": "ui"}, {}, active) == ["a3"]


def test_round_robin_last_resort():
    """Tier 4 — no files, no role → pick some active agent, never empty."""
    from orchestration._acceptance import _resolve_owners
    rdata: dict = {}
    result = _resolve_owners(rdata, {}, ["a1", "a2"])
    assert len(result) == 1
    assert result[0] in ("a1", "a2")


def test_never_returns_fullstack():
    """Core invariant: resolver refuses to emit 'fullstack'."""
    from orchestration._acceptance import _resolve_owners
    for rdata in [
        {},
        {"owner": "fullstack"},
        {"affected_files": []},
        {"owner": "fullstack", "affected_files": []},
    ]:
        result = _resolve_owners(rdata, {}, ["a1"])
        assert "fullstack" not in result
        assert len(result) >= 1


def test_pattern_match_when_exact_miss():
    """Tier 2 — ownership_map keys as directory prefixes; longest wins."""
    from orchestration._acceptance import _resolve_owners
    ownership = {"frontend/src/": "agent-1"}  # prefix-style
    rdata = {"affected_files": ["frontend/src/new/file.ts"]}
    result = _resolve_owners(rdata, ownership, ["agent-1", "agent-2"])
    assert result == ["agent-1"]


def test_pattern_match_longest_prefix_wins():
    """Among overlapping prefixes, longest match wins."""
    from orchestration._acceptance import _resolve_owners
    ownership = {
        "frontend/": "agent-fe",
        "frontend/src/legacy/": "agent-legacy",
    }
    rdata = {"affected_files": ["frontend/src/legacy/x.ts"]}
    assert _resolve_owners(
        rdata, ownership, ["agent-fe", "agent-legacy"],
    ) == ["agent-legacy"]


def test_active_agents_as_plain_ids():
    """Fallback tolerates active_agents given as list[str] ids."""
    from orchestration._acceptance import _resolve_owners
    rdata: dict = {}
    result = _resolve_owners(rdata, {}, ["a1", "a2", "a3"])
    assert len(result) == 1
    assert result[0] in {"a1", "a2", "a3"}


def test_round_robin_returns_unassigned_when_no_agents():
    """Empty active agent list — return 'unassigned' rather than empty."""
    from orchestration._acceptance import _resolve_owners
    result = _resolve_owners({}, {}, [])
    assert result == ["unassigned"]


def test_contract_owner_aliases_to_backend():
    """'contract' owner should route to backend agents when no design role."""
    from orchestration._acceptance import _resolve_owners
    active = [
        {"agent_id": "a1", "role": "frontend"},
        {"agent_id": "a2", "role": "backend"},
    ]
    assert _resolve_owners({"owner": "contract"}, {}, active) == ["a2"]


def test_legacy_resolver_returns_first_agent():
    """``_resolve_owner_for_req_data`` kept for backward compatibility.

    Takes legacy ``{repo_name: [agent_ids]}`` map and returns a single
    ``str | None`` — the first agent from the owner-role's repo.
    """
    from orchestration._acceptance import _resolve_owner_for_req_data
    m = {"backend": ["Agent-2"], "frontend": ["Agent-1"]}
    assert _resolve_owner_for_req_data(
        {"owner": "backend"}, m,
    ) == "Agent-2"
    assert _resolve_owner_for_req_data(
        {"owner": "frontend"}, m,
    ) == "Agent-1"


def test_legacy_resolver_fullstack_returns_none():
    """Legacy wrapper still returns None for fullstack/shared_contract."""
    from orchestration._acceptance import _resolve_owner_for_req_data
    m = {"backend": ["A2"], "frontend": ["A1"]}
    assert _resolve_owner_for_req_data({"owner": "fullstack"}, m) is None
    assert _resolve_owner_for_req_data(
        {"owner": "shared_contract"}, m,
    ) is None


def test_legacy_resolver_non_dict_returns_none():
    """Legacy wrapper tolerant of non-dict rdata."""
    from orchestration._acceptance import _resolve_owner_for_req_data
    assert _resolve_owner_for_req_data(None, {"backend": ["A2"]}) is None
    assert _resolve_owner_for_req_data("foo", {"backend": ["A2"]}) is None
