# -*- coding: utf-8 -*-
"""Execution runner - bridges Django backend with AgentScope.

This module provides the run_execution_for_api() function that can be called
from Celery tasks to execute HiveCore projects.

仅支持 HiveCore 模式: 使用 HiveCoreRunner (ExecutionLoop)
"""
import logging
import os
from typing import Any

from asgiref.sync import async_to_sync

logger = logging.getLogger(__name__)

# Check if running in AWS ECS (Worker container)
IS_AWS_ECS = os.getenv('AWS_EXECUTION_ENV') == 'AWS_ECS_FARGATE' or os.getenv('ECS_CONTAINER_METADATA_URI') is not None


def run_execution_for_api(
    execution_round_id: str,
    project_id: str,
    requirement: str,
    tenant_id: str | None = None,
    api_key: str | None = None,
    backend_url: str = 'http://localhost:8000',
    max_rounds: int = 3,
    use_parallel: bool = True,
    use_pr_mode: bool = True,
    skip_validation: bool = False,
    use_edit_mode: bool = False,
) -> dict[str, Any]:
    """Run HiveCore execution for API.

    This is the main entry point for executing projects from the backend.
    It sets up the environment and calls the async execution function.

    Uses async_to_sync instead of asyncio.run() for compatibility with
    gevent-based workers (gunicorn --worker-class gevent).

    Args:
        execution_round_id: UUID of the ExecutionRound for progress tracking
        project_id: UUID of the Project being executed
        requirement: The requirement text to execute
        tenant_id: UUID of the Tenant for multi-tenant isolation
        api_key: Tenant API key for webhook authentication
        backend_url: Backend URL for webhook callbacks
        max_rounds: Maximum execution rounds
        use_parallel: Whether to use parallel execution
        use_pr_mode: Whether to use PR mode (delivery/ + working/ isolation)
        skip_validation: Whether to skip code validation
        use_edit_mode: Whether to use edit mode

    Returns:
        dict: Execution result with keys:
            - status: 'completed' or 'failed'
            - summary: Execution summary text
            - total_tokens: Total tokens consumed
            - total_cost: Total cost in USD
            - total_llm_calls: Total LLM API calls
            - deliverables: Dict of requirement_id -> file_path
            - rounds: List of round results
    """
    # Use async_to_sync for gevent compatibility instead of asyncio.run()
    return async_to_sync(_run_execution_async)(
        execution_round_id=execution_round_id,
        project_id=project_id,
        requirement=requirement,
        tenant_id=tenant_id,
        api_key=api_key,
        backend_url=backend_url,
        max_rounds=max_rounds,
        use_parallel=use_parallel,
        use_pr_mode=use_pr_mode,
        skip_validation=skip_validation,
        use_edit_mode=use_edit_mode,
    )


async def _run_execution_async(
    execution_round_id: str,
    project_id: str,
    requirement: str,
    tenant_id: str | None = None,
    api_key: str | None = None,
    backend_url: str = 'http://localhost:8000',
    max_rounds: int = 3,
    use_parallel: bool = True,
    use_pr_mode: bool = True,
    skip_validation: bool = False,
    use_edit_mode: bool = False,
) -> dict[str, Any]:
    """执行 HiveCore 任务 (仅 HiveCore 模式).

    此函数直接调用 HiveCoreRunner (ExecutionLoop) 执行任务。

    Args:
        execution_round_id: 执行轮次 ID
        project_id: 项目 ID
        requirement: 用户需求文本
        tenant_id: 租户 ID
        api_key: API 密钥 (暂未使用)
        backend_url: Backend URL (暂未使用)
        max_rounds: 最大执行轮次
        use_parallel: 是否使用并行执行
        use_pr_mode: 是否使用 PR 模式 (暂未使用)
        skip_validation: 是否跳过验证 (暂未使用)
        use_edit_mode: 是否使用编辑模式 (暂未使用)

    Returns:
        Backend 兼容的结果字典
    """
    logger.info("[Runner] Using HiveCoreExecutor (ExecutionLoop)")
    return await _run_with_hivecore(
        execution_round_id=execution_round_id,
        project_id=project_id,
        requirement=requirement,
        tenant_id=tenant_id,
        api_key=api_key,
        max_rounds=max_rounds,
        use_parallel=use_parallel,
    )


async def _run_with_hivecore(
    execution_round_id: str,
    project_id: str,
    requirement: str,
    tenant_id: str | None = None,
    api_key: str | None = None,
    max_rounds: int = 3,
    use_parallel: bool = True,
) -> dict[str, Any]:
    """使用 HiveCoreRunner 执行任务。

    直接使用 HiveCore 的 ExecutionLoop 执行任务。

    Args:
        execution_round_id: 执行轮次 ID
        project_id: 项目 ID
        requirement: 用户需求文本
        tenant_id: 租户 ID
        api_key: 租户 API Key (用于 WebhookExporter)
        max_rounds: 最大执行轮次
        use_parallel: 是否使用并行执行

    Returns:
        Backend 兼容的结果字典
    """
    from execution.hivecore_runner import run_hivecore_for_api

    logger.info("[HiveCoreRunner] Starting HiveCore execution")

    return await run_hivecore_for_api(
        execution_round_id=execution_round_id,
        project_id=project_id,
        requirement=requirement,
        tenant_id=tenant_id,
        api_key=api_key,
        max_rounds=max_rounds,
        use_parallel=use_parallel,
    )
