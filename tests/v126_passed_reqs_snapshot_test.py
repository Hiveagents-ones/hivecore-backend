"""v126 T3: passed_reqs_snapshot generation from acceptance result."""
from orchestration._passed_reqs_snapshot import build_passed_reqs_snapshot


_FAKE_ACCEPTANCE_RESULT = {
    "status": "failed",
    "score": 0.41,
    "per_requirement": {
        "req-478-001": {"score": 0.95, "passed": True,
                        "reason": "OK", "endpoint": "/api/tasks"},
        "req-478-002": {"score": 0.3, "passed": False,
                        "reason": "missing"},
        "req-478-003": {"score": 1.0, "passed": True,
                        "reason": "OK", "files": ["src/Gantt.jsx"]},
        # Malformed row → skip safely
        "req-478-004": "garbage-string",
    },
    "recommendations": [
        "req-478-002: 实现 POST /api/tasks/bulk endpoint",
    ],
}


def test_snapshot_contains_only_passed_reqs():
    snap = build_passed_reqs_snapshot(_FAKE_ACCEPTANCE_RESULT)
    ids = {entry["req_id"] for entry in snap}
    assert ids == {"req-478-001", "req-478-003"}


def test_snapshot_entry_schema():
    snap = build_passed_reqs_snapshot(_FAKE_ACCEPTANCE_RESULT)
    r001 = next(e for e in snap if e["req_id"] == "req-478-001")
    assert r001["score"] >= 0.9
    assert r001["passed"] is True
    assert "endpoint" in r001["hints"]
    assert r001["hints"]["endpoint"] == "/api/tasks"


def test_snapshot_handles_empty_acceptance():
    assert build_passed_reqs_snapshot({}) == []
    assert build_passed_reqs_snapshot({"per_requirement": {}}) == []


def test_snapshot_skips_malformed_rows():
    snap = build_passed_reqs_snapshot(_FAKE_ACCEPTANCE_RESULT)
    ids = {entry["req_id"] for entry in snap}
    assert "req-478-004" not in ids


def test_snapshot_normalizes_score_greater_than_1():
    """v114 LLM sometimes returns 0-100 scale instead of 0-1."""
    acc = {
        "per_requirement": {
            "req-X": {"score": 95, "passed": True, "reason": "OK"},
        }
    }
    snap = build_passed_reqs_snapshot(acc)
    assert len(snap) == 1
    assert 0.9 <= snap[0]["score"] <= 1.0
