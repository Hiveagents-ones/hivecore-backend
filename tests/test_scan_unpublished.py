"""Unit tests for the claimed→fail acceptance gate scan logic.

Pure-logic reference implementation identical to what _acceptance.py inlines.
"""
import json
import os
import tempfile


def scan_unpublished_endpoints(spec_path: str) -> list[str]:
    """Return endpoint paths still in status='claimed' (backward compatible).

    - Non-existent spec → []
    - spec without 'paths' key → []
    - endpoints without 'status' field → ignored (backward compat)
    - paths not a dict → []
    """
    if not os.path.exists(spec_path):
        return []
    try:
        with open(spec_path) as f:
            spec = json.load(f)
    except (json.JSONDecodeError, OSError):
        return []
    paths = spec.get("paths")
    if not isinstance(paths, dict):
        return []
    claimed = []
    for path, meta in paths.items():
        if not isinstance(meta, dict):
            continue
        if meta.get("status") == "claimed":
            claimed.append(path)
    return claimed


def _write(tmpdir, content):
    path = os.path.join(tmpdir, "api_spec.json")
    with open(path, "w") as f:
        if isinstance(content, str):
            f.write(content)
        else:
            json.dump(content, f)
    return path


def test_missing_spec():
    with tempfile.TemporaryDirectory() as td:
        assert scan_unpublished_endpoints(os.path.join(td, "nope.json")) == []


def test_empty_spec():
    with tempfile.TemporaryDirectory() as td:
        assert scan_unpublished_endpoints(_write(td, {})) == []


def test_all_published():
    with tempfile.TemporaryDirectory() as td:
        p = _write(td, {"paths": {
            "/a": {"status": "published"},
            "/b": {"status": "published"},
        }})
        assert scan_unpublished_endpoints(p) == []


def test_partial_claimed():
    with tempfile.TemporaryDirectory() as td:
        p = _write(td, {"paths": {
            "/a": {"status": "published"},
            "/b": {"status": "claimed"},
            "/c": {"status": "claimed"},
        }})
        assert set(scan_unpublished_endpoints(p)) == {"/b", "/c"}


def test_all_claimed():
    with tempfile.TemporaryDirectory() as td:
        p = _write(td, {"paths": {
            "/a": {"status": "claimed"},
            "/b": {"status": "claimed"},
        }})
        assert set(scan_unpublished_endpoints(p)) == {"/a", "/b"}


def test_legacy_spec_no_status_is_ignored():
    """Backward-compat: old projects without 'status' field must not fail."""
    with tempfile.TemporaryDirectory() as td:
        p = _write(td, {"paths": {
            "/legacy1": {"method": "GET"},
            "/legacy2": {"method": "POST"},
        }})
        assert scan_unpublished_endpoints(p) == []


def test_mixed_legacy_new():
    with tempfile.TemporaryDirectory() as td:
        p = _write(td, {"paths": {
            "/old": {"method": "GET"},
            "/new_claimed": {"status": "claimed"},
            "/new_published": {"status": "published"},
        }})
        assert scan_unpublished_endpoints(p) == ["/new_claimed"]


def test_malformed_paths_is_list():
    with tempfile.TemporaryDirectory() as td:
        p = _write(td, {"paths": [{"path": "/x"}, {"path": "/y"}]})
        assert scan_unpublished_endpoints(p) == []


def test_malformed_meta_is_string():
    with tempfile.TemporaryDirectory() as td:
        p = _write(td, {"paths": {"/bad": "not-a-dict"}})
        assert scan_unpublished_endpoints(p) == []


def test_broken_json():
    with tempfile.TemporaryDirectory() as td:
        p = _write(td, "{this is not json")
        assert scan_unpublished_endpoints(p) == []
