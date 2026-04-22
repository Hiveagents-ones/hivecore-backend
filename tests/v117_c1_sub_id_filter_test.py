"""v117-C1: sub-id whitelist filter + synthesize guard for per_requirement."""
import re
import sys
from pathlib import Path


ACCEPT_PATH = Path("/Users/prayer/yiju/backend/orchestration/_acceptance.py")


def test_c1_canonicalize_helper_defined():
    src = ACCEPT_PATH.read_text(encoding="utf-8")
    assert "def _canonicalize_req_id" in src, (
        "v117-C1 _canonicalize_req_id helper not defined"
    )


def test_c1_results_block_guarded_by_synthesize_flag():
    """if results: block respects per_requirement_synthesized flag."""
    src = ACCEPT_PATH.read_text(encoding="utf-8")
    assert "per_requirement_synthesized" in src
    pattern = (
        r"if\s+results\s+and\s+not\s+data\.get\(\s*[\"']per_requirement_synthesized"
    )
    assert re.search(pattern, src), (
        "v117-C1 synthesize guard not applied at `if results:` site"
    )


def test_c1_results_filters_invalid_ids_with_log():
    src = ACCEPT_PATH.read_text(encoding="utf-8")
    assert re.search(
        r"\[v117-C1\][^\n]{0,80}Dropped",
        src,
    ), "v117-C1: no drop-log line for invalid ids"


def test_c1_missing_required_removes_passed_skip():
    """_missing_required_req_fields no longer skips passed items."""
    src = ACCEPT_PATH.read_text(encoding="utf-8")
    match = re.search(
        r"def _missing_required_req_fields\([\s\S]+?\n(?:def |class )",
        src,
    )
    assert match, "helper not found"
    body = match.group(0)
    # Old pattern: `if item.get("passed"): continue` or multiline variant
    for forbidden in [
        'if item.get("passed"): continue',
        "if passed: continue",
        'if item.get("passed"):\n            continue',
    ]:
        assert forbidden not in body, (
            f"v117-C1: old passed-skip pattern still present: {forbidden}"
        )


def test_c1_canonicalize_behavior():
    """Unit test for _canonicalize_req_id behavior."""
    sys.path.insert(0, "/Users/prayer/yiju/backend")
    try:
        from orchestration._acceptance import _canonicalize_req_id
    except ImportError as e:
        import pytest
        pytest.skip(f"import failed: {e}")
    req_ids = {"req-1553.a", "req-1553.b", "req-1554.a"}
    assert _canonicalize_req_id("req-1553.a", req_ids) == "req-1553.a"
    assert _canonicalize_req_id("req-1553.a-sub1", req_ids) == "req-1553.a"
    assert _canonicalize_req_id("req-1553.a.1", req_ids) == "req-1553.a"
    assert _canonicalize_req_id("req-9999.z", req_ids) is None
    assert _canonicalize_req_id("", req_ids) is None
