# -*- coding: utf-8 -*-
"""P0 cross-round continuation: tarball round-trip, fallback restore,
incremental flags and backend payload builder."""
from __future__ import annotations

import inspect
import subprocess
from types import SimpleNamespace

import pytest

from orchestration._continuation import (
    apply_incremental_flags,
    build_continuation_notes,
    build_continuation_payload,
    build_repos_tarball,
    migrate_locked_legacy_manifests,
    offload_continuation_payload,
    resolve_continuation_payload,
    restore_artifact_files,
    restore_repos_tarball,
    write_notes_to_repos,
)


# ---------------------------------------------------------------------------
# Payload offload (HTTP 414 guard)
# ---------------------------------------------------------------------------


def test_offload_and_resolve_roundtrip(monkeypatch):
    import backend.cloud_storage as cs

    stored = {}
    monkeypatch.setattr(
        cs, "upload_object",
        lambda key, body, content_type="": stored.__setitem__(
            key, body.encode() if isinstance(body, str) else body
        ) or True,
    )
    full = {
        "source_round_id": "r-1", "source_round_number": 3,
        "repos_s3_key": "", "acceptance_map": {"score": 0.9},
        "artifacts": [{"path": f"f{i}.py", "s3_key": f"k{i}"}
                      for i in range(300)],
    }
    slim = offload_continuation_payload(full, "new-round-id")
    assert slim["payload_s3_key"] == (
        "orchestrator-configs/new-round-id/continuation.json"
    )
    assert "artifacts" not in slim
    assert len(str(slim)) < 300

    resolved = resolve_continuation_payload(slim, download=stored.get)
    assert resolved == full


def test_resolve_passthrough_and_failure():
    full = {"source_round_id": "x", "artifacts": []}
    assert resolve_continuation_payload(full) == full
    slim = {"payload_s3_key": "missing/key.json"}
    assert resolve_continuation_payload(
        slim, download=lambda k: None
    ) is None


# ---------------------------------------------------------------------------
# Git helpers
# ---------------------------------------------------------------------------

_GIT_ID = ["-c", "user.email=t@t.local", "-c", "user.name=T"]


def _git(args, cwd):
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True,
        timeout=60,
    )


def _make_bare(path):
    """Create an empty bare repo the way init_delivery_repo does."""
    path.mkdir(parents=True, exist_ok=True)
    r = _git(["init", "--bare", str(path)], cwd=path.parent)
    assert r.returncode == 0, r.stderr
    r = _git(["symbolic-ref", "HEAD", "refs/heads/main"], cwd=path)
    assert r.returncode == 0, r.stderr


def _seed_bare(path, files: dict[str, str]):
    """Create a bare repo containing *files* on main."""
    _make_bare(path)
    work = path.parent / (path.name + ".work")
    r = _git(["clone", str(path), str(work)], cwd=path.parent)
    assert r.returncode == 0, r.stderr
    for rel, content in files.items():
        fp = work / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    assert _git(["add", "-A"], cwd=work).returncode == 0
    r = _git([*_GIT_ID, "commit", "-m", "seed"], cwd=work)
    assert r.returncode == 0, r.stderr
    r = _git(["push", "origin", "HEAD:main"], cwd=work)
    assert r.returncode == 0, r.stderr


