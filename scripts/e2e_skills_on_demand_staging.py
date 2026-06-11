"""Staging end-to-end check for Skills-on-Demand (P-G.2 / P-G.3).

Mirrors the spirit of `frontend/e2e/skills-e2e.spec.ts` but driven from
the backend Celery layer (skips deprecated TeamFormTree and phone-login
which staging does not support).

Triggers a real ExecutionRound on a fresh round attached to an existing
Project, polls until the Celery task completes, then inspects the
returned ``round_result`` dict for the P-G.2 D8 ``skill_install_report``
field added by B.7b.

The requirement_text is intentionally Django-centric so the Manager has
the option to pick the bootstrapped ``django-orm-basics`` skill into
``consensus.repos[].skills``.  Whether it does is product-level (LLM
behavior); the *infrastructure* assertion is that ``skill_install_report``
appears in the result regardless — empty unions on the no-pick path,
populated on the picked path.

Usage on staging::

    cd /opt/hivecore-backend
    set -a; source .env; set +a
    /opt/miniconda3/envs/venv-uv/bin/python manage.py shell -c \\
        "exec(open('scripts/e2e_skills_on_demand_staging.py').read())"
"""
from __future__ import annotations

import time

from api.models import Project
from execution.models import ExecutionRound
from orchestration.tasks import execute_project_a2a

PROMPT = (
    "Django ORM 验证项目:"
    "请创建一个 Django 应用 staging_orm_demo,实现一个 Article 模型"
    "(title/body/author_fk),并写一个 management command 'validate_orm' "
    "演示 Django ORM 的高级用法:"
    "(1) select_related 减少 N+1 查询; "
    "(2) prefetch_related 拉反向关系; "
    "(3) annotate 聚合每个 Author 的文章数。"
    "代码写完后跑 python manage.py validate_orm,任务通过的标志是命令"
    "输出 'ORM checks OK'。"
)

POLL_INTERVAL_S = 30
MAX_WAIT_S = 1800   # 30 min hard cap


def _print_status(elapsed_s: int, task, run: ExecutionRound) -> None:
    """Pretty progress line."""
    run.refresh_from_db()
    print(
        f"  [{elapsed_s:4d}s] task.ready={task.ready()!s:<5} "
        f"round.status={run.status:<10} "
        f"phase={run.execution_phase!r}"
    )


def main() -> None:
    project = Project.objects.order_by("-id").first()
    if project is None:
        print("[e2e] ERROR: no Project on staging to attach a round to.")
        return

    print(f"[e2e] reusing project id={project.id} name={project.name!r}")

    run = ExecutionRound.objects.create(
        project=project,
        tenant=project.tenant,
        requirement_text=PROMPT,
        round_number=ExecutionRound.objects.filter(project=project).count() + 1,
        current_inner_round=1,
        status="pending",
    )
    print(f"[e2e] created round id={run.id}")

    task = execute_project_a2a.apply_async(args=[str(run.id)])
    run.celery_task_id = task.id
    run.save(update_fields=["celery_task_id"])
    print(f"[e2e] celery task queued: {task.id}")
    print(f"[e2e] polling every {POLL_INTERVAL_S}s up to {MAX_WAIT_S}s\n")

    start = time.time()
    while True:
        elapsed = int(time.time() - start)
        _print_status(elapsed, task, run)
        if task.ready():
            break
        if elapsed > MAX_WAIT_S:
            print(f"\n[e2e] TIMEOUT after {MAX_WAIT_S}s — aborting wait")
            return
        time.sleep(POLL_INTERVAL_S)

    try:
        result = task.get(timeout=10)
    except Exception as exc:
        print(f"\n[e2e] task.get failed: {exc!r}")
        return

    print(f"\n[e2e] FINAL result type: {type(result).__name__}")
    if not isinstance(result, dict):
        print(f"[e2e] raw result: {result!r}")
        return

    print(f"[e2e] keys: {sorted(result.keys())}")
    sir = result.get("skill_install_report")

    if sir is None:
        print("\n[e2e] ❌ skill_install_report MISSING from round_result")
        print("[e2e]   B.7b injection points may have been missed for this exit path.")
        return

    by_agent = sir.get("by_agent", {})
    missing = sir.get("missing_skills_union", [])
    failed = sir.get("failed_skills_union", [])

    print("\n[e2e] ✅ skill_install_report present in round_result")
    print(f"[e2e]   by_agent keys: {list(by_agent.keys())}")
    for aid, rep in by_agent.items():
        print(
            f"[e2e]     {aid}: installed={rep.get('installed_count')} "
            f"missing={rep.get('missing_skills')} "
            f"failed={rep.get('failed_skills')}"
        )
    print(f"[e2e]   missing_skills_union: {missing}")
    print(f"[e2e]   failed_skills_union:  {failed}")

    if "django-orm-basics" in str(sir):
        print(
            "\n[e2e] 🎯 django-orm-basics observed — Manager picked the "
            "bootstrapped skill; install path was exercised end-to-end."
        )
    else:
        print(
            "\n[e2e] (Manager did not pick django-orm-basics this round — "
            "infrastructure is verified; whether Manager learns to pick "
            "a registered skill is product-level behavior.)"
        )

    print(f"\n[e2e] round.status: {run.status}")
    print(f"[e2e] round.summary (first 500 chars): {run.summary[:500]}")


main()
