"""Tests for orchestration.event_bus.EventBus."""

import sys
import os
import time

# Make the backend package importable without Django
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from orchestration.event_bus import EventBus


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_bus() -> EventBus:
    return EventBus()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_publish_and_get_events():
    """publish 2 events, get_events returns both."""
    bus = _make_bus()
    bus.publish("orchestrator", "dependency_ready", {"req": "r1"})
    bus.publish("dept-code", "status_update", {"info": "building"})

    events = bus.get_events()
    assert len(events) == 2
    types = {e["event_type"] for e in events}
    assert types == {"dependency_ready", "status_update"}


def test_get_events_for_target():
    """Filter events by target department."""
    bus = _make_bus()
    bus.publish("orchestrator", "ping", {}, target="dept-code")
    bus.publish("orchestrator", "ping", {}, target="dept-design")
    bus.publish("orchestrator", "broadcast_msg", {}, target="")  # broadcast

    # dept-code should see its targeted event + the broadcast
    code_events = bus.get_events(target="dept-code")
    assert len(code_events) == 2
    targets = {e["target"] for e in code_events}
    assert targets == {"dept-code", ""}

    # dept-design should see its targeted event + the broadcast
    design_events = bus.get_events(target="dept-design")
    assert len(design_events) == 2

    # Unrelated dept only gets the broadcast
    other_events = bus.get_events(target="dept-qa")
    assert len(other_events) == 1
    assert other_events[0]["target"] == ""


def test_claim_requirement():
    """claim 3 requirements, verify all are recorded."""
    bus = _make_bus()
    bus.claim("dept-code", "req-1", "implement API")
    bus.claim("dept-design", "req-2", "create UI mockup")
    bus.claim("dept-qa", "req-3", "write acceptance tests")

    all_claims = bus.get_claims()
    assert len(all_claims) == 3
    req_ids = {c["req_id"] for c in all_claims}
    assert req_ids == {"req-1", "req-2", "req-3"}


def test_get_claims_by_dept():
    """Filter claims by department."""
    bus = _make_bus()
    bus.claim("dept-code", "req-1", "backend")
    bus.claim("dept-code", "req-2", "backend part 2")
    bus.claim("dept-design", "req-1", "frontend")

    code_claims = bus.get_claims(dept="dept-code")
    assert len(code_claims) == 2
    assert all(c["dept"] == "dept-code" for c in code_claims)

    design_claims = bus.get_claims(dept="dept-design")
    assert len(design_claims) == 1
    assert design_claims[0]["req_id"] == "req-1"


def test_unclaimed_requirements():
    """get_unclaimed returns req_ids with no claim."""
    bus = _make_bus()
    bus.claim("dept-code", "req-1", "implement")
    bus.claim("dept-design", "req-2", "design")

    all_reqs = {"req-1", "req-2", "req-3", "req-4"}
    unclaimed = bus.get_unclaimed(all_reqs)
    assert unclaimed == {"req-3", "req-4"}


def test_publish_dept_complete():
    """Track completion; all_departments_complete is False until all publish dept_complete."""
    bus = _make_bus()
    dept_ids = {"dept-code", "dept-design", "dept-qa"}

    bus.publish("dept-code", "dept_complete", {"summary": "done"})
    assert not bus.all_departments_complete(dept_ids)

    bus.publish("dept-design", "dept_complete", {"summary": "done"})
    assert not bus.all_departments_complete(dept_ids)

    bus.publish("dept-qa", "dept_complete", {"summary": "done"})
    assert bus.all_departments_complete(dept_ids)

    # reset_completion for one dept
    bus.reset_completion("dept-qa")
    assert not bus.all_departments_complete(dept_ids)

    # reset_completion all
    bus.reset_completion()
    assert not bus.all_departments_complete(dept_ids)


def test_publish_fix_request():
    """Publish a targeted fix_request; verify it appears only for the right target."""
    bus = _make_bus()
    bus.publish(
        "orchestrator",
        "fix_request",
        {"issue": "test failure", "req_id": "req-5"},
        target="dept-code",
    )
    bus.publish(
        "dept-code",
        "status_update",
        {"info": "acknowledged"},
        target="orchestrator",
    )

    # dept-code should see the fix_request
    code_events = bus.get_events(target="dept-code")
    assert len(code_events) == 1
    assert code_events[0]["event_type"] == "fix_request"
    assert code_events[0]["payload"]["req_id"] == "req-5"

    # orchestrator sees the status_update
    orch_events = bus.get_events(target="orchestrator")
    assert len(orch_events) == 1
    assert orch_events[0]["event_type"] == "status_update"

    # Unrelated dept sees nothing (no broadcast)
    qa_events = bus.get_events(target="dept-qa")
    assert len(qa_events) == 0