def _clone_and_read(bare, rel, tmp_path, tag):
    clone = tmp_path / f"verify_{tag}"
    r = _git(["clone", str(bare), str(clone)], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    return (clone / rel).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Tarball round-trip
# ---------------------------------------------------------------------------


def test_tarball_roundtrip_multi_repo(tmp_path):
    old_fe = tmp_path / "old" / "frontend.git"
    old_be = tmp_path / "old" / "backend.git"
    _seed_bare(old_fe, {"src/App.tsx": "export default 1\n"})
    _seed_bare(old_be, {"app.py": "print('hi')\n"})

    data = build_repos_tarball(
        {"frontend": str(old_fe), "backend": str(old_be)}
    )
    assert isinstance(data, bytes) and len(data) > 0

    new_fe = tmp_path / "new" / "frontend.git"
    new_be = tmp_path / "new" / "backend.git"
    _make_bare(new_fe)
    _make_bare(new_be)
    ws = SimpleNamespace(
        _delivery_repos={"frontend": str(new_fe), "backend": str(new_be)}
    )

    ok = restore_repos_tarball(ws, "any/key", download=lambda k: data)
    assert ok is True
    assert _clone_and_read(
        new_fe, "src/App.tsx", tmp_path, "fe"
    ) == "export default 1\n"
    assert _clone_and_read(
        new_be, "app.py", tmp_path, "be"
    ) == "print('hi')\n"


def test_tarball_restore_partial_topology(tmp_path):
    """Repo missing from the bundle starts empty; the rest restores."""
    old_main = tmp_path / "old" / "main.git"
    _seed_bare(old_main, {"index.html": "<h1>v1</h1>"})
    data = build_repos_tarball({"main": str(old_main)})

    new_main = tmp_path / "new" / "main.git"
    new_extra = tmp_path / "new" / "extra.git"
    _make_bare(new_main)
    _make_bare(new_extra)
    ws = SimpleNamespace(
        _delivery_repos={"main": str(new_main), "extra": str(new_extra)}
    )

    assert restore_repos_tarball(ws, "k", download=lambda k: data) is True
    assert "v1" in _clone_and_read(new_main, "index.html", tmp_path, "m")


def test_tarball_restore_download_failure(tmp_path):
    ws = SimpleNamespace(_delivery_repos={"main": str(tmp_path / "m.git")})
    assert restore_repos_tarball(ws, "k", download=lambda k: None) is False


def test_locked_continuation_migrates_legacy_startup_manifests(tmp_path):
    """Locked rounds remove inherited command authority before cloning."""
    bare = tmp_path / "main.git"
    _seed_bare(bare, {
        "index.html": "<h1>kept</h1>",
        "startup_manifest.json": '{"services": [{"name": "legacy"}]}',
        "startup.json": '{"application": "user-owned"}',
    })
    ws = SimpleNamespace(_delivery_repos={"main": str(bare)})

    assert migrate_locked_legacy_manifests(ws) == 1

    clone = tmp_path / "verify_migrated"
    result = _git(["clone", str(bare), str(clone)], cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert (clone / "index.html").read_text(encoding="utf-8") == (
        "<h1>kept</h1>"
    )
    assert not (clone / "startup_manifest.json").exists()
    assert (clone / "startup.json").read_text(encoding="utf-8") == (
        '{"application": "user-owned"}'
    )
    log = _git(["log", "-1", "--pretty=%s"], cwd=clone).stdout.strip()
    assert log == "chore(runtime): migrate legacy startup manifest"


def test_locked_continuation_manifest_migration_is_idempotent(tmp_path):
    bare = tmp_path / "main.git"
    _seed_bare(bare, {"index.html": "<h1>kept</h1>"})
    ws = SimpleNamespace(_delivery_repos={"main": str(bare)})

    assert migrate_locked_legacy_manifests(ws) == 0


def test_locked_manifest_migration_runs_after_consensus_before_clones():
    from orchestration.container_orchestrator import ContainerOrchestrator

    src = inspect.getsource(ContainerOrchestrator._execute_task_graph)
    consensus_at = src.index("_, consensus_plans = await self._run_consensus")
    migration_at = src.index("migrate_locked_legacy_manifests")
    scaffold_clone_at = src.index("scaffold_dir = self.workspace.create_agent_clone")

    assert consensus_at < migration_at < scaffold_clone_at


# ---------------------------------------------------------------------------
# Per-file fallback
# ---------------------------------------------------------------------------


def test_fallback_single_repo(tmp_path):
    bare = tmp_path / "main.git"
    _make_bare(bare)
    ws = SimpleNamespace(_delivery_repos={"main": str(bare)})
    blobs = {"k1": b"<h1>hello</h1>", "k2": b"body{margin:0}"}
    artifacts = [
        {"path": "index.html", "s3_key": "k1"},
        {"path": "css/style.css", "s3_key": "k2"},
    ]

    ok = restore_artifact_files(ws, artifacts, download=blobs.get)
    assert ok is True
    assert _clone_and_read(
        bare, "index.html", tmp_path, "s"
    ) == "<h1>hello</h1>"
    clone = tmp_path / "verify_log"
    _git(["clone", str(bare), str(clone)], cwd=tmp_path)
    log = _git(["log", "--oneline"], cwd=clone).stdout
    assert "continuation baseline" in log


def test_fallback_multi_repo_routing(tmp_path):
    fe = tmp_path / "frontend.git"
    be = tmp_path / "backend.git"
    _make_bare(fe)
    _make_bare(be)
    ws = SimpleNamespace(
        _delivery_repos={"frontend": str(fe), "backend": str(be)}
    )
    blobs = {"kf": b"fe", "kb": b"be", "kx": b"x"}
    artifacts = [
        {"path": "frontend/src/a.js", "s3_key": "kf"},
        {"path": "backend/app.py", "s3_key": "kb"},
        {"path": "unmapped/x.txt", "s3_key": "kx"},
    ]

    assert restore_artifact_files(ws, artifacts, download=blobs.get) is True
    assert _clone_and_read(fe, "src/a.js", tmp_path, "fe2") == "fe"
    assert _clone_and_read(be, "app.py", tmp_path, "be2") == "be"


def test_fallback_rejects_traversal_and_empty(tmp_path):
    bare = tmp_path / "main.git"
    _make_bare(bare)
    ws = SimpleNamespace(_delivery_repos={"main": str(bare)})
    artifacts = [
        {"path": "../evil.sh", "s3_key": "k"},
        {"path": "/abs.txt", "s3_key": "k"},
    ]
    assert restore_artifact_files(
        ws, artifacts, download=lambda k: b"x"
    ) is False


# ---------------------------------------------------------------------------
# Incremental flags
# ---------------------------------------------------------------------------


def test_apply_incremental_flags():
    acceptance_map = {
        "score": 0.93,
        "per_requirement": {
            "req-1": {"passed": True, "score": 0.95, "file": "a.py",
                      "reason": "ok"},
            "req-2": {"passed": False, "score": 0.4, "reason": "bad"},
        },
    }
    config: dict = {}
    apply_incremental_flags(config, {"acceptance_map": acceptance_map})

    assert config["_incremental_round"] is True
    assert config["_prev_acceptance_map"]["score"] == 0.93
    assert set(config["_prev_acceptance_per_req"]) == {"req-1", "req-2"}
    snapshot = config["_passed_reqs_snapshot"]
    assert len(snapshot) == 1
    assert snapshot[0]["req_id"] == "req-1"


# ---------------------------------------------------------------------------
# Backend payload builder (Django)
# ---------------------------------------------------------------------------


def _mk_round(tenant, project, number, **kwargs):
    from execution.models import ExecutionRound

    return ExecutionRound.objects.create(
        tenant=tenant, project=project, round_number=number,
        requirement_text="r", **kwargs,
    )


@pytest.mark.django_db
def test_payload_none_without_completed_round():
    from api.models import Project
    from tenants.models import Tenant

    t = Tenant.objects.create(name="t", slug="cont-t0")
    p = Project.objects.create(name="p", tenant=t)
    _mk_round(t, p, 1, status="failed")
    assert build_continuation_payload(str(p.id)) is None


@pytest.mark.django_db
def test_payload_prefers_tarball_key():
    from api.models import Project
    from tenants.models import Tenant

    t = Tenant.objects.create(name="t", slug="cont-t1")
    p = Project.objects.create(name="p", tenant=t)
    am = {"score": 0.92, "per_requirement": {"req-1": {"passed": True}}}
    er = _mk_round(
        t, p, 1, status="completed", acceptance_map=am,
        ecs_context={"continuation_s3_key": "deliveries/t/p/r/c.tar.gz"},
    )

    payload = build_continuation_payload(str(p.id))
    assert payload is not None
    assert payload["source_round_id"] == str(er.id)
    assert payload["repos_s3_key"] == "deliveries/t/p/r/c.tar.gz"
    assert payload["artifacts"] == []
    assert payload["acceptance_map"]["score"] == 0.92


@pytest.mark.django_db
def test_payload_fallback_excludes_frontend_build():
    from api.models import Project
    from execution.models import ExecutionArtifact
    from tenants.models import Tenant

    t = Tenant.objects.create(name="t", slug="cont-t2")
    p = Project.objects.create(name="p", tenant=t)
    er = _mk_round(t, p, 1, status="completed")
    for path, key in [
        ("index.html", "k1"),
        ("src/app.js", "k2"),
        ("frontend/assets/bundle.js", "k3"),  # build output re-upload
    ]:
        ExecutionArtifact.objects.create(
            tenant=t, execution_round=er, file_path=path,
            file_name=path.rsplit("/", 1)[-1], s3_key=key, content="",
        )

    payload = build_continuation_payload(str(p.id))
    assert payload is not None
    assert payload["repos_s3_key"] == ""
    got = {a["path"] for a in payload["artifacts"]}
    assert got == {"index.html", "src/app.js"}


@pytest.mark.django_db
def test_payload_fallback_keeps_multi_repo_frontend():
    from api.models import Project
    from execution.models import ExecutionArtifact
    from tenants.models import Tenant

    t = Tenant.objects.create(name="t", slug="cont-t3")
    p = Project.objects.create(name="p", tenant=t)
    er = _mk_round(t, p, 1, status="completed")
    for path, key in [
        ("frontend/src/a.js", "k1"),
        ("backend/app.py", "k2"),
    ]:
        ExecutionArtifact.objects.create(
            tenant=t, execution_round=er, file_path=path,
            file_name=path.rsplit("/", 1)[-1], s3_key=key, content="",
        )

    payload = build_continuation_payload(str(p.id))
    assert payload is not None
    got = {a["path"] for a in payload["artifacts"]}
    assert got == {"frontend/src/a.js", "backend/app.py"}


@pytest.mark.django_db
def test_payload_multi_repo_with_root_debris_keeps_frontend():
    """Regression: round 48/323 — multi-repo delivery plus root-level
    screenshot debris must NOT be mistaken for single-repo (which
    would drop the whole frontend/ repo from the baseline)."""
    from api.models import Project
    from execution.models import ExecutionArtifact
    from tenants.models import Tenant

    t = Tenant.objects.create(name="t", slug="cont-t5")
    p = Project.objects.create(name="p", tenant=t)
    er = _mk_round(t, p, 1, status="completed")
    for path, key in [
        ("backend/package.json", "k1"),
        ("backend/src/index.ts", "k2"),
        ("frontend/src/App.tsx", "k3"),
        ("frontend/package.json", "k4"),
        ("ux-verify-homepage.png", "k5"),       # root debris
        ("reports/acceptance_report.md", "k6"),
    ]:
        ExecutionArtifact.objects.create(
            tenant=t, execution_round=er, file_path=path,
            file_name=path.rsplit("/", 1)[-1], s3_key=key, content="",
        )

    payload = build_continuation_payload(str(p.id))
    assert payload is not None
    got = {a["path"] for a in payload["artifacts"]}
    assert "frontend/src/App.tsx" in got
    assert "frontend/package.json" in got
    assert "backend/src/index.ts" in got


@pytest.mark.django_db
def test_payload_picks_latest_completed_round():
    from api.models import Project
    from tenants.models import Tenant

    t = Tenant.objects.create(name="t", slug="cont-t4")
    p = Project.objects.create(name="p", tenant=t)
    _mk_round(
        t, p, 1, status="completed",
        ecs_context={"continuation_s3_key": "old.tar.gz"},
    )
    er2 = _mk_round(
        t, p, 2, status="completed",
        ecs_context={"continuation_s3_key": "new.tar.gz"},
    )
    _mk_round(t, p, 3, status="failed")

    payload = build_continuation_payload(str(p.id))
    assert payload is not None
    assert payload["source_round_id"] == str(er2.id)
    assert payload["repos_s3_key"] == "new.tar.gz"


# ---------------------------------------------------------------------------
# Continuation notes memo
# ---------------------------------------------------------------------------


def test_build_continuation_notes_content():
    continuation = {
        "source_round_number": 3,
        "acceptance_map": {
            "score": 0.91,
            "per_requirement": {
                "req-1": {"passed": True, "score": 0.95,
                          "reason": "登录流程可用", "file": "src/Login.tsx"},
                "req-2": {"passed": True, "score": 0.92,
                          "reason": "任务接口返回正确",
                          "endpoint": "/api/tasks"},
                "req-3": {"passed": False, "score": 0.3,
                          "reason": "导出功能未实现"},
            },
        },
    }
    notes = build_continuation_notes(continuation)

    # 头部与回归保护段
    assert "禁止从零重写" in notes
    assert "回归保护" in notes
    # 两个通过需求 id
    assert "req-1" in notes
    assert "req-2" in notes
    # 未通过段
    assert "历史遗留" in notes
    assert "req-3" in notes
    assert "导出功能未实现" in notes
    # file / endpoint hint
    assert "src/Login.tsx" in notes
    assert "/api/tasks" in notes


def test_build_notes_empty_payload():
    notes = build_continuation_notes({})
    assert isinstance(notes, str)
    assert notes.strip()
    assert "增量续作" in notes


def test_write_notes_to_repos(tmp_path):
    bare = tmp_path / "main.git"
    _seed_bare(bare, {"index.html": "<h1>v1</h1>"})
    ws = SimpleNamespace(_delivery_repos={"main": str(bare)})

    notes = build_continuation_notes(
        {"source_round_number": 2,
         "acceptance_map": {"score": 0.9,
                            "per_requirement": {
                                "req-1": {"passed": True, "reason": "ok"}}}}
    )
    assert write_notes_to_repos(ws, notes) is True

    content = _clone_and_read(
        bare, "CONTINUATION_NOTES.md", tmp_path, "notes"
    )
    assert "增量续作" in content

    clone = tmp_path / "verify_notes_log"
    _git(["clone", str(bare), str(clone)], cwd=tmp_path)
    log = _git(["log", "--oneline"], cwd=clone).stdout
    assert "continuation notes" in log


@pytest.mark.django_db
def test_payload_prefers_rescued_failed_round_over_older_completed():
    """Overdraft-aborted rounds carry a rescue tarball newer than the
    last completed round's — continuation must prefer it."""
    from api.models import Project
    from tenants.models import Tenant

    t = Tenant.objects.create(name="t", slug="cont-rescue")
    p = Project.objects.create(name="p", tenant=t)
    _mk_round(
        t, p, 1, status="completed",
        ecs_context={"continuation_s3_key": "deliveries/old/repos.tar.gz"},
    )
    rescued = _mk_round(
        t, p, 2, status="failed",
        ecs_context={"continuation_s3_key": "deliveries/rescue/repos.tar.gz"},
    )

    payload = build_continuation_payload(str(p.id))
    assert payload is not None
    assert payload["source_round_id"] == str(rescued.id)
    assert payload["repos_s3_key"] == "deliveries/rescue/repos.tar.gz"


@pytest.mark.django_db
def test_payload_skips_ordinary_failed_round():
    """A failed round without a rescue tarball is skipped in favour of
    the older completed round."""
    from api.models import Project
    from tenants.models import Tenant

    t = Tenant.objects.create(name="t", slug="cont-skipfail")
    p = Project.objects.create(name="p", tenant=t)
    done = _mk_round(
        t, p, 1, status="completed",
        ecs_context={"continuation_s3_key": "deliveries/done/repos.tar.gz"},
    )
    _mk_round(t, p, 2, status="failed")

    payload = build_continuation_payload(str(p.id))
    assert payload is not None
    assert payload["source_round_id"] == str(done.id)


# ---------------------------------------------------------------------------
# Requirement reset scope (project 800 round-5 root cause)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_first_round_reactivates_passed_and_failed():
    from api.models import Conversation, Project, Requirement
    from execution.models import ExecutionRound
    from orchestration.tasks import _reset_requirements_for_round
    from tenants.models import Tenant

    t = Tenant.objects.create(name="t", slug="req-reset-first")
    conv = Conversation.objects.create()
    p = Project.objects.create(name="p", tenant=t, main_conversation=conv)
    Requirement.objects.create(conversation=conv, content="a", status="passed")
    Requirement.objects.create(conversation=conv, content="b", status="failed")
    Requirement.objects.create(
        conversation=conv, content="c", status="cancelled")

    n = _reset_requirements_for_round(p, Requirement, ExecutionRound)

    assert n == 2
    assert Requirement.objects.filter(
        conversation=conv, status="active").count() == 2
    # cancelled is never resurrected
    assert Requirement.objects.filter(
        conversation=conv, status="cancelled").count() == 1


@pytest.mark.django_db
def test_continuation_round_keeps_passed_requirements_out_of_scope():
    """The delivered backlog must not become fresh work again."""
    from api.models import Conversation, Project, Requirement
    from execution.models import ExecutionRound
    from orchestration.tasks import _reset_requirements_for_round
    from tenants.models import Tenant

    t = Tenant.objects.create(name="t", slug="req-reset-cont")
    conv = Conversation.objects.create()
    p = Project.objects.create(name="p", tenant=t, main_conversation=conv)
    ExecutionRound.objects.create(
        project=p, tenant=t, round_number=1, status="completed",
    )
    Requirement.objects.create(conversation=conv, content="old", status="passed")
    Requirement.objects.create(
        conversation=conv, content="broken", status="failed")
    Requirement.objects.create(conversation=conv, content="new", status="active")

    n = _reset_requirements_for_round(p, Requirement, ExecutionRound)

    assert n == 1  # only the failed one
    assert Requirement.objects.filter(
        conversation=conv, status="passed").count() == 1
    # work set = the genuinely new requirement + the failed one
    assert Requirement.objects.filter(
        conversation=conv, status="active").count() == 2


@pytest.mark.django_db
def test_continuation_falls_back_when_work_set_would_be_empty():
    """Editing an already-delivered feature must not run an empty round."""
    from api.models import Conversation, Project, Requirement
    from execution.models import ExecutionRound
    from orchestration.tasks import _reset_requirements_for_round
    from tenants.models import Tenant

    t = Tenant.objects.create(name="t", slug="req-reset-empty")
    conv = Conversation.objects.create()
    p = Project.objects.create(name="p", tenant=t, main_conversation=conv)
    ExecutionRound.objects.create(
        project=p, tenant=t, round_number=1, status="completed",
    )
    # Everything delivered; the new ask edits an existing feature and
    # creates no new row.
    Requirement.objects.create(conversation=conv, content="a", status="passed")
    Requirement.objects.create(conversation=conv, content="b", status="passed")

    n = _reset_requirements_for_round(p, Requirement, ExecutionRound)

    assert n == 2
    assert Requirement.objects.filter(
        conversation=conv, status="active").count() == 2
