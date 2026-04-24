"""v126 T9: degradation — per-round failure tracker."""
from orchestration.container_orchestrator import (
    _PlanCritiqueDegradationTracker,
)


def test_tracker_initial_state_not_degraded():
    t = _PlanCritiqueDegradationTracker(threshold=0.5)
    assert t.is_degraded() is False


def test_tracker_degrades_after_50pct_failures():
    t = _PlanCritiqueDegradationTracker(threshold=0.5, min_samples=4)
    t.record(success=False)  # 1/1 = 100%
    assert t.is_degraded() is False  # still under min_samples
    t.record(success=False)
    t.record(success=False)
    t.record(success=False)  # 4/4 = 100% failure → degraded
    assert t.is_degraded() is True


def test_tracker_stays_normal_under_threshold():
    t = _PlanCritiqueDegradationTracker(threshold=0.5, min_samples=4)
    t.record(success=True)
    t.record(success=False)
    t.record(success=True)
    t.record(success=True)
    # 1/4 = 25% fail → under 50%
    assert t.is_degraded() is False


def test_tracker_counts_only_hard_failures():
    """force_pass counts as success because plan was admitted; only setup
    failures (None returned from _run_plan_critique_for_subtask) count
    as hard failures."""
    t = _PlanCritiqueDegradationTracker(threshold=0.5, min_samples=2)
    t.record(success=True)   # pass
    t.record(success=True)   # force_pass admitted as ok
    assert t.is_degraded() is False
