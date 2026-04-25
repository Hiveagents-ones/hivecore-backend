"""Unit tests for peer-comm hooks _common helpers.

These tests run in the host Python (not in the container) and point
env vars at temp dirs so they don't need an actual container mount.
"""
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest


def _import_common(tmp_shared: Path):
    """Import _common.py with env vars pointing at a temp shared dir."""
    os.environ["PEER_COMM_EVENTS_DIR"] = str(tmp_shared / "events")
    os.environ["PEER_COMM_CONTRACTS_DIR"] = str(tmp_shared / "contracts")
    # Force reimport fresh
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "deploy" / "agent" / "hooks"))
    if "_common" in sys.modules:
        del sys.modules["_common"]
    import _common  # type: ignore
    return _common


def test_cursor_roundtrip_and_missing(tmp_path):
    c = _import_common(tmp_path)
    # Missing cursor → 0
    assert c.read_cursor("a1") == 0
    c.write_cursor("a1", 12345)
    assert c.read_cursor("a1") == 12345
    # Overwrite
    c.write_cursor("a1", 99999)
    assert c.read_cursor("a1") == 99999


def test_cursor_malformed_returns_zero(tmp_path):
    c = _import_common(tmp_path)
    (c.CURSOR_DIR).mkdir(parents=True, exist_ok=True)
    (c.CURSOR_DIR / "a1.cursor").write_text("not-a-number")
    assert c.read_cursor("a1") == 0


def test_list_new_events_filters_ts_target_self(tmp_path):
    c = _import_common(tmp_path)
    c.EVENTS_DIR.mkdir(parents=True, exist_ok=True)

    def _evt(ts, frm, target="", etype="contracts_published", payload=None):
        (c.EVENTS_DIR / f"evt_{ts}_{frm}.json").write_text(json.dumps({
            "from": frm, "event_type": etype, "target": target,
            "ts": ts, "payload": payload or {"endpoints": ["/a"]},
        }))

    _evt(100, "backend")         # broadcast, old (cursor 150) → skip
    _evt(200, "backend")         # broadcast → include
    _evt(300, "frontend")        # from == self → skip
    _evt(400, "backend", target="other-agent")  # target other → skip
    _evt(500, "backend", target="frontend")     # target me → include
    c.write_cursor("frontend", 150)

    evts = c.list_new_events("frontend")
    ts_set = {e["ts"] for e in evts}
    assert ts_set == {200, 500}, ts_set


def test_list_new_events_skips_corrupted(tmp_path):
    c = _import_common(tmp_path)
    c.EVENTS_DIR.mkdir(parents=True, exist_ok=True)
    (c.EVENTS_DIR / "evt_100_x.json").write_text("not json at all")
    (c.EVENTS_DIR / "evt_200_backend.json").write_text(json.dumps({
        "from": "backend", "event_type": "contracts_published",
        "target": "", "ts": 200, "payload": {"endpoints": ["/a"]},
    }))
    evts = c.list_new_events("frontend")
    assert [e["ts"] for e in evts] == [200]


def test_format_event_contracts_published(tmp_path):
    c = _import_common(tmp_path)
    s = c.format_event({
        "from": "backend-01", "event_type": "contracts_published",
        "ts": 1, "payload": {"endpoints": ["/api/login", "/api/logout"]},
    })
    assert "[Peer Mailbox]" in s
    assert "backend-01" in s
    assert "/api/login" in s and "/api/logout" in s
    assert "replace it with a real call" in s


def test_load_spec_missing(tmp_path):
    c = _import_common(tmp_path)
    assert c.load_spec() == {}


def test_load_spec_ok(tmp_path):
    c = _import_common(tmp_path)
    c.CONTRACTS_DIR.mkdir(parents=True, exist_ok=True)
    (c.CONTRACTS_DIR / "api_spec.json").write_text(json.dumps({
        "paths": {"/x": {"status": "claimed"}}
    }))
    spec = c.load_spec()
    assert spec["paths"]["/x"]["status"] == "claimed"


def test_load_spec_malformed_returns_empty(tmp_path):
    c = _import_common(tmp_path)
    c.CONTRACTS_DIR.mkdir(parents=True, exist_ok=True)
    (c.CONTRACTS_DIR / "api_spec.json").write_text("{ not valid")
    assert c.load_spec() == {}
