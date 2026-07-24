"""Regression marking + material identity audit (round 3e06585f RCA).

Covers module-level pure functions in ``orchestration._acceptance``:

- ``_mark_regressions``: req ids that passed in the previous round but
  fail in the current one (rework broke previously-working features).
- ``_prioritize_regression_feedback``: regression feedback items get a
  warning prefix and are moved to the front of the feedback list.
- ``_build_material_audit_directive``: deterministic identity-audit
  directive built from ``references/_index.md`` (machine-readable
  count, reproducible sampling, downgrade rule for non-machine-readable
  entries).

Plus the instance-level wiring in
``AcceptanceValidator._post_process_per_requirement`` (via a fake
``self`` carrying ``_prev_per_requirement``).
"""
from types import SimpleNamespace

from orchestration._acceptance import (
    AcceptanceValidator,
    _REGRESSION_FEEDBACK_PREFIX,
    _build_material_audit_directive,
    _mark_regressions,
    _prioritize_regression_feedback,
)


# ---------------------------------------------------------------------------
# _mark_regressions — hits
# ---------------------------------------------------------------------------


def test_mark_regressions_passed_then_failed():
    prev = {"req-1": {"passed": True, "score": 0.95}}
    curr = {"req-1": {"passed": False, "score": 0.2}}
    assert _mark_regressions(prev, curr) == {"req-1"}


def test_mark_regressions_high_score_counts_as_passed():
    # passed flag missing but score >= 0.9 → treated as previously passing
    prev = {"req-1": {"score": 0.92}}
    curr = {"req-1": {"passed": False}}
    assert _mark_regressions(prev, curr) == {"req-1"}


def test_mark_regressions_percentage_score_normalized():
    # legacy percentage scale (95 == 0.95)
    prev = {"req-1": {"score": 95}}
    curr = {"req-1": {"passed": False}}
    assert _mark_regressions(prev, curr) == {"req-1"}


def test_mark_regressions_mixed_reqs():
    prev = {
        "req-1": {"passed": True},
        "req-2": {"passed": False, "score": 0.3},
        "req-3": {"passed": True},
    }
    curr = {
        "req-1": {"passed": False},   # regression
        "req-2": {"passed": False},   # still failing — not a regression
        "req-3": {"passed": True},    # still passing
        "req-4": {"passed": False},   # new failure — not a regression
    }
    assert _mark_regressions(prev, curr) == {"req-1"}


# ---------------------------------------------------------------------------
# _mark_regressions — misses / boundaries
# ---------------------------------------------------------------------------


def test_mark_regressions_prev_score_below_threshold():
    prev = {"req-1": {"score": 0.89}}
    curr = {"req-1": {"passed": False}}
    assert _mark_regressions(prev, curr) == set()


def test_mark_regressions_missing_in_current_round_ignored():
    # No current entry → no feedback item exists to mark
    prev = {"req-1": {"passed": True}}
    assert _mark_regressions(prev, {}) == set()


def test_mark_regressions_curr_missing_passed_key_not_failed():
    # matches _post_process failed definition: passed defaults to True
    prev = {"req-1": {"passed": True}}
    curr = {"req-1": {"score": 0.5}}
    assert _mark_regressions(prev, curr) == set()


def test_mark_regressions_input_tolerance():
    assert _mark_regressions(None, {"r": {"passed": False}}) == set()
    assert _mark_regressions({"r": {"passed": True}}, None) == set()
    assert _mark_regressions("nope", []) == set()
    # non-dict entries on either side are skipped, not raised on
    prev = {"req-1": "junk", "req-2": {"passed": True}}
    curr = {"req-1": {"passed": False}, "req-2": ["junk"]}
    assert _mark_regressions(prev, curr) == set()


# ---------------------------------------------------------------------------
# _prioritize_regression_feedback
# ---------------------------------------------------------------------------


def test_prioritize_prefixes_and_moves_to_front():
    items = [
        ("req-1", "[req-1] broken A"),
        ("req-2", "[req-2] broken B"),
        ("req-3", "[req-3] broken C"),
    ]
    out = _prioritize_regression_feedback(items, {"req-3"})
    assert out == [
        _REGRESSION_FEEDBACK_PREFIX + "[req-3] broken C",
        "[req-1] broken A",
        "[req-2] broken B",
    ]


def test_prioritize_preserves_relative_order_within_groups():
    items = [
        ("a", "ta"), ("b", "tb"), ("c", "tc"), ("d", "td"),
    ]
    out = _prioritize_regression_feedback(items, {"d", "b"})
    assert out == [
        _REGRESSION_FEEDBACK_PREFIX + "tb",
        _REGRESSION_FEEDBACK_PREFIX + "td",
        "ta",
        "tc",
    ]


def test_prioritize_empty_or_none_regressed_is_identity():
    items = [("a", "ta"), ("b", "tb")]
    assert _prioritize_regression_feedback(items, set()) == ["ta", "tb"]
    assert _prioritize_regression_feedback(items, None) == ["ta", "tb"]
    assert _prioritize_regression_feedback([], {"a"}) == []


# ---------------------------------------------------------------------------
# _post_process_per_requirement wiring (fake self)
# ---------------------------------------------------------------------------


def _post_process(acceptance, prev_per_req):
    fake_self = SimpleNamespace(_prev_per_requirement=prev_per_req)
    AcceptanceValidator._post_process_per_requirement(fake_self, acceptance)
    return acceptance


