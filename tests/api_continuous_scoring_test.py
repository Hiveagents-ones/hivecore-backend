"""Tests for continuous api scoring + zero-error passed gate.

Covers the fix that replaces the ``>=6 mentions → cap 0.30`` cliff in
``AcceptanceValidator._recalculate_score`` with a continuous score
anchored to the real api-validation success rate, and adds a hard
passed-gate condition so any declared endpoint returning 404/500 (or
still status=claimed) blocks a "passed" verdict.

The validator is instantiated via ``__new__`` to avoid the heavy
constructor; ``_recalculate_score`` only reads ``self._shared_dir`` and
``self._last_api_validation_stats``.
"""

from orchestration._acceptance import AcceptanceValidator


def _make_validator(api_stats: dict | None = None) -> AcceptanceValidator:
    """Build a bare validator with just the attrs _recalculate_score reads.

    Args:
        api_stats (`dict | None`):
            Value for ``self._last_api_validation_stats``. ``None`` maps
            to an empty dict (stats-missing fallback path).

    Returns:
        `AcceptanceValidator`:
            An uninitialised instance with the two required attributes.
    """
    v = AcceptanceValidator.__new__(AcceptanceValidator)
    v._shared_dir = ""
    v._last_api_validation_stats = api_stats or {}
    return v


def _acceptance_with_ux(
    req_score: float = 1.0,
    api_score: float = 95.0,
    ux_score: float = 90.0,
) -> dict:
    """Build an acceptance dict with UX evidence and one requirement."""
    return {
        "score": 0.95,
        "per_requirement": {
            "req-1": {"owner": "backend", "passed": True, "score": req_score},
        },
        "api_score": api_score,
        "ux_score": ux_score,
    }


def test_high_success_rate_scores_continuously() -> None:
    """56/62 successful calls → api ~0.90, not the old 0.30 cliff."""
    v = _make_validator({"total": 62, "errors_404_500": 6})
    acc = _acceptance_with_ux(api_score=95.0)
    v._recalculate_score(acc, api_report="ignored — stats win")
    assert acc["api_success_rate"] == round((62 - 6) / 62, 4)
    assert acc["api_success_rate"] > 0.85
    # api dimension contributes ~0.90, far above the old 0.30 cap.
    assert acc["api_call_total"] == 62
    assert acc["api_call_errors"] == 6


def test_all_errors_score_near_zero() -> None:
    """Every call failing drives api_success_rate to 0."""
    v = _make_validator({"total": 20, "errors_404_500": 20})
    acc = _acceptance_with_ux(api_score=95.0)
    v._recalculate_score(acc, api_report="")
    assert acc["api_success_rate"] == 0.0


def test_gradient_moves_between_rounds() -> None:
    """Repairing errors must move the score (no cliff plateau)."""
    v1 = _make_validator({"total": 81, "errors_404_500": 23})
    acc1 = _acceptance_with_ux(api_score=95.0)
    v1._recalculate_score(acc1, api_report="")

    v2 = _make_validator({"total": 62, "errors_404_500": 6})
    acc2 = _acceptance_with_ux(api_score=95.0)
    v2._recalculate_score(acc2, api_report="")

    # Fewer errors → strictly higher overall (old cliff gave both 0.30).
    assert acc2["api_success_rate"] > acc1["api_success_rate"]
    assert acc2["score"] > acc1["score"]


def test_stats_missing_fallback_is_continuous() -> None:
    """No stats → fold regex mention count 0.1 each, not a 0.30 cliff."""
    v = _make_validator(None)
    acc = _acceptance_with_ux(api_score=95.0)
    report = "500 500 404 502"  # 4 mentions → 1.0 - 0.4 = 0.60
    v._recalculate_score(acc, api_report=report)
    assert acc["api_unreachable_count"] == 4
    # api_score folded to 0.60, well above old 0.30 cliff.


def test_zero_error_stats_passed_allowed() -> None:
    """Full success + strong UX → passed is reachable."""
    v = _make_validator({"total": 40, "errors_404_500": 0})
    acc = _acceptance_with_ux(req_score=1.0, api_score=100.0, ux_score=95.0)
    v._recalculate_score(acc, api_report="")
    assert acc["status"] == "passed"


def test_err_present_blocks_passed() -> None:
    """Any 404/500 in stats → cannot be passed even with strong scores."""
    v = _make_validator({"total": 40, "errors_404_500": 1})
    acc = _acceptance_with_ux(req_score=1.0, api_score=100.0, ux_score=95.0)
    v._recalculate_score(acc, api_report="")
    assert acc["status"] != "passed"
    assert acc["status"] == "partial"


def test_unpublished_endpoints_block_passed() -> None:
    """status=claimed endpoints block passed even with zero call errors."""
    v = _make_validator({"total": 40, "errors_404_500": 0})
    acc = _acceptance_with_ux(req_score=1.0, api_score=100.0, ux_score=95.0)
    acc["unpublished_endpoints"] = ["shared/contracts/api_spec.json"]
    v._recalculate_score(acc, api_report="")
    assert acc["status"] != "passed"


def test_empty_contract_project_unaffected() -> None:
    """No api project (no stats, no api_score) → passed still reachable.

    Empty-contract / no-backend deliveries have total=0 and no claimed
    endpoints, so the api-error gate must not fire.
    """
    v = _make_validator({"total": 0, "errors_404_500": 0})
    acc = {
        "score": 0.95,
        "per_requirement": {
            "req-1": {"owner": "frontend", "passed": True, "score": 1.0},
        },
        # no api_score → frontend-only, no api dimension
        "ux_score": 95.0,
    }
    v._recalculate_score(acc, api_report="")
    assert acc["status"] == "passed"
