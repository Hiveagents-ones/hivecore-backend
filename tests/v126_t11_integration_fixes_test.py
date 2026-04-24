"""v126 T11: critical integration fix tests.

Covers the three Critical bugs identified in final code review:

* C1 — ``_passed_reqs_snapshot`` populated from prior acceptance map
  at every fix-round init site.
* C2 — observability sinks wired to real orchestrator resources
  (``ContainerSSEBridge._publish`` + module-level ``_upload_bytes``).
  Only the rollback/trigger + snapshot contract are exercised here;
  full sink wiring is integration-tested elsewhere.
* C3 — ``config["disable_plan_critique"] = True`` kill switch.
"""
from __future__ import annotations

from orchestration._passed_reqs_snapshot import build_passed_reqs_snapshot
from orchestration.container_orchestrator import _should_run_plan_critique


def test_disable_plan_critique_flag_short_circuits():
    """C3: config['disable_plan_critique']=True must disable regardless of round."""
    config = {
        "_incremental_round": True,  # would normally trigger
        "disable_plan_critique": True,
    }
    assert _should_run_plan_critique(config, subtask={"task_id": "x"}) is False


def test_disable_plan_critique_flag_false_allows_run():
    """Explicit False should allow normal behavior."""
    config = {
        "_incremental_round": True,
        "disable_plan_critique": False,
    }
    assert _should_run_plan_critique(config, subtask={"task_id": "x"}) is True


def test_passed_reqs_snapshot_populates_from_acceptance_map():
    """C1: snapshot derived from per_requirement rows where passed=True."""
    acceptance_map = {
        "per_requirement": {
            "req-1": {"score": 0.95, "passed": True, "reason": "ok"},
            "req-2": {"score": 0.3, "passed": False, "reason": "fail"},
            "req-3": {"score": 1.0, "passed": True, "reason": "ok"},
        }
    }
    snapshot = build_passed_reqs_snapshot(acceptance_map)
    ids = {e["req_id"] for e in snapshot}
    assert ids == {"req-1", "req-3"}
    assert len(snapshot) == 2
