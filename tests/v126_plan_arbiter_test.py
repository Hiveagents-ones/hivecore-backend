"""v126 T1: Arbiter decision matrix tests."""
from orchestration._plan_arbiter import (
    ArbiterDecision,
    arbitrate,
    score_diff,
)


# Fixture: score dicts
def _score(completeness=8, break_risk=2, complexity=5, test_coverage=7):
    return {
        "completeness": completeness,
        "break_risk": break_risk,
        "complexity": complexity,
        "test_coverage": test_coverage,
    }


def test_pass_when_no_counterexamples_and_diff_within_threshold():
    d = arbitrate(
        iter_idx=1,
        planner_score=_score(),
        critic_score=_score(completeness=7, break_risk=3),  # diff 1/1
        counterexamples=[],
        cap=5,
    )
    assert d.verdict == "pass"
    assert d.reason.startswith("clean")


def test_loop_when_counterexamples_present():
    d = arbitrate(
        iter_idx=1,
        planner_score=_score(),
        critic_score=_score(break_risk=8),
        counterexamples=[{"target_req": "req-1", "evidence": "..."}],
        cap=5,
    )
    assert d.verdict == "loop"


def test_force_pass_when_cap_reached():
    d = arbitrate(
        iter_idx=5,
        planner_score=_score(),
        critic_score=_score(break_risk=9),
        counterexamples=[{"target_req": "req-1", "evidence": "..."}],
        cap=5,
    )
    assert d.verdict == "force_pass"
    assert "cap_exhausted" in d.reason


def test_cognitive_divergence_passes_after_one_revision():
    # No CE but score diff > threshold → 认知分歧一轮修订后 pass
    d_iter1 = arbitrate(
        iter_idx=1,
        planner_score=_score(completeness=9, break_risk=1),
        critic_score=_score(completeness=3, break_risk=8),  # 6/7 diff, no CE
        counterexamples=[],
        cap=5,
    )
    assert d_iter1.verdict == "loop"  # 第一轮先迫修

    d_iter2 = arbitrate(
        iter_idx=2,
        planner_score=_score(completeness=9, break_risk=1),
        critic_score=_score(completeness=3, break_risk=8),
        counterexamples=[],
        cap=5,
    )
    assert d_iter2.verdict == "pass"  # 再无 CE 即通过


def test_score_diff_helper():
    diff = score_diff(_score(), _score(completeness=6, break_risk=5))
    assert diff["completeness"] == 2
    assert diff["break_risk"] == 3
    assert diff["complexity"] == 0


def test_force_pass_on_cap_even_without_counterexamples():
    """Rule 1 (cap_exhausted) must fire regardless of CE count — lock
    the fact that cap check precedes CE check in rule ordering."""
    d = arbitrate(
        iter_idx=5,
        planner_score=_score(),
        critic_score=_score(),  # identical scores, zero diff
        counterexamples=[],     # NO counterexamples
        cap=5,
    )
    assert d.verdict == "force_pass"
    assert "cap_exhausted" in d.reason
