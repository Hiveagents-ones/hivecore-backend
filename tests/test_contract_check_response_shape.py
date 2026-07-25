"""Tests for the Response-Shape MISMATCH detection in contract-check.

The script under test lives in the deploy repo
(``deploy/agent/skills/contract-check/contract-check.py``) and is a
standalone python file, so it is loaded by path via importlib.

Each test builds a tmp workspace (api_spec.json + frontend sources),
points the module's ``SPEC_PATH`` / ``_REPO_CANDIDATES`` at it, runs
``main()`` and asserts on the exit code and the combined output.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_SCRIPT = (
    Path(__file__).resolve().parents[2]
    / "deploy" / "agent" / "skills" / "contract-check" / "contract-check.py"
)


@pytest.fixture(scope="module")
def cc():
    """Load the contract-check script as a module (by file path).

    Returns:
        `module`:
            The loaded contract-check module.
    """
    spec = importlib.util.spec_from_file_location(
        "contract_check_skill", _SCRIPT,
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_workspace(tmp_path, spec_paths, frontend_files):
    """Build a tmp workspace with an api_spec.json and frontend sources.

    Args:
        tmp_path (`Path`):
            Pytest tmp directory.
        spec_paths (`dict`):
            Content for the spec's ``paths`` mapping.
        frontend_files (`dict`):
            Mapping of relative source path -> file content.

    Returns:
        `tuple[Path, Path]`:
            (api_spec.json path, frontend repo root).
    """
    contracts = tmp_path / "contracts"
    contracts.mkdir()
    spec_file = contracts / "api_spec.json"
    spec_file.write_text(json.dumps({"paths": spec_paths}))
    repo = tmp_path / "frontend"
    for rel, content in frontend_files.items():
        f = repo / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(content)
    return spec_file, repo


def _run(cc, monkeypatch, capsys, tmp_path, spec_paths, frontend_files):
    """Run contract-check main() against a freshly built workspace.

    Args:
        cc (`module`):
            The loaded contract-check module.
        monkeypatch (`pytest.MonkeyPatch`):
            Fixture used to point the module at the tmp workspace.
        capsys (`pytest.CaptureFixture`):
            Fixture capturing stdout/stderr.
        tmp_path (`Path`):
            Pytest tmp directory.
        spec_paths (`dict`):
            Content for the spec's ``paths`` mapping.
        frontend_files (`dict`):
            Mapping of relative source path -> file content.

    Returns:
        `tuple[int, str]`:
            (exit code, combined stdout+stderr).
    """
    spec_file, repo = _make_workspace(tmp_path, spec_paths, frontend_files)
    monkeypatch.setattr(cc, "SPEC_PATH", spec_file)
    monkeypatch.setattr(cc, "_REPO_CANDIDATES", [str(repo)])
    rc = cc.main()
    captured = capsys.readouterr()
    return rc, captured.out + captured.err


def _published(method, examples=None, **extra):
    """Build a published endpoint entry for the spec fixture.

    Args:
        method (`str`):
            HTTP method for the endpoint.
        examples (`list | None`, optional):
            ``response_examples`` payload.
        **extra:
            Additional entry fields.

    Returns:
        `dict`:
            The endpoint entry.
    """
    entry = {"method": method, "status": "published", "owner": "backend"}
    if examples is not None:
        entry["response_examples"] = examples
    entry.update(extra)
    return entry


# ── object-envelope cases ────────────────────────────────────────────

CART_SPEC = {
    "/api/cart": _published(
        "GET",
        [{"status_code": 200, "body": {"cart": [{"id": 1, "qty": 2}]}}],
    ),
}


def test_object_example_ack_only_unpack_reports(
    cc, monkeypatch, capsys, tmp_path,
):
    """example {"cart": [...]} + unpack reads only res.success -> report."""
    src = """
