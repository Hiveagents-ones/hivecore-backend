# -*- coding: utf-8 -*-
"""A2A Celery Tasks — replace 30+ Per-Tool-Call tasks with 3 clean tasks.

Architecture comparison:
    Before (Per-Tool-Call):
        30+ Celery tasks in chain, each suspending/resuming workers.
        10,021 lines in execution/tasks.py.

    After (A2A):
        3 tasks. Each agent runs independently in ECS.
        Orchestrator only does DAG scheduling + A2A client calls.
"""
from __future__ import annotations

import asyncio
import logging
import traceback
from datetime import datetime

from celery import shared_task

logger = logging.getLogger(__name__)


@shared_task(bind=True, max_retries=0, time_limit=1800, soft_time_limit=1740,
             acks_late=True, reject_on_worker_lost=True)
def execute_project_a2a(self, execution_round_id: str) -> dict:
    """Main A2A execution task — replaces the entire Per-Tool-Call chain.

    Flow:
        1. Load ExecutionRound and Project from DB
        2. Build TaskGraph (reuse existing planning)
        3. Launch N ECS Agent containers (A2A Servers)
        4. Execute TaskGraph via A2A Orchestrator
        5. Collect artifacts
        6. Run acceptance (optional)
        7. Clean up ECS tasks
        8. Update ExecutionRound status

    Args:
        execution_round_id: UUID of the ExecutionRound to execute.

    Returns:
        dict with execution summary.
    """
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(
            _execute_project_a2a_async(execution_round_id, self)
        )
    finally:
        loop.close()


async def _execute_project_a2a_async(
    execution_round_id: str, celery_task
) -> dict:
    """Async implementation of the A2A execution flow."""
    from django.utils import timezone

    from execution.models import ExecutionRound

    from .ecs_launcher import ECSAgentLauncher
    from .orchestrator import A2AOrchestrator
    from .sse_bridge import SSEBridge

    # ── 1. Load execution context ──────────────────────────────
    try:
        execution_round = ExecutionRound.objects.select_related(
            "project"
        ).get(id=execution_round_id)
    except ExecutionRound.DoesNotExist:
        logger.error("ExecutionRound %s not found", execution_round_id)
        return {"success": False, "error": "ExecutionRound not found"}

    project = execution_round.project
    tenant_id = str(execution_round.tenant_id)

    execution_round.status = "running"
    execution_round.started_at = timezone.now()
    execution_round.execution_phase = "planning"
    execution_round.celery_task_id = celery_task.request.id or ""
    execution_round.save(
        update_fields=[
            "status", "started_at", "execution_phase", "celery_task_id"
        ]
    )

    sse = SSEBridge(
        execution_round_id=execution_round_id,
        tenant_id=tenant_id,
        project_id=str(project.id),
    )

    launcher = ECSAgentLauncher()
    orchestrator = A2AOrchestrator(launcher=launcher, sse_bridge=sse)

    try:
        # ── 2. Build TaskGraph ─────────────────────────────────
        sse.on_progress(phase="planning", message="Building task graph...")

        graph_data, agent_configs = await _build_graph_and_configs(
            project, execution_round
        )

        total_nodes = len(graph_data.get("nodes", []))
        sse.on_progress(
            phase="planning",
            message=f"Task graph built: {total_nodes} task(s), "
            f"{len(agent_configs)} agent(s)",
            total_tasks=total_nodes,
        )

        execution_round.execution_phase = "launching"
        execution_round.save(update_fields=["execution_phase"])

        # ── 3. Launch agents ───────────────────────────────────
        # Get LLM config from project or environment
        llm_config = _get_llm_config(project)

        ready_agents = await orchestrator.setup_agents(
            agent_configs,
            common_kwargs={
                "execution_id": execution_round_id,
                "tenant_id": tenant_id,
                **llm_config,
            },
        )

        # Store ECS context for tracking
        execution_round.ecs_context = {
            "agents": [
                {
                    "agent_id": a.agent_id,
                    "role": a.role,
                    "task_arn": a.task_arn,
                    "url": a.url,
                }
                for a in ready_agents
            ],
            "architecture": "a2a",
        }
        execution_round.execution_phase = "executing"
        execution_round.save(
            update_fields=["ecs_context", "execution_phase"]
        )

        # ── 4. Execute TaskGraph ───────────────────────────────
        intent = execution_round.requirement_text or ""
        outputs = await orchestrator.execute_task_graph(graph_data, intent)

        # ── 5. Collect & merge artifacts ──────────────────────
        succeeded = [o for o in outputs if o.success]
        failed = [o for o in outputs if not o.success]

        execution_round.execution_phase = "collecting"
        execution_round.save(update_fields=["execution_phase"])

        collection = await orchestrator.collect_artifacts(outputs)

        # Upload merged files to S3
        s3_keys: dict[str, str] = {}
        if collection.success:
            from .artifact_collector import ArtifactCollector

            collector = ArtifactCollector()
            s3_keys = await collector.upload_to_s3(
                collection,
                execution_round_id=execution_round_id,
                tenant_id=tenant_id,
                project_id=str(project.id),
            )
            collector.cleanup(collection)

        # Aggregate usage
        total_cost = sum(
            o.usage.get("total_cost_usd", 0) for o in outputs
        )
        total_tokens = sum(
            o.usage.get("input_tokens", 0) + o.usage.get("output_tokens", 0)
            for o in outputs
        )

        execution_round.total_cost_usd = total_cost
        execution_round.total_tokens = total_tokens

        # ── 6. Determine final status ─────────────────────────
        if failed and not succeeded:
            execution_round.status = "failed"
            execution_round.error_message = "; ".join(
                f"[{o.role}] {o.error[:200]}" for o in failed
            )
        else:
            execution_round.status = "completed"

        file_count = len(collection.files) if collection.success else 0
        conflict_count = len(collection.conflicts) if collection.success else 0

        execution_round.summary = (
            f"A2A execution: {len(succeeded)} succeeded, "
            f"{len(failed)} failed, "
            f"{file_count} files merged"
            f"{f', {conflict_count} conflicts' if conflict_count else ''}, "
            f"cost=${total_cost:.4f}"
        )
        execution_round.completed_at = timezone.now()
        execution_round.execution_phase = "completed"
        execution_round.save()

        sse.on_progress(
            phase="completed",
            completed_tasks=len(succeeded),
            total_tasks=total_nodes,
            progress_percent=100,
            message=execution_round.summary,
        )

        logger.info(
            "Execution %s completed: %s",
            execution_round_id,
            execution_round.summary,
        )

        return {
            "success": execution_round.status == "completed",
            "summary": execution_round.summary,
            "outputs": len(outputs),
            "succeeded": len(succeeded),
            "failed": len(failed),
            "files_merged": file_count,
            "s3_keys": len(s3_keys),
        }

    except Exception as exc:
        logger.exception("A2A execution failed: %s", execution_round_id)
        execution_round.status = "failed"
        execution_round.error_message = (
            f"{type(exc).__name__}: {str(exc)[:500]}"
        )
        execution_round.execution_phase = "failed"
        execution_round.completed_at = timezone.now()
        execution_round.save()

        sse.on_progress(
            phase="failed",
            message=f"Execution failed: {str(exc)[:200]}",
        )

        return {
            "success": False,
            "error": str(exc),
            "traceback": traceback.format_exc()[:2000],
        }

    finally:
        # ── 7. Cleanup ECS tasks ───────────────────────────────
        await orchestrator.teardown()