def test_post_process_marks_and_fronts_regression_feedback():
    acceptance = {
        "per_requirement": {
            "req-1": {"passed": False, "reason": "新缺陷"},
            "req-2": {"passed": False, "reason": "主图被改坏"},
        },
        "recommendations": ["already there"],
    }
    prev = {"req-2": {"passed": True, "score": 0.95}}
    _post_process(acceptance, prev)

    recs = acceptance["recommendations"]
    assert recs[0].startswith(_REGRESSION_FEEDBACK_PREFIX)
    assert "[req-2] 主图被改坏" in recs[0]
    assert recs[1] == "[req-1] 新缺陷"
    assert recs[2] == "already there"
    assert acceptance["regressed_req_ids"] == ["req-2"]


def test_post_process_no_prev_round_no_marking():
    acceptance = {
        "per_requirement": {
            "req-1": {"passed": False, "reason": "fail", "score": 95},
        },
    }
    _post_process(acceptance, {})
    assert acceptance["recommendations"] == ["[req-1] fail"]
    assert "regressed_req_ids" not in acceptance
    # score normalization still applies (95 → 0.95)
    assert acceptance["per_requirement"]["req-1"]["score"] == 0.95


# ---------------------------------------------------------------------------
# _build_material_audit_directive — counting
# ---------------------------------------------------------------------------

_ANNOTATED_INDEX = """# Reference Materials

## User-Uploaded Files

- **b.jpg** (image/jpeg): `references/b.jpg.md` machine_readable: yes
- **a.jpg** (image/jpeg): `references/a.jpg.md` machine_readable: yes
- **pack.zip** (application/zip) machine_readable: no

## Design Prototypes

- **Design abc123** (3 pages: home, list, detail)
"""


def test_audit_counts_readable_and_unreadable():
    out = _build_material_audit_directive(_ANNOTATED_INDEX)
    assert "共 2 项可机读条目" in out
    assert "另有 1 项不可机读" in out
    assert "唯一事实源" in out


def test_audit_design_prototypes_excluded():
    out = _build_material_audit_directive(_ANNOTATED_INDEX)
    assert "Design abc123" not in out


def test_audit_unreadable_downgrade_clause():
    out = _build_material_audit_directive(_ANNOTATED_INDEX)
    assert "引用检查" in out
    assert "需人工确认" in out


def test_audit_no_downgrade_clause_when_all_readable():
    idx = (
        "## User-Uploaded Files\n\n"
        "- **a.csv** (text/csv) machine_readable: yes\n"
    )
    out = _build_material_audit_directive(idx)
    assert "共 1 项可机读条目" in out
    assert "引用检查" not in out


# ---------------------------------------------------------------------------
# _build_material_audit_directive — sampling determinism
# ---------------------------------------------------------------------------


def test_audit_sample_sorted_first_five_and_deterministic():
    entries = "\n".join(
        f"- **item-{c}.png** (image/png) machine_readable: yes"
        for c in "gfedcba"  # deliberately unsorted
    )
    idx = f"## User-Uploaded Files\n\n{entries}\n"
    out1 = _build_material_audit_directive(idx)
    out2 = _build_material_audit_directive(idx)
    assert out1 == out2  # reproducible, no randomness
    assert "抽样核对以下 5 项" in out1
    for name in ("item-a.png", "item-b.png", "item-c.png",
                 "item-d.png", "item-e.png"):
        assert name in out1
    assert "item-f.png" not in out1
    assert "item-g.png" not in out1


def test_audit_sample_capped_by_n():
    idx = (
        "## User-Uploaded Files\n\n"
        "- **x.jpg** (image/jpeg) machine_readable: yes\n"
        "- **y.jpg** (image/jpeg) machine_readable: yes\n"
    )
    out = _build_material_audit_directive(idx)
    assert "抽样核对以下 2 项" in out
    assert "x.jpg" in out and "y.jpg" in out


def test_audit_no_sampling_when_zero_readable():
    idx = (
        "## User-Uploaded Files\n\n"
        "- **pack.zip** (application/zip) machine_readable: no\n"
    )
    out = _build_material_audit_directive(idx)
    assert "共 0 项可机读条目" in out
    assert "另有 1 项不可机读" in out
    assert "抽样核对" not in out
    assert "引用检查" in out


# ---------------------------------------------------------------------------
# _build_material_audit_directive — legacy / degenerate formats
# ---------------------------------------------------------------------------


def test_audit_legacy_format_all_treated_machine_readable():
    idx = (
        "# Reference Materials\n\n"
        "## User-Uploaded Files\n\n"
        "- **old1.md** (text/markdown): `references/old1.md`\n"
        "- **old2.md** (text/markdown): `references/old2.md`\n"
    )
    out = _build_material_audit_directive(idx)
    assert "共 2 项可机读条目" in out
    assert "另有 0 项不可机读" in out
    assert "old1.md" in out and "old2.md" in out


def test_audit_no_header_only_annotated_lines_count():
    # restructured index without the legacy section header: unannotated
    # lines (e.g. prototypes) must not be mistaken for material entries
    idx = (
        "- **real.png** (image/png) machine_readable: yes\n"
        "- **Design abc** (3 pages: home)\n"
    )
    out = _build_material_audit_directive(idx)
    assert "共 1 项可机读条目" in out
    assert "Design abc" not in out


def test_audit_empty_index_returns_empty():
    assert _build_material_audit_directive("") == ""
    assert _build_material_audit_directive("   \n\n") == ""
    assert _build_material_audit_directive(
        "# Reference Materials\n\nno entries here\n"
    ) == ""
    assert _build_material_audit_directive(None) == ""
