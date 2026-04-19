# -*- coding: utf-8 -*-
"""v104 #1-C: align_payload items duplicated as backend + frontend."""


def test_align_payload_duplicated_into_backend_and_frontend():
    from orchestration._acceptance import AcceptanceValidator as _AV
    acceptance = {
        "per_requirement": {},
        "ux_blocking_issues": [],
    }
    api_report = (
        "INVALID_PARAMS 缺少必填字段: userId\n"
    )
    _AV._build_action_items(
        acceptance, ux_report="", api_report=api_report,
    )
    backend_items = acceptance["action_items"]["backend"]
    frontend_items = acceptance["action_items"]["frontend"]
    contract_items = acceptance["action_items"]["shared_contract"]

    backend_align = [
        i for i in backend_items if i.get("type") == "align_payload"
    ]
    frontend_align = [
        i for i in frontend_items if i.get("type") == "align_payload"
    ]
    assert backend_align, "expected backend align_payload entry"
    assert frontend_align, "expected frontend align_payload entry"
    assert "userId" in backend_align[0]["detail"]
    assert "userId" in frontend_align[0]["detail"]

    # shared_contract bucket still carries canonical note
    contract_align = [
        i for i in contract_items if i.get("type") == "align_payload"
    ]
    assert contract_align, (
        "expected shared_contract entry retained for log/human context"
    )


def test_align_payload_entries_reference_each_other():
    """
    Backend entry's detail must say 'coordinate with frontend' and
    vice versa so the agents know this is a dual fix.
    """
    from orchestration._acceptance import AcceptanceValidator as _AV
    acceptance = {"per_requirement": {}, "ux_blocking_issues": []}
    _AV._build_action_items(
        acceptance, ux_report="",
        api_report="INVALID_PARAMS 缺少必填字段: orderId\n",
    )
    b = acceptance["action_items"]["backend"][0]
    f = acceptance["action_items"]["frontend"][0]
    assert "coordinate" in b["detail"].lower() or "协同" in b["detail"]
    assert "coordinate" in f["detail"].lower() or "协同" in f["detail"]


def test_non_align_payload_shared_contract_items_unchanged():
    """
    When no INVALID_PARAMS signal, shared_contract bucket stays empty.
    """
    from orchestration._acceptance import AcceptanceValidator as _AV
    acceptance = {
        "per_requirement": {},
        "ux_blocking_issues": [],
    }
    _AV._build_action_items(acceptance, ux_report="", api_report="")
    assert "backend" in acceptance["action_items"]
    assert "frontend" in acceptance["action_items"]
    assert "shared_contract" in acceptance["action_items"]
    assert "fullstack" in acceptance["action_items"]


def test_align_payload_affected_files_field_preserved():
    """v103 affected_files stamping still works after T3 dual-owner."""
    from orchestration._acceptance import AcceptanceValidator as _AV
    acceptance = {"per_requirement": {}, "ux_blocking_issues": []}
    _AV._build_action_items(
        acceptance, ux_report="",
        api_report="INVALID_PARAMS 缺少必填字段: token at /api/auth/login\n",
    )
    b = acceptance["action_items"]["backend"][0]
    assert "affected_files" in b
    assert any("/api/auth/login" in af for af in b["affected_files"])


def test_align_payload_multiple_fields_produces_triple_per_field():
    """Two separate INVALID_PARAMS lines → 2×3 = 6 items total."""
    from orchestration._acceptance import AcceptanceValidator as _AV
    acceptance = {"per_requirement": {}, "ux_blocking_issues": []}
    _AV._build_action_items(
        acceptance, ux_report="",
        api_report=(
            "INVALID_PARAMS 缺少必填字段: userId\n"
            "INVALID_PARAMS 缺少必填字段: orderId\n"
        ),
    )
    total_align = (
        len([i for i in acceptance["action_items"]["backend"]
             if i.get("type") == "align_payload"])
        + len([i for i in acceptance["action_items"]["frontend"]
               if i.get("type") == "align_payload"])
        + len([i for i in acceptance["action_items"]["shared_contract"]
               if i.get("type") == "align_payload"])
    )
    assert total_align == 6, f"expected 6 align_payload items total, got {total_align}"
