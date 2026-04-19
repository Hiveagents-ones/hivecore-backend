# -*- coding: utf-8 -*-
"""v103 #4: action_items gains affected_files; revert uses them."""


def test_build_action_items_extracts_affected_files_from_detail():
    """After v103, every generated action_item carries affected_files."""
    from orchestration._acceptance import _extract_affected_files
    detail = (
        "404 POST /api/points/balance missing — add route in "
        "routes/points.ts"
    )
    files = _extract_affected_files(detail)
    assert "/api/points/balance" in files
    assert "routes/points.ts" in files


def test_extract_affected_files_handles_generic_detail():
    from orchestration._acceptance import _extract_affected_files
    assert _extract_affected_files("requirement did not meet standards") == []


def test_extract_affected_files_deduplicates():
    from orchestration._acceptance import _extract_affected_files
    detail = "/api/x /api/x something.py something.py"
    out = _extract_affected_files(detail)
    assert out.count("/api/x") == 1
    assert out.count("something.py") == 1


def test_build_action_items_attaches_affected_files_per_entry():
    """Integration: _build_action_items stamps affected_files on each item."""
    from orchestration._acceptance import AcceptanceValidator as _AV
    acceptance = {
        "per_requirement": {
            "req-1": {"score": 0.2, "reason": "GET /api/foo returns 500"},
        },
        "ux_blocking_issues": [],
    }
    _AV._build_action_items(
        acceptance,
        ux_report="",
        api_report="404 GET /api/foo",
    )
    all_items = [
        item
        for owner_items in acceptance["action_items"].values()
        for item in owner_items
    ]
    assert all_items, "expected at least one action_item"
    assert all("affected_files" in it for it in all_items), (
        "every action_item must carry affected_files field"
    )
    foo_items = [
        it for it in all_items if "/api/foo" in it.get("affected_files", [])
    ]
    assert foo_items, "expected /api/foo captured in affected_files"


def test_revert_uses_action_items_affected_files_first():
    """Simulation: per_req.reason is generic but action_items have affected_files."""
    from orchestration.container_orchestrator import (
        _extract_hints_from_action_items,
    )

    action_items = {
        "fullstack": [{
            "owner": "fullstack",
            "type": "requirement_fail",
            "detail": "req-42: did not meet standards",
            "req": "req-42",
            "affected_files": ["src/routes/foo.ts", "/api/foo"],
        }],
        "backend": [],
        "frontend": [],
        "shared_contract": [],
    }
    hints = _extract_hints_from_action_items(
        regressed_reqs=["req-42"],
        action_items=action_items,
    )
    assert "src/routes/foo.ts" in hints
    assert "/api/foo" in hints


def test_revert_falls_back_to_regex_when_action_items_empty():
    from orchestration.container_orchestrator import (
        _extract_hints_from_action_items,
    )
    hints = _extract_hints_from_action_items(
        regressed_reqs=["req-42"],
        action_items={},
    )
    assert hints == set(), "no action_items → empty hints from this helper"
