"""Staging end-to-end check for Skills-on-Demand P-G.4 Phase A (consent loop).

Companion to ``e2e_skills_on_demand_staging.py`` (P-G.2 / P-G.3 smoke).
Whereas the older script only verifies that ``skill_install_report``
lands in the round result, this script exercises the **full consent
loop** introduced by P-G.4:

  1. Pick a Project on staging (its tenant drives auth).
  2. Create an ExecutionRound with a Django-centric ``requirement_text``
     so the Manager has reason to pick ``django-orm-basics`` (a
     non-platform skill that lands in ``to_propose``, not
     ``auto_install``).
  3. Launch the round via ``execute_project_a2a.apply_async`` and poll
     for a :class:`execution.models.SkillProposal` row keyed on
     ``(round, round_seq=0)`` -- the pause-gate from Task 7.
  4. Approve via ``POST /api/v1/rounds/<round_id>/skill-proposals/<id>/decide/``
     using :class:`rest_framework.test.APIClient.force_authenticate` so
     :func:`api._tenant_utils.resolve_tenant` resolves the tenant via the
     user's ``tenant_profile`` reverse relation.
  5. Wait for the Celery task to complete and inspect the returned
     ``round_result`` dict for ``skill_install_report.approved_skills`` /
     ``rejected_skills`` populated by ``_build_skill_install_report``
     (``orchestration/container_orchestrator.py:8450``).

Exit codes:

  * 0 -- PASS
  * 1 -- no Project / no TenantUser on staging to drive the round
  * 2 -- SkillProposal not created within the proposal deadline
  * 3 -- ``/decide/`` endpoint did not return 200
  * 4 -- Celery task did not finish, or finished without
         ``skill_install_report`` in the returned dict
  * 5 -- ``approved_skills`` did not include the names we approved

Usage on staging::

    cd /opt/hivecore-backend
    set -a; source .env; set +a
    /opt/miniconda3/envs/venv-uv/bin/python manage.py shell -c \\
        "exec(open('scripts/e2e_skills_on_demand_pg4_staging.py').read())"

Source references (verified against the codebase, not assumed):

  * :func:`orchestration.tasks.execute_project_a2a`
    -- ``orchestration/tasks.py:564``; positional kwarg
    ``execution_round_id: str``; existing P-G.3 script uses
    ``apply_async(args=[str(run.id)])`` so we follow the same idiom.
  * :class:`execution.models.SkillProposal` -- ``execution/models.py:1399``.
  * :class:`execution.models.ExecutionRound` -- ``execution/models.py:13``;
    field is ``requirement_text`` (line 47), and there is **no**
    ``final_result`` field -- the round outcome is the Celery task
    return value, not a model column.
  * URL route for decide -- ``api/urls.py:101-107``.
  * :func:`api._tenant_utils.resolve_tenant`
    -- ``api/_tenant_utils.py:19``; falls back to
    ``user.tenant_profile.tenant`` for ``force_authenticate`` flows.
  * ``_build_skill_install_report`` (adds ``approved_skills`` /
    ``rejected_skills`` to the report)
    -- ``orchestration/container_orchestrator.py:8450``.
"""
from __future__ import annotations

import json
import sys
import time

from rest_framework.test import APIClient

from api.models import Project
from execution.models import ExecutionRound, SkillProposal
from orchestration.tasks import execute_project_a2a
from tenants.models import TenantUser


PROMPT = (
    "P-G.4 consent-loop 验证项目:"
    "请创建一个 Django 应用 staging_pg4_demo,实现一个 Article 模型"
    "(title/body/author_fk),并写一个 management command 'validate_orm' "
    "演示 Django ORM 的高级用法:"
    "(1) select_related 减少 N+1 查询; "
    "(2) prefetch_related 拉反向关系; "
    "(3) annotate 聚合每个 Author 的文章数。"
    "代码写完后跑 python manage.py validate_orm,任务通过的标志是命令"
    "输出 'ORM checks OK'。"
)

PROPOSAL_POLL_INTERVAL_S = 5
PROPOSAL_DEADLINE_S = 300       # 5 min to surface the SkillProposal
TASK_POLL_INTERVAL_S = 30
TASK_DEADLINE_S = 1800          # 30 min hard cap on the whole round


def _log(msg: str) -> None:
    """Prefixed, line-buffered stdout so SSH-tee output is real-time."""
    print(f"[pg4-e2e] {msg}", flush=True)


def _pick_project_and_user():
    """Find a Project whose tenant has at least one TenantUser.

    Returns:
        ``(project, user)`` tuple, or ``(None, None)`` if nothing on
        staging satisfies the constraint.
    """
    # Walk projects newest-first; bail at the first one whose tenant has
    # a TenantUser. Bounded scan so a misconfigured tenant doesn't loop
    # forever.
    for project in Project.objects.order_by("-id")[:50]:
        if project.tenant_id is None:
            continue
        tu = (
            TenantUser.objects
            .filter(tenant=project.tenant)
            .select_related("user")
            .first()
        )
        if tu is not None:
            return project, tu.user
    return None, None


