# -*- coding: utf-8 -*-
"""HiveCore Runner - 将 HiveCore 执行能力集成到 Django Backend。

本模块实现了 HiveCore ExecutionLoop 的 Backend 集成版本，
通过适配器层将 Django 模型转换为 HiveCore 所需的数据结构。

关键组件:
- HiveCoreRunner: 主入口类，封装 ExecutionLoop 的初始化和执行
- 适配器: 将 Backend 数据转换为 HiveCore 格式

使用方式:
    runner = HiveCoreRunner(
        project=project,
        requirement=requirement,
        workspace_dir=workspace_dir,
        llm_model=llm,
    )
    result = await runner.run()
"""
import asyncio
import logging
from pathlib import Path
from typing import Any, Callable, Optional

from django.conf import settings

from api.models import Project
from execution.adapters import (
    IntentRequestAdapter,
    AcceptanceCriteriaAdapter,
    ProjectMemoryAdapter,
    ExecutionReportAdapter,
    AcceptanceAgentAdapter,
    AgentSelectionAdapter,
    TaskGraphAdapter,
)
from execution.services import AgentSyncService
from execution.models import ExecutionRound

logger = logging.getLogger(__name__)


# 检查是否运行在 AWS ECS 中
IS_AWS_ECS = (
    getattr(settings, 'AWS_EXECUTION_ENV', None) == 'AWS_ECS_FARGATE'
    or settings.ENVIRONMENT == 'aws_ecs'
)


