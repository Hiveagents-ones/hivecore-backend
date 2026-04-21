"""v115-3: per_req=0 根因修复 — id validation + trigger extend + prompt ban."""
import inspect

from orchestration import _acceptance


def test_missing_required_req_fields_rejects_empty_id():
    from orchestration._acceptance import _missing_required_req_fields
    results = [
        {"id": "", "passed": False, "owner": "frontend", "affected_files": ["x.tsx"]},
    ]
    missing = _missing_required_req_fields(results, req_ids=["req-1"])
    assert len(missing) == 1, "empty id must be flagged"


def test_missing_required_req_fields_rejects_sub_id():
    from orchestration._acceptance import _missing_required_req_fields
    results = [
        {"id": "req-1.a", "passed": False, "owner": "frontend", "affected_files": ["x.tsx"]},
    ]
    missing = _missing_required_req_fields(results, req_ids=["req-1"])
    assert len(missing) == 1, "sub-id must be flagged (v112 post-mortem root cause)"


def test_missing_required_req_fields_accepts_valid_id():
    from orchestration._acceptance import _missing_required_req_fields
    results = [
        {"id": "req-1", "passed": False, "owner": "frontend", "affected_files": ["x.tsx"]},
    ]
    missing = _missing_required_req_fields(results, req_ids=["req-1"])
    assert len(missing) == 0, "valid id + owner + af should pass"


def test_missing_required_req_fields_passed_items_skip():
    from orchestration._acceptance import _missing_required_req_fields
    results = [{"id": "", "passed": True}]
    missing = _missing_required_req_fields(results, req_ids=["req-1"])
    assert len(missing) == 0, "passed items not checked regardless of id"


def test_caller_passes_req_ids():
    src = inspect.getsource(_acceptance)
    # v108 T5 caller uses _missing_required_req_fields
    pos = src.find("missing_ids = _missing_required_req_fields")
    assert pos > 0, "caller not found"
    chunk = src[pos:pos + 200]
    assert "req_ids=req_ids" in chunk, (
        "v115-3a: caller must pass req_ids=req_ids"
    )
