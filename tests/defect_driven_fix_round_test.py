"""Tests for the defect-driven fix round (layers ①-④).

Covers:
- ① root-cause triage: diagnosis parsing, file anchoring, empty-diagnosis
  fallback, owner resolution.
- ② minimal dispatch: owner-scoped fix nodes, silent keep-alive tasks,
  collaboration-request parsing.
- ③ out-of-scope diff revert: allowed-path computation, benign
  whitelist, real-git integration revert.
- ④ API baseline replay: capture of 2xx GETs only, regression detection,
  all-fail → service_down, missing baseline → skip.
"""
import json
import os
import subprocess

from orchestration import _api_baseline as ab
from orchestration import _defect_triage as dt
from orchestration import _diff_scope_guard as dg
from orchestration import _fix_dispatch as fd


# ── ① triage: parsing + anchoring + fallback ─────────────────────────

_DIAG = (
    "问题：首页白屏\n"
    "根因：src/App.tsx:42 — data 未判空导致 T.filter 崩溃\n"
    "修复：给 data 加默认空数组\n"
    "\n"
    "问题：商品列表空白\n"
    "根因：src/App.tsx:55 — 同一处崩溃连坐\n"
    "修复：同上\n"
)


def test_parse_diagnosis_extracts_files_and_lines():
    entries = dt.parse_diagnosis_report(_DIAG)
    assert len(entries) == 2
    assert entries[0].files == ["src/App.tsx:42"]
    assert "T.filter" in entries[0].root_cause
    assert dt.diagnosis_files(entries) == {"src/App.tsx"}


def test_triage_clusters_by_root_cause_file():
    failed = {"req-1": "首页需求", "req-2": "列表需求", "req-3": "其它"}
    defects = dt.triage_defects(_DIAG, failed)
    # Both entries share src/App.tsx → one defect.
    assert len(defects) == 1
    d = defects[0]
    assert d.file_paths() == ["src/App.tsx"]
    # single-defect residual attachment pulls in unmatched reqs too
    assert set(d.affected_req_ids) == {"req-1", "req-2", "req-3"}


def test_triage_empty_diagnosis_returns_empty_for_fallback():
    assert dt.triage_defects("", {"req-1": "x"}) == []
    # Diagnosis with no file tokens is unusable → fallback too.
    assert dt.triage_defects("问题：坏了\n根因：不知道\n", {"r": "x"}) == []


def test_triage_drops_unanchored_files():
    # A root cause naming a file, plus a stray file mentioned nowhere as
    # a root cause should not create phantom defects.
    diag = "问题：X\n根因：src/real.ts:1 — real\n修复：fix\n"
    defects = dt.triage_defects(diag, {"r": "x"})
    files = {f for d in defects for f in d.file_paths()}
    assert files == {"src/real.ts"}


def test_resolve_owner_matches_repo_prefix():
    repo_map = {
        "agent-fe": "/workspace/frontend",
        "agent-be": "/workspace/backend",
    }
    assert dt.resolve_owner("frontend/src/App.tsx", repo_map) == "agent-fe"
    assert dt.resolve_owner("backend/api/views.py", repo_map) == "agent-be"
    assert dt.resolve_owner("docs/readme.md", repo_map) is None
    assert dt.resolve_owner("frontend/src/App.tsx", {}) is None


# ── ② minimal dispatch ───────────────────────────────────────────────

def test_dispatch_scoped_owner_and_silent_keepalive():
    defect = dt.Defect(
        root_cause="白屏",
        files=["frontend/src/App.tsx:42"],
        affected_req_ids=["req-1", "req-2"],
        owner_agent="agent-fe",
        fix_hint="加空数组",
    )
    nodes, deps = fd.build_fix_dispatch(
        [defect], all_agent_ids=["agent-fe", "agent-be"],
    )
    fe = [n for n in nodes if n["assigned_agent_ids"] == ["agent-fe"]]
    be = [n for n in nodes if n["assigned_agent_ids"] == ["agent-be"]]
    assert len(fe) == 1 and len(be) == 1
    assert "frontend/src/App.tsx" in fe[0]["requirement"]
    assert "req-1" in fe[0]["requirement"]
    # backend agent has no defect → silent keep-alive
    assert be[0]["metadata"].get("keepalive") is True
    assert "不要修改任何代码" in be[0]["requirement"]


