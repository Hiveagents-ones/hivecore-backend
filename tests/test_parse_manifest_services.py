# -*- coding: utf-8 -*-
"""Tests for ``_parse_manifest_services`` (container_orchestrator).

Regression anchor for round bd5578b1: an agent-written startup
manifest listed a bare string inside ``services`` and the unguarded
``svc.get("port", 0)`` raised ``AttributeError``, failing the whole
fix round after the rework board had already succeeded.
"""
import json

import pytest

from orchestration.container_orchestrator import _parse_manifest_services


def _write(path, payload) -> str:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def test_normal_services_collected(tmp_path):
    p = _write(tmp_path / "startup_manifest.json", {
        "services": [
            {"name": "backend", "port": 3001},
            {"name": "frontend", "port": 3000},
        ],
    })
    services = _parse_manifest_services([p])
    assert [(s["name"], s["port"]) for s in services] == [
        ("backend", 3001), ("frontend", 3000),
    ]


def test_string_service_entry_skipped(tmp_path):
    p = _write(tmp_path / "startup_manifest.json", {
        "services": ["backend", {"name": "frontend", "port": 3000}],
    })
    services = _parse_manifest_services([p])
    assert [(s["name"], s["port"]) for s in services] == [
        ("frontend", 3000),
    ]


def test_non_object_manifest_root_skipped(tmp_path):
    p = _write(tmp_path / "startup_manifest.json", ["not", "a", "dict"])
    assert _parse_manifest_services([p]) == []


def test_duplicate_ports_deduplicated(tmp_path):
    p1 = _write(tmp_path / "startup_a.json", {
        "services": [{"name": "svc-a", "port": 3001}],
    })
    p2 = _write(tmp_path / "startup_b.json", {
        "services": [{"name": "svc-b", "port": 3001}],
    })
    services = _parse_manifest_services([p1, p2])
    assert [s["name"] for s in services] == ["svc-a"]


def test_zero_or_missing_port_skipped(tmp_path):
    p = _write(tmp_path / "startup_manifest.json", {
        "services": [{"name": "no-port"}, {"name": "zero", "port": 0}],
    })
    assert _parse_manifest_services([p]) == []


def test_invalid_json_file_skipped(tmp_path):
    p = tmp_path / "startup_manifest.json"
    p.write_text("{broken", encoding="utf-8")
    assert _parse_manifest_services([str(p)]) == []


def test_missing_file_skipped(tmp_path):
    assert _parse_manifest_services([str(tmp_path / "absent.json")]) == []