@shared_task(time_limit=300, soft_time_limit=280)
def acceptance_a2a(execution_round_id: str) -> dict:
    """Run acceptance validation on completed execution.

    Can optionally use a dedicated QA agent via A2A.

    Args:
        execution_round_id: UUID of the ExecutionRound.

    Returns:
        dict with acceptance result.
    """
    from execution.models import ExecutionRound

    try:
        er = ExecutionRound.objects.get(id=execution_round_id)
    except ExecutionRound.DoesNotExist:
        return {"success": False, "error": "ExecutionRound not found"}

    if er.status != "completed":
        return {"success": False, "error": f"Round not completed: {er.status}"}

    # TODO: Implement QA agent acceptance via A2A
    # For now, auto-accept if execution succeeded
    logger.info("Acceptance auto-passed for %s", execution_round_id)
    return {"success": True, "accepted": True, "method": "auto"}


@shared_task(time_limit=120, soft_time_limit=100)
def cleanup_ecs_agents(execution_round_id: str) -> dict:
    """Clean up any remaining ECS agent tasks.

    Safety net for cases where teardown didn't complete in the main task.

    Args:
        execution_round_id: UUID of the ExecutionRound.

    Returns:
        dict with cleanup result.
    """
    from execution.models import ExecutionRound

    from .ecs_launcher import ECSAgentLauncher

    try:
        er = ExecutionRound.objects.get(id=execution_round_id)
    except ExecutionRound.DoesNotExist:
        return {"stopped": 0}

    ecs_context = er.ecs_context or {}
    agents = ecs_context.get("agents", [])
    if not agents:
        return {"stopped": 0}

    launcher = ECSAgentLauncher()
    stopped = 0

    for agent in agents:
        task_arn = agent.get("task_arn", "")
        if task_arn:
            try:
                launcher.ecs.stop_task(
                    cluster=launcher.cluster,
                    task=task_arn,
                    reason="Cleanup: execution complete",
                )
                stopped += 1
            except Exception:
                pass

    logger.info(
        "Cleanup: stopped %d/%d agent tasks for %s",
        stopped, len(agents), execution_round_id,
    )
    return {"stopped": stopped, "total": len(agents)}


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