def test_dispatch_unowned_defect_left_for_consensus():
    defect = dt.Defect(root_cause="x", files=["a.py:1"], owner_agent=None)
    nodes, _ = fd.build_fix_dispatch([defect], all_agent_ids=["agent-be"])
    fix_nodes = [n for n in nodes if n["node_id"].startswith("fix-defect")]
    assert fix_nodes[0]["assigned_agent_ids"] == []
    # agent-be still gets keep-alive since it owns no defect
    assert any(n["metadata"].get("keepalive") for n in nodes)


def test_parse_collaboration_requests():
    text = (
        "已修复前端崩溃。\n"
        "需要 @agent-be 配合：把 /api/items 的返回改成数组\n"
        "其它说明。\n"
    )
    reqs = fd.parse_collaboration_requests(text)
    assert reqs == [
        {"to_agent": "agent-be", "task": "把 /api/items 的返回改成数组"},
    ]
    assert fd.parse_collaboration_requests("无声明") == []


# ── ③ diff scope guard (repo-strict, file-lenient) ───────────────────

def test_resolve_defect_file_three_tiers():
    tree = ["src/server.ts", "src/App.tsx", "package.json"]
    # exact
    assert dg.resolve_defect_file("src/App.tsx", tree) == ["src/App.tsx"]
    # suffix (repo-prefix mismatch)
    assert dg.resolve_defect_file(
        "backend/src/server.ts", tree,
    ) == ["src/server.ts"]
    # extension-agnostic stem: server.js ↔ src/server.ts
    assert dg.resolve_defect_file("server.js", tree) == ["src/server.ts"]
    # unresolvable
    assert dg.resolve_defect_file("nope/ghost.py", tree) == []


def test_is_benign_includes_build_and_config():
    assert dg._is_benign("frontend/package.json")
    assert dg._is_benign(".gitignore")
    assert dg._is_benign("pnpm-lock.yaml")
    assert dg._is_benign("dist/index.js")
    assert not dg._is_benign("src/App.tsx")


def _git(repo, *args):
    subprocess.run(
        ["git", *args], cwd=repo, check=True,
        capture_output=True, text=True,
    )


def _init_repo(repo, files):
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t.co")
    _git(repo, "config", "user.name", "t")
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo,
        capture_output=True, text=True,
    ).stdout.strip()


def test_guard_stem_match_keeps_legit_fix(tmp_path):
    # Production regression: diagnosis said backend/server.js, real file
    # is src/server.ts. The legit fix must NOT be reverted.
    repo = tmp_path / "repo"
    snap = _init_repo(repo, {
        "src/server.ts": "old server\n",
        "package.json": '{"v":1}\n',
    })
    (repo / "src/server.ts").write_text("fixed server\n")
    (repo / "package.json").write_text('{"v":2}\n')

    defect = dt.Defect(root_cause="x", files=["backend/server.js:10"])
    reverted = dg.guard_repo(
        str(repo), snap, [f for f in defect.files], repo_owns_defect=True,
    )
    assert reverted == []
    assert (repo / "src/server.ts").read_text() == "fixed server\n"
    assert (repo / "package.json").read_text() == '{"v":2}\n'


def test_guard_fail_open_when_any_defect_file_unresolved(tmp_path):
    repo = tmp_path / "repo"
    snap = _init_repo(repo, {"src/a.ts": "a\n", "src/b.ts": "b\n"})
    (repo / "src/a.ts").write_text("changed a\n")
    (repo / "src/b.ts").write_text("changed b\n")

    # ghost.py resolves to nothing → whole repo left alone (fail-open)
    reverted = dg.guard_repo(
        str(repo), snap, ["ghost.py:1"], repo_owns_defect=True,
    )
    assert reverted == []
    assert (repo / "src/a.ts").read_text() == "changed a\n"


def test_guard_no_defect_repo_reverts_all(tmp_path):
    # smoke #3: a repo whose owner has no defect must not have changed.
    repo = tmp_path / "repo"
    snap = _init_repo(repo, {"a.ts": "a\n", "b.ts": "b\n"})
    (repo / "a.ts").write_text("touched a\n")
    (repo / "b.ts").write_text("touched b\n")

    reverted = dg.guard_repo(str(repo), snap, [], repo_owns_defect=False)
    assert set(reverted) == {"a.ts", "b.ts"}
    assert (repo / "a.ts").read_text() == "a\n"
    assert (repo / "b.ts").read_text() == "b\n"


