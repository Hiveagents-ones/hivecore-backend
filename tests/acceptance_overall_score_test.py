"""Regression tests for AcceptanceValidator overall score logic.

Covers the v126.5 fix: pure frontend projects with no UX phase
should not be capped at 0.70.
"""

from orchestration._acceptance import AcceptanceValidator


def _fe_per_req(n: int = 3) -> dict:
    """Build per_req dict with `n` frontend-owner entries."""
    return {
        f"req-{i}": {"owner": "frontend", "passed": True, "score": 1.0}
        for i in range(n)
    }


def _backend_per_req() -> dict:
    """Per_req with mixed frontend + backend owners."""
    return {
        "req-1": {"owner": "frontend", "passed": True, "score": 1.0},
        "req-2": {"owner": "backend", "passed": True, "score": 1.0},
    }


def test_is_frontend_only_true_for_pure_fe() -> None:
    assert (
        AcceptanceValidator._is_frontend_only_project(_fe_per_req())
        is True
    )


def test_is_frontend_only_false_for_mixed() -> None:
    assert (
        AcceptanceValidator._is_frontend_only_project(_backend_per_req())
        is False
    )


def test_is_frontend_only_false_for_empty() -> None:
    assert (
        AcceptanceValidator._is_frontend_only_project({}) is False
    )


def test_is_frontend_only_false_for_owner_missing() -> None:
    # Conservative: if no owner field, don't assume frontend.
    per_req = {"req-1": {"passed": True, "score": 1.0}}
    assert (
        AcceptanceValidator._is_frontend_only_project(per_req) is False
    )
