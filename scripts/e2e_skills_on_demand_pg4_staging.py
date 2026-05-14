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
  5. Wait for ``ExecutionRound.status`` to reach a terminal state
     (``completed`` / ``failed`` / ``cancelled``), then load
     ``final_result.json`` from cloud storage via
     :func:`orchestration.tasks._read_container_result_cloud` and
     inspect ``skill_install_report.approved_skills`` /
     ``rejected_skills`` populated by ``_build_skill_install_report``
     (``orchestration/container_orchestrator.py:8450``). The Celery
     task ``execute_project_a2a`` returns immediately at container
     launch with only ``{"success", "summary", "launched"}``, so the
     authoritative round outcome lives in cloud storage and is loaded
     by the same path that ``OrchestratorCallbackView`` uses
     (``execution/views.py:2002-2004``).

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
from execution.models import BundleRelease, ExecutionRound, SkillProposal
from orchestration.tasks import (
    _read_container_result_cloud,
    execute_project_a2a,
)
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

    # 2. Pin the current beta bundle. Without this pin,
    #    ``orchestration/bundle_resolver.py`` falls back to
    #    ``tier='production', is_current=True``, which on staging points
    #    at a pre-Phase-A bundle and therefore never produces a
    #    SkillProposal (verified during Task 9 e2e debugging:
    #    ``execution.models.BundleRelease`` row used was
    #    ``v659plus1-163e5045`` tier=production rather than the freshly
    #    promoted beta release).
    beta_bundle = (
        BundleRelease.objects
        .filter(tier=BundleRelease.Tier.BETA, is_current=True)
        .order_by('-id')
        .first()
    )
    if beta_bundle is None:
        _log(
            "FAIL: no current beta BundleRelease on staging; run "
            "deploy/orchestrator/push_code_staging.sh --tier beta "
            "--promote first."
        )
        return 1
    _log(f"pinning bundle_version={beta_bundle.version}")

    # 3. Create the round. ExecutionRound.id is a UUID; nothing here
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
        bundle_version=beta_bundle.version,
    )
    _log(f"created round id={run.id}")

    # 4. Launch the round.  Same idiom as e2e_skills_on_demand_staging.py.
    #    Important: ``execute_project_a2a`` returns
    #    ``{"success", "summary", "launched"}`` immediately after
    #    launching the ECI container (verified at
    #    ``orchestration/tasks.py:919-923``); the round itself completes
    #    asynchronously via the ``/orchestrator-callback/`` handler,
    #    which writes the final state back to ``ExecutionRound``.
    #    Therefore ``task.ready()`` MUST NOT be used as the
    #    round-completion predicate -- it flips to True at launch.
    task = execute_project_a2a.apply_async(args=[str(run.id)])
    run.celery_task_id = task.id
    run.save(update_fields=["celery_task_id"])
    _log(f"celery task queued id={task.id}")

    # 5. Poll for the SkillProposal row (round_seq=0).
    #    Bound only by wall-clock deadline; the Celery task return is
    #    irrelevant here (see note above the ``apply_async`` call).
    #    If the round terminates with status='failed' before a proposal
    #    surfaces, surface that as a failure so the operator can see
    #    that the consent gate never had a chance to engage.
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
        run.refresh_from_db(fields=["status"])
        if run.status in ("failed", "cancelled"):
            _log(
                f"FAIL: round ended with status={run.status!r} before "
                "any SkillProposal was created."
            )
            return 2
        if run.status == "completed":
            # Completed without ever pausing for consent -- legitimate
            # only if no agent suggested a non-platform skill.
            _log(
                "FAIL: round completed before any SkillProposal was "
                "created; the consent gate did not engage."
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

    # 6. Wait for the round to finish.
    #    The Celery task ``execute_project_a2a`` already returned
    #    ``{"success", "summary", "launched"}`` at container launch
    #    (verified at ``orchestration/tasks.py:919-923``); the actual
    #    round outcome only lands when the ECI container POSTs to
    #    ``/orchestrator-callback/`` (``execution/views.py:1911``).
    #    That handler then calls ``_update_execution_round`` which sets
    #    ``ExecutionRound.status`` to ``completed`` / ``failed``
    #    (``orchestration/tasks.py:2194-2202``). So the correct
    #    completion predicate is ``run.status`` reaching a terminal
    #    state -- NOT ``task.ready()``.
    _log(
        f"awaiting round completion every {TASK_POLL_INTERVAL_S}s up to "
        f"{TASK_DEADLINE_S}s..."
    )
    start = time.time()
    terminal_states = ("completed", "failed", "cancelled")
    while True:
        run.refresh_from_db()
        elapsed = int(time.time() - start)
        _log(
            f"  [{elapsed:4d}s] round.status={run.status:<10} "
            f"phase={run.execution_phase!r}"
        )
        if run.status in terminal_states:
            break
        if elapsed > TASK_DEADLINE_S:
            _log(f"FAIL: round did not finish within {TASK_DEADLINE_S}s.")
            return 4
        time.sleep(TASK_POLL_INTERVAL_S)

    if run.status != "completed":
        _log(
            f"FAIL: round terminated with status={run.status!r}; "
            f"error_message={run.error_message[:200]!r}"
        )
        return 4

    # The ``skill_install_report`` does NOT live on the model row and
    # is NOT in the Celery task return dict (the task returned
    # {"success", "summary", "launched"} at launch). It is in the
    # orchestrator's ``final_result.json`` in cloud storage, read here
    # the same way ``OrchestratorCallbackView`` reads it
    # (``execution/views.py:2002-2004``).
    result = _read_container_result_cloud(
        str(run.tenant_id) if run.tenant_id else "",
        str(run.project_id),
        str(run.id),
    )
    if not isinstance(result, dict):
        _log(f"FAIL: cloud result is not a dict: {result!r}")
        return 4

    report = result.get("skill_install_report")
    if not isinstance(report, dict):
        _log(
            "FAIL: skill_install_report missing from cloud final_result; "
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
