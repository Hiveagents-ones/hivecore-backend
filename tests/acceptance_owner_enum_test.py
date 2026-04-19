# -*- coding: utf-8 -*-
"""v104 #1-B: submit_requirements tool schema has owner enum."""


def test_submit_requirements_schema_has_owner_enum():
    """Verify the tool schema used by the scoring LLM includes
    an optional 'owner' field with a specific enum."""
    from orchestration import _acceptance as a
    src = open(a.__file__, encoding="utf-8").read()
    assert '"submit_requirements"' in src
    # Owner enum must include all 5 categories
    for owner in [
        '"backend"', '"frontend"', '"design"',
        '"shared_contract"', '"fullstack"',
    ]:
        assert owner in src, (
            f"expected owner enum value {owner} in "
            "submit_requirements schema"
        )


def test_resolve_owner_for_req_data_backend():
    from orchestration._acceptance import _resolve_owner_for_req_data
    m = {"backend": ["Agent-2"], "frontend": ["Agent-1"]}
    assert _resolve_owner_for_req_data(
        {"owner": "backend"}, m,
    ) == "Agent-2"


def test_resolve_owner_for_req_data_frontend():
    from orchestration._acceptance import _resolve_owner_for_req_data
    m = {"backend": ["Agent-2"], "frontend": ["Agent-1"]}
    assert _resolve_owner_for_req_data(
        {"owner": "frontend"}, m,
    ) == "Agent-1"


def test_resolve_owner_for_req_data_design():
    from orchestration._acceptance import _resolve_owner_for_req_data
    m = {"design": ["A3"]}
    assert _resolve_owner_for_req_data({"owner": "design"}, m) == "A3"


def test_resolve_owner_for_req_data_fullstack_returns_none():
    """
    Owner='fullstack' or 'shared_contract' means 'no single owner' —
    resolver returns None so existing defer path handles it.
    """
    from orchestration._acceptance import _resolve_owner_for_req_data
    m = {"backend": ["A2"], "frontend": ["A1"]}
    assert _resolve_owner_for_req_data(
        {"owner": "fullstack"}, m,
    ) is None
    assert _resolve_owner_for_req_data(
        {"owner": "shared_contract"}, m,
    ) is None


def test_resolve_owner_for_req_data_missing_owner_returns_none():
    from orchestration._acceptance import _resolve_owner_for_req_data
    assert _resolve_owner_for_req_data({}, {"backend": ["A2"]}) is None
    assert _resolve_owner_for_req_data(
        {"owner": ""}, {"backend": ["A2"]},
    ) is None


def test_resolve_owner_for_req_data_non_dict_returns_none():
    """Defensive against malformed rdata input."""
    from orchestration._acceptance import _resolve_owner_for_req_data
    assert _resolve_owner_for_req_data(None, {"backend": ["A2"]}) is None
    assert _resolve_owner_for_req_data("foo", {"backend": ["A2"]}) is None


def test_resolve_owner_unknown_enum_returns_none():
    """Unknown owner value (not in enum) → None."""
    from orchestration._acceptance import _resolve_owner_for_req_data
    assert _resolve_owner_for_req_data(
        {"owner": "pqrst"}, {"backend": ["A2"]},
    ) is None
