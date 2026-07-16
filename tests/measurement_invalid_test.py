"""Tests for three-state acceptance measurement (crash != low quality).

Covers the fix where a crashed UX validator (circuit-breaker KILL,
idle timeout, CLI error) must not be scored as a failed delivery:
- ``_extract_completed_flows`` pulls verified items from a partial report
  so a retry can resume from a checkpoint.
- ``_recalculate_score`` leaves the score unset and forces status
  ``measurement_invalid`` when ``measurement_valid`` is False, instead of
  applying the ux=40 / per_req-empty downgrades.
"""
from orchestration._acceptance import AcceptanceValidator


def _bare_validator() -> AcceptanceValidator:
    """Construct a validator without running __init__ (score logic only)."""
    v = object.__new__(AcceptanceValidator)
    v._shared_dir = ""
    return v


# ── _extract_completed_flows ─────────────────────────────────────────

def test_extract_completed_flows_picks_checkmarked_lines():
    report = (
        "# UX 报告\n"
        "- ✅ 登录页面 加载成功\n"
        "普通描述行，无标记\n"
        "- ✅ 商品列表 通过\n"
        "## 结论\n"
    )
    done = AcceptanceValidator._extract_completed_flows(report)
    assert any("登录页面" in d for d in done)
    assert any("商品列表" in d for d in done)
    assert all("普通描述行" not in d for d in done)


def test_extract_completed_flows_empty_report():
    assert AcceptanceValidator._extract_completed_flows("") == []


def test_extract_completed_flows_dedupes():
    report = "✅ 首页\n✅ 首页\n✅ 首页\n"
    done = AcceptanceValidator._extract_completed_flows(report)
    assert done == ["首页"]


# ── _recalculate_score: measurement_invalid guard ───────────────────

def test_recalc_measurement_invalid_forces_status_and_none_score():
    v = _bare_validator()
    acceptance = {
        "measurement_valid": False,
        "measurement_invalid_reason": "runner crashed rc=-2",
        "score": 0.85,
        # per_requirement present, but must be ignored on invalid path.
        "per_requirement": {
            "req-1": {"owner": "frontend", "passed": True, "score": 1.0},
        },
    }
    v._recalculate_score(acceptance, ux_report="", api_report="")
    assert acceptance["status"] == "measurement_invalid"
    assert acceptance["score"] is None


def test_recalc_measurement_invalid_does_not_downgrade_to_40():
    # A crashed UX run with empty per_req would normally be capped to
    # 0.70 / downgraded; the invalid guard must skip all of that.
    v = _bare_validator()
    acceptance = {
        "measurement_valid": False,
        "measurement_invalid_reason": "idle timeout",
        "score": 0.5,
        "per_requirement": {},
    }
    v._recalculate_score(acceptance, ux_report="blank page", api_report="")
    assert acceptance["status"] == "measurement_invalid"
    assert acceptance["score"] is None
    # No ux=40 style key written.
    assert "ux_network_cap_reason" not in acceptance


def test_recalc_valid_measurement_still_scores_normally():
    # measurement_valid True (or absent) → normal deterministic scoring
    # runs; the invalid guard must NOT fire.
    v = _bare_validator()
    acceptance = {
        "measurement_valid": True,
        "score": 0.9,
        "per_requirement": {
            "req-1": {"owner": "frontend", "passed": True, "score": 1.0},
            "req-2": {"owner": "frontend", "passed": True, "score": 1.0},
        },
        "ux_score": 90,
    }
    v._recalculate_score(acceptance, ux_report="", api_report="")
    assert acceptance["status"] != "measurement_invalid"
    assert isinstance(acceptance["score"], (int, float))
