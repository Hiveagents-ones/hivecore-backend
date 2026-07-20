"""问题2: 需求全集轮间漂移 — canonical req id 持久化 + drop。

R1 establishes the canonical requirement-id universe; later rounds drop
per-req results whose id is not in it (extra ids only — never the whole
result), so churned ids cannot dilute req_avg.
"""

import logging

from orchestration._acceptance import (
    AcceptanceValidator,
    _load_canonical_req_ids,
    _write_canonical_req_ids,
)


def _validator(shared_dir, round_num):
    v = AcceptanceValidator.__new__(AcceptanceValidator)
    v.config = {"_current_round": round_num}
    v._shared_dir = str(shared_dir)
    return v



import pytest as _pytest

@_pytest.fixture
def _acceptance_logs(caplog):
    """caplog helper immune to dictConfig pollution from earlier tests.

    A prior test may load logging config that flips propagate=False on
    orchestration._acceptance, starving caplog's root handler. Force
    propagation back on for the duration of the test.
    """
    import logging as _logging
    lg = _logging.getLogger("orchestration._acceptance")
    old_prop, old_lvl, old_dis = lg.propagate, lg.level, lg.disabled
    lg.propagate, lg.disabled = True, False
    lg.setLevel(_logging.WARNING)
    yield caplog
    lg.propagate, lg.disabled = old_prop, old_dis
    lg.setLevel(old_lvl)


def test_load_missing_returns_none(tmp_path):
    assert _load_canonical_req_ids(str(tmp_path)) is None
    assert _load_canonical_req_ids(None) is None


def test_write_then_load_roundtrip(tmp_path):
    assert _write_canonical_req_ids(str(tmp_path), ["a", "b"], 1) is True
    assert _load_canonical_req_ids(str(tmp_path)) == {"a", "b"}


def test_write_no_shared_dir_is_noop():
    assert _write_canonical_req_ids(None, ["a"], 1) is False


def test_round1_establishes_and_does_not_drop(tmp_path):
    v = _validator(tmp_path, 1)
    acc = {"per_requirement": {"r1": {"score": 1.0}, "r2": {"score": 1.0}}}
    v._apply_canonical_req_ids(acc, ["r1", "r2"])
    # canonical persisted, nothing dropped
    assert _load_canonical_req_ids(str(tmp_path)) == {"r1", "r2"}
    assert "noncanonical_req_dropped" not in acc
    assert set(acc["per_requirement"]) == {"r1", "r2"}


def test_round2_drops_noncanonical(tmp_path, _acceptance_logs):
    # R1 establishes {r1, r2}
    _write_canonical_req_ids(str(tmp_path), ["r1", "r2"], 1)
    v = _validator(tmp_path, 2)
    acc = {
        "per_requirement": {
            "r1": {"score": 1.0},
            "r2": {"score": 0.0},
            "drift-x": {"score": 0.0},  # not in canonical → drop
            "drift-y": {"score": 0.0},  # not in canonical → drop
        },
    }
    with _acceptance_logs.at_level(logging.WARNING):
        v._apply_canonical_req_ids(acc, ["r1", "r2", "drift-x", "drift-y"])
    assert set(acc["per_requirement"]) == {"r1", "r2"}
    assert set(acc["noncanonical_req_dropped"]) == {"drift-x", "drift-y"}
    assert any("req-canonical" in r.message for r in _acceptance_logs.records)


def test_round2_missing_canonical_member_kept(tmp_path):
    """A canonical id absent this round is simply not present — the drop
    only removes *extra* ids, never adds or rejects."""
    _write_canonical_req_ids(str(tmp_path), ["r1", "r2", "r3"], 1)
    v = _validator(tmp_path, 2)
    acc = {"per_requirement": {"r1": {"score": 1.0}}}
    v._apply_canonical_req_ids(acc, ["r1"])
    assert set(acc["per_requirement"]) == {"r1"}
    assert "noncanonical_req_dropped" not in acc