class HiveCoreRunner:
    """HiveCore 执行器的 Backend 集成版本。

    这个类封装了 HiveCore 的 ExecutionLoop，提供与 Backend 兼容的接口。

    主要功能:
    1. 初始化 HiveCore 执行环境 (ExecutionLoop, AssistantOrchestrator 等)
    2. 将 Django Project 转换为 HiveCore IntentRequest
    3. 执行任务并返回兼容 Backend 的结果格式
    4. 支持 SSE 进度更新

    Attributes:
        project: Django Project 模型实例
        requirement: 用户需求文本
        workspace_dir: 工作目录路径
        execution_round_id: 执行轮次 ID (用于进度追踪)
        tenant_id: 租户 ID
        llm_model: LLM 模型实例
        max_rounds: 最大执行轮次
        use_parallel: 是否使用并行执行
    """

    def __init__(
        self,
        project: Project,
        requirement: str,
        workspace_dir: str,
        execution_round_id: str,
        tenant_id: str | None = None,
        llm_model: Any = None,
        max_rounds: int = 3,
        use_parallel: bool = False,
        enable_acceptance: bool = True,
    ):
        """初始化 HiveCoreRunner。

        Args:
            project: Django Project 模型实例
            requirement: 用户需求文本
            workspace_dir: 工作目录路径
            execution_round_id: 执行轮次 ID (用于进度追踪)
            tenant_id: 租户 ID
            llm_model: LLM 模型实例 (如果不提供，会自动初始化)
            max_rounds: 最大执行轮次
            use_parallel: 是否使用并行执行
            enable_acceptance: 是否启用验收代理
        """
        self.project = project
        self.requirement = requirement
        self.workspace_dir = Path(workspace_dir)
        self.execution_round_id = execution_round_id
        self.tenant_id = tenant_id
        self.llm_model = llm_model
        self.max_rounds = max_rounds
        self.use_parallel = use_parallel
        self.enable_acceptance = enable_acceptance

        # 确保工作目录存在
        self.workspace_dir.mkdir(parents=True, exist_ok=True)

        # HiveCore 组件 (延迟初始化)
        self._execution_loop: Any = None
        self._orchestrator: Any = None
        self._project_pool: Any = None
        self._memory_pool: Any = None
        self._resource_library: Any = None
        self._task_graph_builder: Any = None
        self._kpi_tracker: Any = None
        self._system_registry: Any = None

        # P1 增强: Agent 同步和选择（暂时禁用以避免 async/sync 混合问题）
        self._agent_sync_enabled: bool = False

        # 进度更新回调
        self._progress_callback: Optional[Callable[[str, str, str, int], None]] = None

    def set_progress_callback(
        self,
        callback: Callable[[str, str, str, int], None],
    ) -> None:
        """设置进度更新回调。

        Args:
            callback: 回调函数，签名为 (phase, agent, task, percent)
        """
        self._progress_callback = callback

    def _update_progress(
        self,
        phase: str,
        agent: str = "",
        task: str = "",
        percent: int = 0,
    ) -> None:
        """更新执行进度。

        Args:
            phase: 执行阶段
            agent: 当前 Agent
            task: 当前任务
            percent: 进度百分比
        """
        if self._progress_callback:
            try:
                import inspect
                result = self._progress_callback(phase, agent, task, percent)
                # 如果回调是 async 函数，需要 await
                if inspect.iscoroutine(result):
                    # 在 async 上下文中，使用 create_task 或 asyncio.ensure_future
                    # 但这里在同步上下文中，所以用 asyncio.run 会创建新的事件循环
                    # 简单的解决方案是忽略进度更新，或者在真正需要时重构
                    import asyncio
                    try:
                        loop = asyncio.get_event_loop()
                        if loop.is_running():
                            # 事件循环正在运行，创建任务
                            asyncio.create_task(result)
                        else:
                            # 事件循环未运行，运行它
                            asyncio.run(result)
                    except RuntimeError:
                        # 没有事件循环，忽略
                        pass
            except Exception as e:
                logger.warning(f"Progress callback failed: {e}")

    def _initialize_llm(self) -> Any:
        """初始化 LLM 模型。

        Returns:
            LLM 模型实例

        来源: agentscope/scripts/_llm_utils.py:initialize_llm
        """
        if self.llm_model:
            return self.llm_model

        try:
            from agentscope.scripts._llm_utils import initialize_llm

            self._update_progress("initializing_llm", "", "Initializing LLM", 15)
            llm, provider = initialize_llm("auto")
            logger.info(f"[HiveCoreRunner] LLM initialized: {provider}")
            return llm
        except Exception as e:
            logger.error(f"[HiveCoreRunner] Failed to initialize LLM: {e}")
            raise

    def _initialize_hivecore_components(self, llm: Any) -> None:
        """初始化 HiveCore 核心组件。

        Args:
            llm: LLM 模型实例

        初始化的组件:
        - SystemRegistry: 用户和 AA 绑定管理
        - ProjectPool: 项目上下文管理
        - MemoryPool: 内存池
        - ResourceLibrary: 资源库
        - AssistantOrchestrator: Agent 编排器
        - TaskGraphBuilder: 任务图构建器
        - KPITracker: KPI 追踪器
        - ExecutionLoop: 执行循环

        来源:
        - SystemRegistry: agentscope/src/agentscope/ones/_system.py:45-63
        - ProjectPool: agentscope/src/agentscope/ones/memory.py:591-608
        - MemoryPool: agentscope/src/agentscope/ones/memory.py:621-633
        - ResourceLibrary: agentscope/src/agentscope/ones/memory.py:645-669
        - AssistantOrchestrator: agentscope/src/agentscope/ones/intent.py:78-129
        - TaskGraphBuilder: agentscope/src/agentscope/ones/task_graph.py:179-194
        - KPITracker: agentscope/src/agentscope/ones/kpi.py:30-115
        - ExecutionLoop: agentscope/src/agentscope/ones/execution.py:411-485
        """
        from agentscope.ones import (
            SystemRegistry,
            ProjectPool,
            MemoryPool,
            ResourceLibrary,
            AssistantOrchestrator,
            TaskGraphBuilder,
            KPITracker,
            ExecutionLoop,
        )
        from agentscope.agent import spawn_metaso_agent

        self._update_progress("initializing_components", "", "Initializing HiveCore components", 20)

        # 1. SystemRegistry
        self._system_registry = SystemRegistry()

        # 2. ProjectPool
        self._project_pool = ProjectPool()

        # 3. MemoryPool
        self._memory_pool = MemoryPool()

        # 4. ResourceLibrary
        self._resource_library = ResourceLibrary()

        # 5. AssistantOrchestrator
        self._orchestrator = AssistantOrchestrator(
            system_registry=self._system_registry,
            spawn_factory=spawn_metaso_agent,
            enable_multi_agent=True,
            model_config_name=getattr(settings, 'HIVECORE_MODEL_CONFIG', None),
        )

        # 从 registry 加载已注册的 agents
        loaded_count = self._orchestrator.load_from_registry()
        logger.info(f"[HiveCoreRunner] Loaded {loaded_count} agents from registry")

        # P1 增强: 同步 Backend Agent 到 HiveCore
        if self._agent_sync_enabled:
            self._update_progress("syncing_agents", "", "Syncing Backend agents to HiveCore", 22)
            sync_result = AgentSyncService.sync_all_agents(self._orchestrator)
            logger.info(
                f"[HiveCoreRunner] Synced {sync_result['synced_count']}/{sync_result['total_count']} "
                f"Backend agents to HiveCore"
            )

        # 6. TaskGraphBuilder
        self._task_graph_builder = TaskGraphBuilder(
            fallback_agent_id="developer",
            use_type_routing=True,
        )

        # 7. KPITracker
        self._kpi_tracker = KPITracker(target_reduction=0.9)

        # 8. AcceptanceAgent (完整集成)
        acceptance_agent = None
        if self.enable_acceptance:
            try:
                acceptance_agent = AcceptanceAgentAdapter.initialize_agent(
                    model=llm,
                    project_id=str(self.project.id),
                    runtime_workspace=None,  # 暂不支持 RuntimeWorkspace
                    playwright_mcp=None,  # 暂不支持 Playwright
                    http_port=None,
                    default_timeout=120,
                )
                logger.info("[HiveCoreRunner] AcceptanceAgent initialized (P1 enhanced)")
            except Exception as e:
                logger.warning(f"[HiveCoreRunner] Failed to initialize AcceptanceAgent: {e}")

        # 9. ExecutionLoop
        self._execution_loop = ExecutionLoop(
            project_pool=self._project_pool,
            memory_pool=self._memory_pool,
            resource_library=self._resource_library,
            orchestrator=self._orchestrator,
            task_graph_builder=self._task_graph_builder,
            kpi_tracker=self._kpi_tracker,
            max_rounds=self.max_rounds,
            acceptance_agent=acceptance_agent,
            workspace_dir=str(self.workspace_dir),
            enable_project_context=True,
            enable_parallel_execution=self.use_parallel,
            enable_agent_msghub=True,  # 启用 MsgHub 进行 Agent 通信
            enable_task_validation=False,  # 暂不启用任务级验证
        )

        # 设置 LLM 到 orchestrator 的 team_selector
        self._orchestrator.set_team_selector_model(llm)

        logger.info("[HiveCoreRunner] All HiveCore components initialized (P1 enhanced)")

    async def run(self) -> dict[str, Any]:
        """执行 HiveCore 任务。

        Returns:
            Backend 兼容的结果字典，包含:
            - status: 'completed' 或 'failed'
            - summary: 执行摘要
            - total_tokens: 总 token 数
            - total_cost: 总成本
            - total_llm_calls: LLM 调用次数
            - deliverables: 交付物字典
            - rounds: 轮次结果列表
        """
        self._update_progress("starting", "", "Starting HiveCore execution", 10)

        try:
            # 1. 初始化 LLM
            llm = self._initialize_llm()

            # 2. 初始化 HiveCore 组件
            self._initialize_hivecore_components(llm)

            # 3. 构建 IntentRequest 和 AcceptanceCriteria
            self._update_progress("building_intent", "", "Analyzing requirements", 25)

            intent = IntentRequestAdapter.from_requirement(
                requirement=self.requirement,
                project=self.project,
                user_id=f"tenant-{self.tenant_id}" if self.tenant_id else f"user-{self.project.id}",
                artifact_type=getattr(self.project, 'artifact_type', None) or "web",
            )

            acceptance = IntentRequestAdapter.build_acceptance_criteria(self.project)

            logger.info(
                f"[HiveCoreRunner] Intent created: {len(intent.requirements)} requirements, "
                f"artifact_type={intent.artifact_type}"
            )

            # 4. 同步 ProjectMemory
            self._update_progress("syncing_memory", "", "Syncing project memory", 30)
            project_memory = ProjectMemoryAdapter.from_project(
                project=self.project,
                workspace_dir=str(self.workspace_dir),
            )
            # 设置到 execution loop
            self._execution_loop._project_memories[str(self.project.id)] = project_memory

            # 5. 执行任务
            self._update_progress("executing", "", "Running agents", 40)

            # 使用 sync 版本的 run_cycle (避免 async 兼容性问题)
            report = self._execution_loop.run_cycle(
                intent=intent,
                acceptance=acceptance,
                baseline_cost=1.0,  # 归一化 baseline
                observed_cost=1.0,
                baseline_time=300.0,  # 5 分钟 baseline
                observed_time=300.0,
            )

            logger.info(
                f"[HiveCoreRunner] Execution completed: accepted={report.accepted}, "
                f"tasks={len(report.task_status)}"
            )

            # 6. 转换结果
            self._update_progress("finalizing", "", "Processing results", 90)

            # 获取 ExecutionRound 实例 - 使用 sync_to_async 包装
            from asgiref.sync import sync_to_async
            get_round = sync_to_async(ExecutionRound.objects.get, thread_sensitive=True)
            execution_round = await get_round(id=self.execution_round_id)

            # 转换为 Backend 格式
            result = ExecutionReportAdapter.to_dict(report, execution_round)

            # 更新 ExecutionRound
            # ExecutionReportAdapter.update_execution_round 使用了 ORM，也需要包装
            from execution.models import ExecutionRound as ER
            save_round = sync_to_async(lambda r: r.save(), thread_sensitive=True)

            # 更新统计信息
            if hasattr(report.kpi, "token_cost_snapshot"):
                snapshot = report.kpi.token_cost_snapshot
                execution_round.total_tokens = getattr(snapshot, "total_tokens", 0)
                from decimal import Decimal
                execution_round.total_cost_usd = Decimal(str(getattr(snapshot, "total_cost_usd", 0.0)))

            if hasattr(report.kpi, "total_llm_calls"):
                execution_round.total_llm_calls = report.kpi.total_llm_calls

            # 更新状态
            if report.accepted:
                execution_round.complete(summary="Execution completed successfully")
            else:
                execution_round.fail(error_message="Execution failed acceptance criteria")

            # 更新 summary
            if report.acceptance_result:
                execution_round.summary = report.acceptance_result.summary or execution_round.summary

            await save_round(execution_round)

            # 同步 memory 回 project - 使用 sync_to_async 包装
            sync_memory = sync_to_async(ProjectMemoryAdapter.sync_to_project, thread_sensitive=True)
            await sync_memory(project_memory, self.project)

            self._update_progress("completed", "", "", 100)

            return result

        except Exception as e:
            logger.exception(f"[HiveCoreRunner] Execution failed: {e}")
            self._update_progress("failed", "", str(e), 0)
            raise


