# -*- coding: utf-8 -*-
"""Unit tests for cross-round consensus decision persistence (task 1).

Covers ``orchestration._consensus_memory``:
- key construction (tenant/project fallbacks)
- save bundles project_spec + on-disk services.json + contracts
- save/load round-trip via a mocked object store
- miss / corrupt-blob / non-dict returns ``None``
- the module carries no domain knowledge (no framework/language names)
"""
from __future__ import annotations

import json
import os

import pytest

from orchestration import _consensus_memory as cm


# ── key construction ────────────────────────────────────────────────


def test_decisions_key_basic():
    assert (
        cm._decisions_key("t1", "p1")
        == "consensus/t1/p1/decisions.json"
    )


def test_decisions_key_defaults_on_empty():
    assert (
        cm._decisions_key("", "")
        == "consensus/default/default/decisions.json"
    )


# ── _read_json ──────────────────────────────────────────────────────


def test_read_json_missing_returns_none(tmp_path):
    assert cm._read_json(str(tmp_path / "nope.json")) is None


def test_read_json_ok(tmp_path):
    p = tmp_path / "a.json"
    p.write_text(json.dumps({"x": 1}), encoding="utf-8")
    assert cm._read_json(str(p)) == {"x": 1}


def test_read_json_corrupt_returns_none(tmp_path):
    p = tmp_path / "a.json"
    p.write_text("{not json", encoding="utf-8")
    assert cm._read_json(str(p)) is None


# ── save ────────────────────────────────────────────────────────────


def _seed_shared_dir(tmp_path):
    shared = tmp_path / "shared"
    (shared / "contracts").mkdir(parents=True)
    (shared / "services.json").write_text(
        json.dumps({"services": {"backend": {"port": 3001}}}),
        encoding="utf-8",
    )
    (shared / "contracts" / "api_spec.json").write_text(
        json.dumps([{"path": "/api/x", "method": "GET"}]),
        encoding="utf-8",
    )
    return str(shared)


def test_save_bundles_and_uploads(tmp_path, monkeypatch):
    shared = _seed_shared_dir(tmp_path)
    captured: dict = {}

    def _fake_upload(key, data, content_type=""):
        captured["key"] = key
        captured["data"] = data
        captured["content_type"] = content_type
        return True

    # save lazily imports _upload_bytes from container_orchestrator
    import orchestration.container_orchestrator as co
    monkeypatch.setattr(co, "_upload_bytes", _fake_upload)

    consensus = {"repos": [{"name": "backend", "port": 3001}]}
    ok = cm.save_consensus_decisions(
        "t1", "p1", consensus, shared, round_num=2,
    )
    assert ok is True
    assert captured["key"] == "consensus/t1/p1/decisions.json"
    assert captured["content_type"] == "application/json"

    payload = json.loads(captured["data"].decode("utf-8"))
    assert payload["project_spec"] == consensus
    assert payload["services"] == {"services": {"backend": {"port": 3001}}}
    assert payload["contracts"] == [{"path": "/api/x", "method": "GET"}]
    assert payload["round"] == 2


def test_save_strips_ephemeral_agent_ownership(tmp_path, monkeypatch):
    shared = tmp_path / "shared"
    (shared / "contracts").mkdir(parents=True)
    (shared / "services.json").write_text(
        json.dumps({
            "services": {
                "frontend": {
                    "port": 3000,
                    "agents": ["old-frontend", "old-ui"],
                    "initializer_agent": "old-frontend",
                    "service_runners": ["old-frontend"],
                },
            },
        }),
        encoding="utf-8",
    )
    captured: dict = {}

    import orchestration.container_orchestrator as co
    monkeypatch.setattr(
        co,
        "_upload_bytes",
        lambda _key, data, _content_type="": (
            captured.update(data=data) or True
        ),
    )

    cm.save_consensus_decisions(
        "tenant",
        "project",
        {
            "repos": [{
                "name": "frontend",
                "agents": ["old-frontend", "old-ui"],
                "scaffold_agent": "old-frontend",
            }],
        },
        str(shared),
    )

    payload = json.loads(captured["data"].decode("utf-8"))
    repo = payload["project_spec"]["repos"][0]
    service = payload["services"]["services"]["frontend"]
    assert "agents" not in repo
    assert "scaffold_agent" not in repo
    assert "agents" not in service
    assert "initializer_agent" not in service
    assert "service_runners" not in service


def test_save_noop_on_empty_consensus(tmp_path, monkeypatch):
    shared = _seed_shared_dir(tmp_path)
    called = {"n": 0}

    import orchestration.container_orchestrator as co
    monkeypatch.setattr(
        co, "_upload_bytes",
        lambda *a, **k: called.__setitem__("n", called["n"] + 1) or True,
    )

    assert cm.save_consensus_decisions("t", "p", None, shared) is False
    assert cm.save_consensus_decisions("t", "p", {}, shared) is False
    assert called["n"] == 0


def test_save_handles_missing_shared_files(tmp_path, monkeypatch):
    # services.json / api_spec.json absent → persisted as None, no crash
    shared = str(tmp_path / "empty_shared")
    os.makedirs(shared)
    captured: dict = {}

    import orchestration.container_orchestrator as co
    monkeypatch.setattr(
        co, "_upload_bytes",
        lambda k, d, c="": captured.update(data=d) or True,
    )

    ok = cm.save_consensus_decisions(
        "t", "p", {"repos": [{"name": "r"}]}, shared,
    )
    assert ok is True
    payload = json.loads(captured["data"].decode("utf-8"))
    assert payload["services"] is None
    assert payload["contracts"] is None


# ── load ────────────────────────────────────────────────────────────


def test_load_roundtrip(monkeypatch):
    blob = {
        "project_spec": {"repos": [{"name": "backend"}]},
        "services": {"services": {}},
        "contracts": [],
        "round": 1,
    }
    monkeypatch.setattr(
        cm, "_download_bytes",
        lambda key: json.dumps(blob).encode("utf-8"),
    )
    got = cm.load_consensus_decisions("t", "p")
    assert got == blob


def test_load_miss_returns_none(monkeypatch):
    monkeypatch.setattr(cm, "_download_bytes", lambda key: None)
    assert cm.load_consensus_decisions("t", "p") is None


def test_load_corrupt_returns_none(monkeypatch):
    monkeypatch.setattr(
        cm, "_download_bytes", lambda key: b"{not json",
    )
    assert cm.load_consensus_decisions("t", "p") is None


def test_load_non_dict_returns_none(monkeypatch):
    monkeypatch.setattr(
        cm, "_download_bytes", lambda key: b"[1, 2, 3]",
    )
    assert cm.load_consensus_decisions("t", "p") is None