import axios from 'axios';
export async function loadEntries() {
  const res = await axios.get('/api/cart');
  if (res.success) {
    return true;
  }
  return false;
}
"""
    rc, out = _run(
        cc, monkeypatch, capsys, tmp_path,
        CART_SPEC, {"src/api.ts": src},
    )
    assert rc == 1
    assert "Response-Shape MISMATCH" in out
    assert "GET /api/cart" in out
    assert "cart" in out


def test_object_example_correct_unpack_not_reported(
    cc, monkeypatch, capsys, tmp_path,
):
    """Unpack references the data key (res.data.cart) -> no report."""
    src = """
import axios from 'axios';
export async function loadEntries() {
  const res = await axios.get('/api/cart');
  return res.data.cart;
}
"""
    rc, out = _run(
        cc, monkeypatch, capsys, tmp_path,
        CART_SPEC, {"src/api.ts": src},
    )
    assert rc == 0
    assert "Response-Shape MISMATCH" not in out


def test_object_example_no_unpack_at_all_not_reported(
    cc, monkeypatch, capsys, tmp_path,
):
    """Call site never reads response fields -> unknown -> no report."""
    src = """
import axios from 'axios';
export async function fireAndForget() {
  await axios.get('/api/cart');
}
"""
    rc, out = _run(
        cc, monkeypatch, capsys, tmp_path,
        CART_SPEC, {"src/api.ts": src},
    )
    assert rc == 0
    assert "Response-Shape MISMATCH" not in out


# ── bare-array-envelope cases ────────────────────────────────────────

ITEMS_ARRAY_SPEC = {
    "/api/items": _published(
        "GET",
        [{"status_code": 200, "body": [{"id": 1}, {"id": 2}]}],
    ),
}


def test_bare_array_example_object_unpack_reports(
    cc, monkeypatch, capsys, tmp_path,
):
    """example is a bare array + unpack does res.data.items -> report."""
    src = """
import axios from 'axios';
export async function loadEntries() {
  const res = await axios.get('/api/items');
  return res.data.items;
}
"""
    rc, out = _run(
        cc, monkeypatch, capsys, tmp_path,
        ITEMS_ARRAY_SPEC, {"src/api.ts": src},
    )
    assert rc == 1
    assert "Response-Shape MISMATCH" in out
    assert "BARE ARRAY" in out
    assert "GET /api/items" in out


def test_bare_array_example_array_usage_not_reported(
    cc, monkeypatch, capsys, tmp_path,
):
    """Array-style usage (res.data.map) on a bare-array body -> no report."""
    src = """
import axios from 'axios';
export async function loadEntries() {
  const res = await axios.get('/api/items');
  return res.data.map((x) => x.id);
}
"""
    rc, out = _run(
        cc, monkeypatch, capsys, tmp_path,
        ITEMS_ARRAY_SPEC, {"src/api.ts": src},
    )
    assert rc == 0
    assert "Response-Shape MISMATCH" not in out


# ── conservative skips ───────────────────────────────────────────────

def test_missing_example_not_reported(cc, monkeypatch, capsys, tmp_path):
    """Published endpoint without response_examples -> no shape check."""
    src = """
import axios from 'axios';
export async function loadEntries() {
  const res = await axios.get('/api/cart');
  if (res.success) { return true; }
  return false;
}
"""
    spec = {"/api/cart": _published("GET")}
    rc, out = _run(
        cc, monkeypatch, capsys, tmp_path, spec, {"src/api.ts": src},
    )
    assert rc == 0
    assert "Response-Shape MISMATCH" not in out


def test_unpublished_endpoint_not_reported(
    cc, monkeypatch, capsys, tmp_path,
):
    """Same fixture as the reporting case but status=claimed -> quiet."""
    src = """
