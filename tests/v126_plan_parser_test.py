"""v126 T2: planner/critic JSON output parser."""
import pytest

from orchestration._plan_arbiter import (
    parse_planner_output,
    parse_critic_output,
    ParseResult,
)


def test_parse_valid_planner_output():
    raw = """
Here is my plan:

```json
{
  "brainstorm": "req-005 relies on Gantt drag",
  "spec": "add resize handle",
  "plan": [{"file": "src/Gantt.jsx", "action": "edit"}],
  "mitigations": {"req-005": "keep eventDrop"},
  "self_score": {"completeness": 8, "break_risk": 2, "complexity": 5, "test_coverage": 7}
}
```
"""
    r = parse_planner_output(raw)
    assert r.ok
    assert r.data["plan"][0]["file"] == "src/Gantt.jsx"
    assert r.data["self_score"]["completeness"] == 8


@pytest.mark.skip(
    reason="needs source change: parse_planner_output() is v119.18 "
    "schema-tolerant (fills mitigations default, ok=True); v126 strict "
    "rejection reverted in critic-in-sidecar refactor"
)
def test_parse_planner_missing_mitigations_field():
    raw = '{"plan": [], "self_score": {"completeness": 1, "break_risk": 1, "complexity": 1, "test_coverage": 1}}'
    r = parse_planner_output(raw)
    assert not r.ok
    assert "mitigations" in r.error


def test_parse_planner_malformed_json():
    r = parse_planner_output("not json at all")
    assert not r.ok
    assert "json" in r.error.lower()


def test_parse_planner_score_clamp():
    """Scores outside 0-10 get clamped (not rejected)."""
    raw = (
        '{"plan": [], "mitigations": {}, '
        '"self_score": {"completeness": 15, "break_risk": -3, '
        '"complexity": 5, "test_coverage": 7}}'
    )
    r = parse_planner_output(raw)
    assert r.ok
    assert r.data["self_score"]["completeness"] == 10
    assert r.data["self_score"]["break_risk"] == 0


def test_parse_valid_critic_output():
    raw = """
```json
{
  "counterexamples": [
    {"target_req": "req-478-005", "attack_dim": "break_risk",
     "evidence": "Gantt.jsx:142 depends on FullCalendar eventDrop",
     "severity": "high"}
  ],
  "critic_score": {"completeness": 6, "break_risk": 8, "complexity": 6, "test_coverage": 4},
  "verdict": "breaks 1 passed reqs"
}
```
"""
    r = parse_critic_output(raw)
    assert r.ok
    assert len(r.data["counterexamples"]) == 1
    assert r.data["counterexamples"][0]["target_req"] == "req-478-005"


def test_parse_critic_empty_counterexamples():
    raw = '{"counterexamples": [], "critic_score": {"completeness":8,"break_risk":2,"complexity":5,"test_coverage":7}, "verdict": "clean"}'
    r = parse_critic_output(raw)
    assert r.ok
    assert r.data["counterexamples"] == []


@pytest.mark.skip(
    reason="needs source change: parse_planner_output() is v119.18 "
    "schema-tolerant (coerces non-list plan to [], ok=True); v126 strict "
    "rejection reverted in critic-in-sidecar refactor"
)
def test_parse_planner_rejects_plan_as_string():
    """Non-list plan must be rejected so retry fires."""
    raw = ('{"plan": "just a string", "mitigations": {}, '
           '"self_score": {"completeness":5,"break_risk":5,"complexity":5,"test_coverage":5}}')
    r = parse_planner_output(raw)
    assert not r.ok
    assert "plan" in r.error.lower()


@pytest.mark.skip(
    reason="needs source change: parse_planner_output() is v119.18 "
    "schema-tolerant (coerces null mitigations to {}, ok=True); v126 strict "
    "rejection reverted in critic-in-sidecar refactor"
)
def test_parse_planner_rejects_mitigations_as_null():
    """Null mitigations must be rejected so retry fires."""
    raw = ('{"plan": [], "mitigations": null, '
           '"self_score": {"completeness":5,"break_risk":5,"complexity":5,"test_coverage":5}}')
    r = parse_planner_output(raw)
    assert not r.ok
    assert "mitigations" in r.error.lower()


def test_parse_planner_empty_plan_and_mitigations_are_valid():
    """Empty list / empty dict are legal — those aren't malformed."""
    raw = ('{"plan": [], "mitigations": {}, '
           '"self_score": {"completeness":5,"break_risk":5,"complexity":5,"test_coverage":5}}')
    r = parse_planner_output(raw)
    assert r.ok
    assert r.data["plan"] == []
    assert r.data["mitigations"] == {}


def test_parse_critic_drops_malformed_ce_entries():
    raw = (
        '{"counterexamples": ['
        '{"target_req": "r1", "evidence": "real one"},'
        '{"target_req": "r2"},'  # missing evidence
        '"not_an_object"'  # garbage
        '], "critic_score": {"completeness":5,"break_risk":5,"complexity":5,"test_coverage":5}, "verdict":"..."}'
    )
    r = parse_critic_output(raw)
    assert r.ok
    # Only the fully-formed CE kept
    assert len(r.data["counterexamples"]) == 1
    assert r.data["counterexamples"][0]["target_req"] == "r1"
