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


# ---------------------------------------------------------------------------
# fake-published detection (P1-6): status=published but response_examples empty
# ---------------------------------------------------------------------------

def scan_fake_published(spec_path: str) -> list[str]:
    """Return endpoint paths where status='published' but response_examples
    is missing/empty. These are hand-edited (bypassed /verify) and give
    consumers no schema — the acceptance gate flags them as fatal.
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
    fake = []
    for path, meta in paths.items():
        if not isinstance(meta, dict):
            continue
        if meta.get("status") != "published":
            continue
        resp = meta.get("response_examples")
        if not resp or (isinstance(resp, dict) and len(resp) == 0):
            fake.append(path)
    return fake


def test_fake_published_missing_key():
    with tempfile.TemporaryDirectory() as td:
        p = _write(td, {"paths": {
            "/a": {"status": "published"},
        }})
        assert scan_fake_published(p) == ["/a"]


def test_fake_published_empty_dict():
    with tempfile.TemporaryDirectory() as td:
        p = _write(td, {"paths": {
            "/a": {"status": "published", "response_examples": {}},
        }})
        assert scan_fake_published(p) == ["/a"]


def test_fake_published_null_value():
    with tempfile.TemporaryDirectory() as td:
        p = _write(td, {"paths": {
            "/a": {"status": "published", "response_examples": None},
        }})
        assert scan_fake_published(p) == ["/a"]


def test_genuine_published_not_flagged():
    with tempfile.TemporaryDirectory() as td:
        p = _write(td, {"paths": {
            "/a": {
                "status": "published",
                "response_examples": {"200": {"id": 1, "name": "ok"}},
            },
        }})
        assert scan_fake_published(p) == []


def test_claimed_not_flagged_as_fake():
    """claimed rows are the claimed-gate's job, not fake-published's."""
    with tempfile.TemporaryDirectory() as td:
        p = _write(td, {"paths": {
            "/a": {"status": "claimed"},
        }})
        assert scan_fake_published(p) == []


def test_mixed_fake_and_genuine():
    with tempfile.TemporaryDirectory() as td:
        p = _write(td, {"paths": {
            "/good": {
                "status": "published",
                "response_examples": {"200": {"x": 1}},
            },
            "/bad1": {"status": "published"},
            "/bad2": {"status": "published", "response_examples": {}},
            "/claim": {"status": "claimed"},
        }})
        assert sorted(scan_fake_published(p)) == ["/bad1", "/bad2"]
