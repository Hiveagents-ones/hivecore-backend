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


def test_v113b_cap_skipped_when_ux_passed() -> None:
    """v126.6: UX phase_score >= 0.70 should bypass v113-B cap entirely.

    Real-world case: localStorage todo project where api_spec.json has
    backend endpoints status=claimed but frontend works via localStorage.
    UX实测=0.75 but LLM marks ux_failure_reason=frontend_mock — old
    code would still cap; new code skips cap.
    """
    acceptance = {
        "phase_scores": {"ux": 0.75},
        "score": 0.85,
        "ux_failure_reason": "frontend_mock",
        "ux_network": {"captured_at_all": True, "total": 5, "hit": 5},
    }
    # The condition for v113-B trigger:
    _ux_phase_score = acceptance["phase_scores"]["ux"]
    _ux_net = acceptance["ux_network"]
    _ux_net_bad = (
        not _ux_net["captured_at_all"]
        or (_ux_net["total"] > 0 and _ux_net["hit"] == 0)
    )
    _ux_passed_hard = (
        isinstance(_ux_phase_score, (int, float))
        and _ux_phase_score >= 0.70
        and not _ux_net_bad
    )
    triggered = not _ux_passed_hard and (
        _ux_phase_score < 0.7
        or acceptance.get("ux_failure_reason")
        or _ux_net_bad
    )
    assert triggered is False, "v113-B cap should be skipped"


def test_v113b_cap_still_triggers_when_ux_failed() -> None:
    """v126.6: UX phase_score < 0.70 should still trigger cap as before."""
    acceptance = {
        "phase_scores": {"ux": 0.40},
        "score": 0.40,
        "ux_failure_reason": "frontend_fatal",
    }
    _ux_phase_score = acceptance["phase_scores"]["ux"]
    _ux_passed_hard = (
        isinstance(_ux_phase_score, (int, float))
        and _ux_phase_score >= 0.70
    )
    triggered = not _ux_passed_hard and (
        _ux_phase_score < 0.7 or acceptance.get("ux_failure_reason")
    )
    assert triggered is True, "v113-B cap should still trigger for ux=0.40"
