"""Tests for file-based persistence in orchestration.event_bus.EventBus."""

import json
import os
import sys
import tempfile
import time

# Make the backend package importable without Django
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from orchestration.event_bus import EventBus


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_write_event_file():
    """publish() writes a JSON file to events_dir."""
    with tempfile.TemporaryDirectory() as events_dir:
        bus = EventBus(events_dir=events_dir)
        bus.publish("dept-code", "dependency_ready", {"req": "r1"}, target="")

        files = list(sorted(p for p in os.listdir(events_dir) if p.endswith(".json")))
        assert len(files) == 1
        assert files[0].startswith("evt_")

        data = json.loads(open(os.path.join(events_dir, files[0])).read())
        assert data["source"] == "dept-code"
        assert data["event_type"] == "dependency_ready"
        assert data["payload"] == {"req": "r1"}
        assert data["target"] == ""
        assert "timestamp" in data


def test_read_events_from_files():
    """scan_events() reads externally-written JSON files into memory."""
    with tempfile.TemporaryDirectory() as events_dir:
        # Write an event file manually (simulates another process)
        ts = time.time()
        event_data = {
            "source": "dept-design",
            "event_type": "dept_complete",
            "payload": {"summary": "done"},
            "target": "",
            "timestamp": ts,
        }
        fname = f"evt_{int(ts * 1000)}.json"
        with open(os.path.join(events_dir, fname), "w") as f:
            json.dump(event_data, f)

        bus = EventBus(events_dir=events_dir)
        # No events in memory yet (file was written before bus.publish())
        assert len(bus.get_events()) == 0

        new_count = bus.scan_events()
        assert new_count == 1

        events = bus.get_events()
        assert len(events) == 1
        assert events[0]["source"] == "dept-design"
        assert events[0]["event_type"] == "dept_complete"

        # dept_complete should update _completed_depts
        assert bus.all_departments_complete({"dept-design"})

        # scan_events again — should NOT double-count
        new_count2 = bus.scan_events()
        assert new_count2 == 0
        assert len(bus.get_events()) == 1


def test_claim_file_written():
    """claim() writes a JSON file to claims_dir."""
    with tempfile.TemporaryDirectory() as claims_dir:
        bus = EventBus(claims_dir=claims_dir)
        bus.claim("dept-code", "req-1", "implement API")

        files = list(sorted(p for p in os.listdir(claims_dir) if p.endswith(".json")))
        assert len(files) == 1
        assert files[0].startswith("claim_")

        data = json.loads(open(os.path.join(claims_dir, files[0])).read())
        assert data["dept"] == "dept-code"
        assert data["req_id"] == "req-1"
        assert data["scope"] == "implement API"
        assert "timestamp" in data


def test_scan_claims_from_files():
    """scan_claims() reads externally-written JSON files into memory."""
    with tempfile.TemporaryDirectory() as claims_dir:
        # Write a claim file manually (simulates another process)
        ts = time.time()
        claim_data = {
            "dept": "dept-design",
            "req_id": "req-2",
            "scope": "create UI mockup",
            "timestamp": ts,
        }
        fname = f"claim_{int(ts * 1000)}.json"
        with open(os.path.join(claims_dir, fname), "w") as f:
            json.dump(claim_data, f)

        bus = EventBus(claims_dir=claims_dir)
        # No claims in memory yet
        assert len(bus.get_claims()) == 0

        new_count = bus.scan_claims()
        assert new_count == 1

        claims = bus.get_claims()
        assert len(claims) == 1
        assert claims[0]["dept"] == "dept-design"
        assert claims[0]["req_id"] == "req-2"

        # scan_claims again — should NOT double-count
        new_count2 = bus.scan_claims()
        assert new_count2 == 0
        assert len(bus.get_claims()) == 1


def test_backward_compat_no_dir():
    """EventBus() with no dirs still works purely in-memory."""
    bus = EventBus()

    # publish works
    bus.publish("orchestrator", "dependency_ready", {"x": 1})
    events = bus.get_events()
    assert len(events) == 1
    assert events[0]["event_type"] == "dependency_ready"

    # claim works
    bus.claim("dept-code", "req-1", "backend")
    claims = bus.get_claims()
    assert len(claims) == 1
    assert claims[0]["dept"] == "dept-code"

    # scan methods return 0 without error
    assert bus.scan_events() == 0
    assert bus.scan_claims() == 0

    # dept_complete tracking still works
    bus.publish("dept-code", "dept_complete", {})
    assert bus.all_departments_complete({"dept-code"})