def test_guard_reverts_out_of_scope_but_keeps_in_scope(tmp_path):
    repo = tmp_path / "repo"
    snap = _init_repo(repo, {
        "src/app.tsx": "old app\n",
        "src/unrelated.ts": "old unrelated\n",
        "other/far.ts": "old far\n",
    })
    (repo / "src/app.tsx").write_text("fixed app\n")       # in scope
    (repo / "src/unrelated.ts").write_text("sibling\n")    # same dir: ok
    (repo / "other/far.ts").write_text("out of scope\n")   # revert

    defect = dt.Defect(root_cause="x", files=["src/app.tsx:1"])
    reverted = dg.guard_repo(
        str(repo), snap, defect.files, repo_owns_defect=True,
    )
    assert reverted == ["other/far.ts"]
    assert (repo / "src/app.tsx").read_text() == "fixed app\n"
    assert (repo / "src/unrelated.ts").read_text() == "sibling\n"
    assert (repo / "other/far.ts").read_text() == "old far\n"


def test_guard_removes_added_out_of_scope_file(tmp_path):
    repo = tmp_path / "repo"
    snap = _init_repo(repo, {"src/app.tsx": "old\n"})
    (repo / "src/app.tsx").write_text("fixed\n")
    # new file added far outside scope
    (repo / "scratch.md").write_text("junk\n")
    _git(repo, "add", "-A")

    defect = dt.Defect(root_cause="x", files=["src/app.tsx:1"])
    reverted = dg.guard_repo(
        str(repo), snap, defect.files, repo_owns_defect=True,
    )
    assert reverted == ["scratch.md"]
    assert not (repo / "scratch.md").exists()


# ── ④ API baseline replay ────────────────────────────────────────────

_API_REPORT = (
    "API: GET /api/items → 200\n"
    "API: GET /api/health => 204\n"
    "API: POST /api/items → 201\n"
    "API: GET /api/broken → 500\n"
)


def test_parse_get_endpoints_only_2xx_3xx_get():
    eps = ab.parse_get_endpoints(_API_REPORT)
    urls = {(e["method"], e["url"]) for e in eps}
    assert urls == {("GET", "/api/items"), ("GET", "/api/health")}


def test_write_and_replay_detects_regression(tmp_path):
    path = str(tmp_path / "api_baseline.json")
    ab.write_baseline(_API_REPORT, base_url="http://x", path=path)
    with open(path) as fh:
        assert len(json.load(fh)["endpoints"]) == 2

    # /api/items now 404, /api/health still 200
    def fake_probe(url, timeout):
        return 404 if url.endswith("/api/items") else 200

    res = ab.replay_baseline(
        "http://svc", path=path, _probe_fn=fake_probe,
    )
    assert not res.service_down and not res.skipped
    assert len(res.regressions) == 1
    assert res.regressions[0].url == "/api/items"
    assert res.regressions[0].new_status == 404
    assert res.feedback_lines() and res.fatal_files()


def test_replay_all_fail_is_service_down(tmp_path):
    path = str(tmp_path / "b.json")
    ab.write_baseline(_API_REPORT, path=path)
    res = ab.replay_baseline(
        "http://svc", path=path, _probe_fn=lambda u, t: 0,
    )
    assert res.service_down is True
    assert res.regressions == []


def test_replay_missing_baseline_is_skip(tmp_path):
    res = ab.replay_baseline(
        "http://svc", path=str(tmp_path / "nope.json"),
    )
    assert res.skipped is True


def test_replay_against_live_http_server_detects_regression(tmp_path):
    """Integration: real urllib replay against a live http.server.

    Baseline records /ok (200) and /gone (200). The live server now
    serves /ok as 200 but /gone as 404 → exactly one regression.
    """
    import http.server
    import threading

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - stdlib naming
            code = 200 if self.path == "/ok" else 404
            self.send_response(code)
            self.end_headers()
            self.wfile.write(b"x")

        def log_message(self, *a):  # silence
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        path = str(tmp_path / "b.json")
        # Both endpoints were healthy last round.
        ab.write_baseline(
            "API: GET /ok → 200\nAPI: GET /gone → 200\n", path=path,
        )
        res = ab.replay_baseline(
            f"http://127.0.0.1:{port}", path=path,
        )
        assert not res.service_down and not res.skipped
        assert len(res.regressions) == 1
        assert res.regressions[0].url == "/gone"
        assert res.regressions[0].new_status == 404
    finally:
        srv.shutdown()
        srv.server_close()


def test_replay_relative_path_prefixes_base_url(tmp_path):
    path = str(tmp_path / "b.json")
    ab.write_baseline("API: GET /api/x → 200\n", path=path)
    seen = {}

    def probe(url, timeout):
        seen["url"] = url
        return 200

    ab.replay_baseline("http://svc:8080", path=path, _probe_fn=probe)
    assert seen["url"] == "http://svc:8080/api/x"
