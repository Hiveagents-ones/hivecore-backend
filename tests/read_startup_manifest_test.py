# -*- coding: utf-8 -*-
"""Tests for orchestration.container_orchestrator._read_startup_manifest.

Regression: multi-repo projects (frontend + backend split) wrote the
startup manifest under ``/workspace/delivery/<repo>/startup_manifest.json``
but the reader only inspected ``/workspace/shared/*`` and the single
top-level ``/workspace/delivery/startup_manifest.json``.  The container
then dropped to Standby mode and the PreviewSession froze on
``status=building`` (project 731 incident).
"""
import json
import os
from unittest.mock import patch

import pytest


def _write(path: str, payload: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f)


@pytest.fixture()
def fake_workspace(tmp_path, monkeypatch):
    """Mount tmp_path as /workspace via glob and open patches.

    The function under test hard-codes ``/workspace/...`` paths, so we
    monkey-patch ``glob.glob`` and ``builtins.open`` to redirect those
    paths to tmp_path subdirectories.
    """
    import glob
    import builtins

    workspace = tmp_path / "workspace"
    real_glob = glob.glob
    real_open = builtins.open

    def fake_glob(pattern, **kwargs):
        if isinstance(pattern, str) and pattern.startswith("/workspace/"):
            return real_glob(str(workspace) + pattern[len("/workspace"):], **kwargs)
        return real_glob(pattern, **kwargs)

    def fake_open(path, *args, **kwargs):
        if isinstance(path, str) and path.startswith("/workspace/"):
            path = str(workspace) + path[len("/workspace"):]
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(glob, "glob", fake_glob)
    monkeypatch.setattr(builtins, "open", fake_open)
    # The orchestrator module imports glob as _glob; patch its reference too.
    import orchestration.container_orchestrator as co
    monkeypatch.setattr(co, "_glob", glob, raising=False)
    return workspace


def _read_manifest():
    from orchestration.container_orchestrator import _read_startup_manifest
    return _read_startup_manifest()


class TestReadStartupManifest:
    def test_no_manifest_returns_none(self, fake_workspace):
        assert _read_manifest() is None

    def test_legacy_top_level_manifest(self, fake_workspace):
        _write(
            str(fake_workspace / "delivery" / "startup_manifest.json"),
            {
                "project_type": "frontend",
                "services": [{"name": "app", "port": 3000}],
            },
        )
        m = _read_manifest()
        assert m is not None
        assert m["project_type"] == "frontend"
        assert m["services"] == [{"name": "app", "port": 3000}]

    def test_per_repo_manifest_under_delivery(self, fake_workspace):
        # The 731-incident shape: manifest only inside <repo>/ dir.
        _write(
            str(fake_workspace / "delivery" / "frontend" / "startup_manifest.json"),
            {
                "project_type": "frontend",
                "services": [{"name": "web", "port": 3010}],
            },
        )
        m = _read_manifest()
        assert m is not None, (
            "multi-repo manifest under /workspace/delivery/<repo>/ "
            "must be picked up — this was the 731 regression"
        )
        assert m["services"] == [{"name": "web", "port": 3010}]

    def test_per_repo_manifests_merge_services(self, fake_workspace):
        _write(
            str(fake_workspace / "delivery" / "frontend" / "startup_manifest.json"),
            {"project_type": "frontend", "services": [{"name": "web", "port": 3010}]},
        )
        _write(
            str(fake_workspace / "delivery" / "backend" / "startup_manifest.json"),
            {"project_type": "backend", "services": [{"name": "api", "port": 3001}]},
        )
        m = _read_manifest()
        assert m is not None
        names = sorted(s["name"] for s in m["services"])
        assert names == ["api", "web"]

    def test_legacy_and_per_repo_both_kept(self, fake_workspace):
        # Legacy top-level + per-repo coexist (e.g. during migration).
        _write(
            str(fake_workspace / "delivery" / "startup_manifest.json"),
            {"project_type": "fullstack", "services": [{"name": "legacy", "port": 80}]},
        )
        _write(
            str(fake_workspace / "delivery" / "backend" / "startup_manifest.json"),
            {"project_type": "backend", "services": [{"name": "api", "port": 3001}]},
        )
        m = _read_manifest()
        names = sorted(s["name"] for s in m["services"])
        assert names == ["api", "legacy"]

    def test_single_repo_layout_directly_under_workspace(self, fake_workspace):
        # Project 714 shape: /workspace/<repo>/startup_manifest.json
        # (no /workspace/delivery/ wrapper at all).
        _write(
            str(fake_workspace / "frontend" / "startup_manifest.json"),
            {
                "project_type": "frontend",
                "services": [{"name": "weather", "port": 3000}],
            },
        )
        m = _read_manifest()
        assert m is not None, (
            "single-repo layout under /workspace/<repo>/ must be picked up — "
            "this was the 714 regression"
        )
        assert m["services"] == [{"name": "weather", "port": 3000}]

    def test_per_repo_manifest_with_broken_json_does_not_block(self, fake_workspace):
        # One broken manifest must not prevent the other from loading.
        good_path = fake_workspace / "delivery" / "frontend" / "startup_manifest.json"
        os.makedirs(good_path.parent, exist_ok=True)
        good_path.write_text(
            json.dumps({"services": [{"name": "web", "port": 3010}]}),
        )
        bad_path = fake_workspace / "delivery" / "backend" / "startup_manifest.json"
        os.makedirs(bad_path.parent, exist_ok=True)
        bad_path.write_text("{not json")

        m = _read_manifest()
        assert m is not None
        assert any(s["name"] == "web" for s in m["services"])