def main() -> int:
    # 1. Pick Project + companion TenantUser.
    project, user = _pick_project_and_user()
    if project is None or user is None:
        _log(
            "FAIL: no Project on staging has a tenant with a TenantUser "
            "row; bootstrap one before re-running."
        )
        return 1
    _log(
        f"project id={project.id} name={project.name!r} "
        f"tenant={project.tenant_id} user={user.id} ({user.username})"
    )

    # 2. Create the round. ExecutionRound.id is a UUID; nothing here
    #    relies on int PKs.
    run = ExecutionRound.objects.create(
        project=project,
        tenant=project.tenant,
        requirement_text=PROMPT,
        round_number=(
            ExecutionRound.objects.filter(project=project).count() + 1
        ),
        current_inner_round=1,
        status="pending",
    )
    _log(f"created round id={run.id}")

    # 3. Launch the round.  Same idiom as e2e_skills_on_demand_staging.py.
    task = execute_project_a2a.apply_async(args=[str(run.id)])
    run.celery_task_id = task.id
    run.save(update_fields=["celery_task_id"])
    _log(f"celery task queued id={task.id}")

    # 4. Poll for the SkillProposal row (round_seq=0).
    _log(
        f"polling for SkillProposal (round_seq=0) every "
        f"{PROPOSAL_POLL_INTERVAL_S}s up to {PROPOSAL_DEADLINE_S}s..."
    )
    proposal_deadline = time.time() + PROPOSAL_DEADLINE_S
    proposal = None
    while time.time() < proposal_deadline:
        proposal = (
            SkillProposal.objects
            .filter(round=run, round_seq=0)
            .first()
        )
        if proposal is not None:
            break
        if task.ready():
            # Round finished before any proposal surfaced; that's a
            # legitimate outcome only if no agent suggested a
            # non-platform skill. Surface the round result so the
            # operator can see why the consent gate never fired.
            tr = task.result
            if isinstance(tr, dict):
                detail = f"result keys={sorted(tr.keys())}"
            else:
                detail = f"task.result={tr!r}"
            _log(
                "FAIL: task finished before any SkillProposal was "
                f"created; the consent gate did not engage. {detail}"
            )
            return 2
        time.sleep(PROPOSAL_POLL_INTERVAL_S)
    if proposal is None:
        _log(
            f"FAIL: no SkillProposal created within "
            f"{PROPOSAL_DEADLINE_S}s."
        )
        return 2
    proposed_names = [
        s.get("name")
        for s in (proposal.proposed_skills or [])
        if isinstance(s, dict)
    ]
    _log(
        f"proposal id={proposal.id} status={proposal.status} "
        f"proposed={proposed_names}"
    )

    # 5. Decide -- approve all proposed skills as-is, unless the
    #    orchestrator already auto-decided (e.g. auto_approved_empty
    #    is impossible here since we required `to_propose` to be
    #    non-empty, but auto_rejected on timeout could happen if the
    #    24h gate fired -- unlikely in 5 min, kept for completeness).
    if proposal.decided_at is not None:
        _log(
            f"proposal already decided (status={proposal.status}); "
            f"skipping POST /decide/."
        )
    else:
        client = APIClient()
        client.force_authenticate(user=user)
        decide_url = (
            f"/api/v1/rounds/{run.id}/skill-proposals/{proposal.id}/decide/"
        )
        resp = client.post(
            decide_url,
            {"final_skills": [n for n in proposed_names if n]},
            format="json",
        )
        if resp.status_code != 200:
            _log(
                f"FAIL: decide returned {resp.status_code}: "
                f"body={resp.content!r}"
            )
            return 3
        _log(
            f"decide -> 200; new status={resp.json().get('status')!r} "
            f"final_skills={resp.json().get('final_skills')!r}"
        )

    # 6. Wait for the Celery task to finish and read its return value.
    #    Note: there is *no* ExecutionRound.final_result column on this
    #    codebase; the round outcome (including ``skill_install_report``)
    #    is the Celery task return dict. Verified at
    #    ``orchestration/container_orchestrator.py:7163-7170, 7399, 8154``
    #    (the report is injected into ``round_result`` and ultimately
    #    returned by ``_execute_a2a_async``).
    _log(
        f"awaiting task completion every {TASK_POLL_INTERVAL_S}s up to "
        f"{TASK_DEADLINE_S}s..."
    )
    start = time.time()
    while not task.ready():
        elapsed = int(time.time() - start)
        if elapsed > TASK_DEADLINE_S:
            _log(f"FAIL: task did not finish within {TASK_DEADLINE_S}s.")
            return 4
        run.refresh_from_db()
        _log(
            f"  [{elapsed:4d}s] task.ready={task.ready()!s:<5} "
            f"round.status={run.status:<10} phase={run.execution_phase!r}"
        )
        time.sleep(TASK_POLL_INTERVAL_S)

    try:
        result = task.get(timeout=10)
    except Exception as exc:
        _log(f"FAIL: task.get raised {exc!r}")
        return 4

    if not isinstance(result, dict):
        _log(f"FAIL: task result is not a dict: {result!r}")
        return 4

    report = result.get("skill_install_report")
    if not isinstance(report, dict):
        _log(
            "FAIL: skill_install_report missing from round_result; "
            f"keys present: {sorted(result.keys())}"
        )
        return 4

    _log(
        "skill_install_report = "
        + json.dumps(report, ensure_ascii=False, default=str)
    )

    # 7. Verify approved_skills contains what we approved. Subset check
    #    only: ``approved_skills`` is the full union (auto_install ∪
    #    user's final_skills), so it can legitimately include extras the
    #    user did not explicitly tick.
    approved = set(report.get("approved_skills", []) or [])
    expected = {n for n in proposed_names if n}
    if not expected.issubset(approved):
        _log(
            f"FAIL: approved_skills missing some we approved. "
            f"approved={sorted(approved)} expected_subset={sorted(expected)}"
        )
        return 5

    _log(
        "PASS: P-G.4 Phase A end-to-end OK "
        f"(approved={sorted(approved)}, "
        f"rejected={report.get('rejected_skills')})."
    )
    return 0


sys.exit(main())