async def run_hivecore_for_api(
    execution_round_id: str,
    project_id: str,
    requirement: str,
    tenant_id: str | None = None,
    llm_model: Any = None,
    workspace_dir: str | None = None,
    max_rounds: int = 3,
    use_parallel: bool = False,
) -> dict[str, Any]:
    """为 API 调用运行 HiveCore 执行。

    这是与 runner.run_execution_for_api 兼容的入口函数。

    Args:
        execution_round_id: 执行轮次 ID
        project_id: 项目 ID
        requirement: 用户需求文本
        tenant_id: 租户 ID
        llm_model: LLM 模型实例
        workspace_dir: 工作目录路径
        max_rounds: 最大执行轮次
        use_parallel: 是否使用并行执行

    Returns:
        Backend 兼容的结果字典
    """
    from django.conf import settings
    from asgiref.sync import sync_to_async
    from pathlib import Path

    # 确定工作目录
    if workspace_dir is None:
        workspace_base = Path(getattr(settings, 'EXECUTION_WORKSPACE_DIR', '/tmp/hivecore_workspaces'))
        workspace_dir = str(workspace_base / project_id)

    # 获取 Project - 使用 sync_to_async 包装 Django ORM 调用
    from api.models import Project
    get_project = sync_to_async(Project.objects.get, thread_sensitive=True)
    project = await get_project(id=project_id)

    # 定义进度更新函数 - 使用 sync_to_async 包装 Django ORM 调用
    async def update_progress(phase: str, agent: str = '', task: str = '', percent: int = 0):
        """更新执行进度。"""
        try:
            from execution.models import ExecutionProgress, ExecutionRound
            from observability.pubsub import publish_execution_progress
            from asgiref.sync import sync_to_async

            # 使用 sync_to_async 包装 ORM 调用
            get_progress = sync_to_async(ExecutionProgress.objects.get, thread_sensitive=True)
            progress = await get_progress(execution_round_id=execution_round_id)
            progress.update_phase(phase, agent, task)
            if percent > 0:
                progress.update_progress(percent)

            # 保存 progress
            save_progress = sync_to_async(progress.save, thread_sensitive=True)
            await save_progress()

            # 推送 SSE 事件
            get_round = sync_to_async(
                lambda: ExecutionRound.objects.select_related('tenant').get(id=execution_round_id),
                thread_sensitive=True
            )
            execution_round = await get_round()
            if execution_round.tenant:
                publish_execution_progress(
                    execution_round_id=execution_round_id,
                    tenant_id=str(execution_round.tenant.id),
                    status=execution_round.status,
                    phase=phase,
                    current_agent=agent,
                    current_task=task,
                    progress_percent=percent,
                    completed_tasks=progress.completed_tasks,
                    total_tasks=progress.total_tasks,
                    message=task,
                )
        except Exception as e:
            logger.warning(f"Failed to update progress: {e}")

    # 创建并运行 HiveCoreRunner
    runner = HiveCoreRunner(
        project=project,
        requirement=requirement,
        workspace_dir=workspace_dir,
        execution_round_id=execution_round_id,
        tenant_id=tenant_id,
        llm_model=llm_model,
        max_rounds=max_rounds,
        use_parallel=use_parallel,
    )

    runner.set_progress_callback(update_progress)

    return await runner.run()