async def _build_graph_and_configs(
    project, execution_round
) -> tuple[dict, list[dict]]:
    """Build TaskGraph and extract agent configurations.

    Reuses the existing HiveCore planning pipeline:
    1. Initialize LLM and HiveCore components
    2. Build TaskGraph from requirement
    3. Extract unique roles and build agent configs

    Returns:
        (graph_data, agent_configs) tuple.
    """
    from execution.hivecore_runner import (
        build_task_graph_from_requirement,
        initialize_hivecore_components_for_task,
        initialize_llm_for_task,
    )

    llm = initialize_llm_for_task()

    components = await initialize_hivecore_components_for_task(
        project=project,
        execution_round=execution_round,
        llm=llm,
    )

    requirement = execution_round.requirement_text or ""
    graph_data = build_task_graph_from_requirement(
        orchestrator=components["orchestrator"],
        task_graph_builder=components["task_graph_builder"],
        project=project,
        requirement=requirement,
    )

    # Extract unique agent roles from task graph nodes
    seen_roles: dict[str, dict] = {}
    for node in graph_data.get("nodes", []):
        meta = node.get("metadata", {}) or {}
        agent_ids = node.get("assigned_agent_ids") or node.get("agent_ids") or []
        for aid in agent_ids:
            if aid not in seen_roles:
                if meta.get("is_scaffold"):
                    # Scaffold node gets a dedicated agent for project skeleton
                    seen_roles[aid] = {
                        "agent_id": aid,
                        "role": "scaffold",
                        "system_prompt": _get_scaffold_prompt(requirement),
                    }
                else:
                    role = _agent_id_to_role(aid)
                    seen_roles[aid] = {
                        "agent_id": aid,
                        "role": role,
                        "system_prompt": _get_agent_prompt(role, requirement),
                    }

    agent_configs = list(seen_roles.values())

    # Fallback: if no agents assigned, create a single general agent
    if not agent_configs:
        agent_configs = [
            {
                "agent_id": "agent-general",
                "role": "developer",
                "system_prompt": "You are a full-stack developer.",
            }
        ]

    return graph_data, agent_configs


def _agent_id_to_role(agent_id: str) -> str:
    """Convert an agent ID to a role name.

    Examples:
        "backend_agent_1" -> "backend"
        "frontend-specialist" -> "frontend"
        "agent-general" -> "developer"
    """
    role = agent_id.lower()
    for suffix in ("_agent", "-agent", "_specialist", "-specialist"):
        role = role.replace(suffix, "")
    # Remove trailing numbers
    role = role.rstrip("_-0123456789")
    return role or "developer"


def _get_scaffold_prompt(requirement: str) -> str:
    """Generate a system prompt for the scaffold agent.

    The scaffold agent outputs a collaboration specification document
    (not deliverables). This spec is passed via A2A messages to all
    subsequent agents as their working guide.
    """
    return (
        "You are a project planner. Your job is to analyze the "
        "requirements and output a **collaboration specification** "
        "in plain text.\n\n"
        "IMPORTANT: Do NOT produce final deliverables yourself. Your "
        "output is a text document that will be forwarded to other "
        "agents as their working guide. Each agent works in an isolated "
        "environment and cannot see your files — they can only read "
        "your text output.\n\n"
        "Your specification must include:\n"
        "1. Requirement analysis — project type and key decisions\n"
        "2. Deliverable structure — overall layout of the final output\n"
        "3. Task assignment — which agent produces which parts, with "
        "NO overlaps between agents\n"
        "4. Collaboration conventions — interfaces, naming, style, and "
        "constraints that all agents must follow\n\n"
        "Be precise and actionable. Other agents will follow your spec "
        "to produce their parts independently."
    )


def _get_agent_prompt(role: str, requirement: str) -> str:
    """Generate a system prompt for an agent based on its role."""
    role_prompts = {
        "backend": (
            "You are a backend engineer. Write clean, well-tested code "
            "using Python, Django, or FastAPI. Focus on API design, "
            "database models, and business logic."
        ),
        "frontend": (
            "You are a frontend engineer. Write clean TypeScript/React "
            "code with modern best practices. Focus on UI components, "
            "state management, and responsive design."
        ),
        "qa": (
            "You are a QA engineer. Write comprehensive tests, review "
            "code quality, and validate requirements are met."
        ),
        "devops": (
            "You are a DevOps engineer. Write Dockerfiles, CI/CD "
            "pipelines, and infrastructure-as-code."
        ),
    }
    return role_prompts.get(role, f"You are a {role} developer.")


def _get_llm_config(project) -> dict:
    """Extract LLM configuration for agent containers.

    Reads from project settings or falls back to environment variables.
    """
    import os

    config = {}

    # Try project-level LLM config first
    project_config = getattr(project, "llm_config", None) or {}
    if isinstance(project_config, dict):
        if project_config.get("api_key"):
            config["anthropic_api_key"] = project_config["api_key"]
        if project_config.get("base_url"):
            config["anthropic_base_url"] = project_config["base_url"]
        if project_config.get("model"):
            config["model"] = project_config["model"]

    # Fall back to environment
    if "anthropic_api_key" not in config:
        config["anthropic_api_key"] = os.environ.get(
            "ANTHROPIC_API_KEY", ""
        )
    if "anthropic_base_url" not in config:
        base_url = os.environ.get("ANTHROPIC_BASE_URL", "")
        if base_url:
            config["anthropic_base_url"] = base_url

    auth_token = os.environ.get("ANTHROPIC_AUTH_TOKEN", "")
    if auth_token:
        config["anthropic_auth_token"] = auth_token

    return config