import axios from 'axios';
export async function loadEntries() {
  const res = await axios.get('/api/cart');
  if (res.success) { return true; }
  return false;
}
"""
    spec = {
        "/api/cart": {
            "method": "GET",
            "status": "claimed",
            "owner": "backend",
            "response_examples": [
                {"status_code": 200, "body": {"cart": [{"id": 1}]}},
            ],
        },
    }
    rc, out = _run(
        cc, monkeypatch, capsys, tmp_path, spec, {"src/api.ts": src},
    )
    assert "Response-Shape MISMATCH" not in out


def test_no_call_site_not_reported(cc, monkeypatch, capsys, tmp_path):
    """Endpoint with example but no frontend call to it -> quiet."""
    src = """
import axios from 'axios';
export async function loadOther() {
  const res = await axios.get('/api/other');
  return res.data.other;
}
"""
    spec = dict(CART_SPEC)
    spec["/api/other"] = _published(
        "GET", [{"status_code": 200, "body": {"other": []}}],
    )
    rc, out = _run(
        cc, monkeypatch, capsys, tmp_path, spec, {"src/api.ts": src},
    )
    assert rc == 0
    assert "Response-Shape MISMATCH" not in out


def test_conflicting_call_sites_not_reported(
    cc, monkeypatch, capsys, tmp_path,
):
    """One correct + one wrong call site for the same endpoint -> quiet."""
    src_ok = """
import axios from 'axios';
export async function loadEntries() {
  const res = await axios.get('/api/cart');
  return res.data.cart;
}
"""
    src_bad = """
import axios from 'axios';
export async function checkEntries() {
  const res = await axios.get('/api/cart');
  return res.success;
}
"""
    rc, out = _run(
        cc, monkeypatch, capsys, tmp_path,
        CART_SPEC, {"src/ok.ts": src_ok, "src/bad.ts": src_bad},
    )
    assert "Response-Shape MISMATCH" not in out


# ── path-parameter endpoints ─────────────────────────────────────────

def test_param_path_endpoint_reports(cc, monkeypatch, capsys, tmp_path):
    """Template-literal call resolves to a :id spec path and reports."""
    src = """
import axios from 'axios';
export async function updateEntry(id) {
  const res = await axios.put(`/api/cart/${id}`, { qty: 2 });
  if (res.success) { return true; }
  return false;
}
"""
    spec = {
        "/api/cart/:id": _published(
            "PUT",
            [{"status_code": 200,
              "body": {"success": True, "cart": [{"id": 1}]}}],
        ),
    }
    rc, out = _run(
        cc, monkeypatch, capsys, tmp_path, spec, {"src/api.ts": src},
    )
    assert rc == 1
    assert "Response-Shape MISMATCH" in out
    assert "PUT /api/cart/:id" in out


# ── existing checks must not regress ─────────────────────────────────

def test_existing_checks_still_work(cc, monkeypatch, capsys, tmp_path):
    """Path-missing and method MISMATCH detections keep firing."""
    src = """
import axios from 'axios';
export async function doThings() {
  const a = await axios.post('/api/login', { user: 'x' });
  const b = await axios.get('/api/ghost');
  return [a, b];
}
"""
    spec = {"/api/login": _published("GET")}
    rc, out = _run(
        cc, monkeypatch, capsys, tmp_path, spec, {"src/api.ts": src},
    )
    assert rc == 1
    assert "Contract MISMATCH" in out
    assert "spec allows method=GET" in out
    assert "spec has NO such endpoint" in out
    # No shape data anywhere in this fixture — shape check stays quiet.
    assert "Response-Shape MISMATCH" not in out


def test_clean_workspace_exits_zero(cc, monkeypatch, capsys, tmp_path):
    """Fully matching calls exit 0 with the OK banner."""
    src = """
import axios from 'axios';
export async function loadEntries() {
  const res = await axios.get('/api/cart');
  return res.data.cart;
}
"""
    rc, out = _run(
        cc, monkeypatch, capsys, tmp_path,
        CART_SPEC, {"src/api.ts": src},
    )
    assert rc == 0
    assert "[contract-check] OK" in out
