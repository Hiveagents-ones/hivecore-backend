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

from asgiref.sync import sync_to_async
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


async def save_execution_snapshot_to_project(execution_round: ExecutionRound, report) -> None:
    """保存执行数据快照到项目。

    在执行完成时，将执行相关的数据（进度、agent事件、工件等）
    保存到 Project 模型的 execution_snapshot 字段中，方便交付页面展示。

    Args:
        execution_round: 执行轮次实例
        report: 执行报告 (ExecutionReportAdapter 实例)
    """
    from asgiref.sync import sync_to_async
    from observability.models import ExecutionRecord, TimelineEvent

    try:
        # 使用 sync_to_async 访问 ForeignKey 关系，避免在 async 上下文中触发懒加载
        project = await sync_to_async(lambda: execution_round.project)()
        agentscope_project_id = str(project.id)

        # 获取执行记录和时间线事件
        execution_records = await sync_to_async(
            lambda: list(ExecutionRecord.objects.filter(
                agentscope_project_id=agentscope_project_id
            ).values('agent_name', 'status', 'start_time', 'end_time',
                     'duration_ms', 'llm_calls', 'total_tokens', 'total_cost_usd',
                     'content', 'error_message').order_by('start_time'))
        )()

        timeline_events = await sync_to_async(
            lambda: list(TimelineEvent.objects.filter(
                agentscope_project_id=agentscope_project_id
            ).values('id', 'timestamp', 'event_type', 'agentscope_agent_id',
                     'node_id', 'message', 'metadata').order_by('timestamp')[:200])
        )()

        # 获取执行进度
        progress = await sync_to_async(
            lambda: getattr(execution_round, 'progress', None)
        )()

        progress_data = None
        if progress:
            progress_data = {
                'current_phase': progress.current_phase,
                'current_agent': progress.current_agent,
                'current_task': progress.current_task,
                'progress_percent': progress.progress_percent,
                'completed_tasks': progress.completed_tasks,
                'total_tasks': progress.total_tasks,
                'completed_requirements': progress.completed_requirements,
                'total_requirements': progress.total_requirements,
            }

        # 获取工件列表
        artifacts = await sync_to_async(
            lambda: list(execution_round.artifacts.values(
                'id', 'artifact_type', 'file_path', 'file_name', 'language',
                'size_bytes', 'created_at'
            ).order_by('created_at'))
        )()

        # 获取 agent 选择决策
        agent_selections = await sync_to_async(
            lambda: list(execution_round.agent_selections.filter(
                is_selected=True
            ).values('agent__name', 'agent__agent_no', 'agent__avatar',
                     'agent__duty', 'total_score', 'role_assigned'))
        )()

        # 构建快照数据
        snapshot = {
            'execution_round_id': str(execution_round.id),
            'round_number': execution_round.round_number,
            'status': execution_round.status,
            'started_at': execution_round.started_at.isoformat() if execution_round.started_at else None,
            'completed_at': execution_round.completed_at.isoformat() if execution_round.completed_at else None,
            'duration_seconds': execution_round.duration_seconds,
            'summary': execution_round.summary,
            'total_tokens': execution_round.total_tokens,
            'total_cost_usd': str(execution_round.total_cost_usd),
            'total_llm_calls': execution_round.total_llm_calls,
            'progress': progress_data,
            'execution_records': list(execution_records),
            'timeline_events': list(timeline_events),
            'artifacts': list(artifacts),
            'agent_selections': list(agent_selections),
            'captured_at': execution_round.completed_at.isoformat() if execution_round.completed_at else None,
        }

        # 保存到项目，同时更新项目状态为已完成、阶段为交付
        await sync_to_async(lambda: Project.objects.filter(
            id=project.id
        ).update(
            latest_execution_round_id=str(execution_round.id),
            execution_snapshot=snapshot,
            status=Project.Status.COMPLETED,
            phase=Project.Phase.DELIVERY,
        ))()

        logger.info(f"[ExecutionSnapshot] Saved snapshot to project {project.id}, "
                   f"round {execution_round.round_number}, "
                   f"{len(execution_records)} records, {len(timeline_events)} events, "
                   f"{len(artifacts)} artifacts")

    except Exception as e:
        logger.exception(f"[ExecutionSnapshot] Failed to save snapshot: {e}")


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
        api_key: str | None = None,
        llm_model: Any = None,
        max_rounds: int = 3,
        use_parallel: bool = False,
        enable_acceptance: bool = True,
        skip_ecs_start: bool = False,
    ):
        """初始化 HiveCoreRunner。

        Args:
            project: Django Project 模型实例
            requirement: 用户需求文本
            workspace_dir: 工作目录路径
            execution_round_id: 执行轮次 ID (用于进度追踪)
            tenant_id: 租户 ID
            api_key: 租户 API Key (用于 WebhookExporter，避免在 async 上下文中访问 ORM)
            llm_model: LLM 模型实例 (如果不提供，会自动初始化)
            max_rounds: 最大执行轮次
            use_parallel: 是否使用并行执行
            enable_acceptance: 是否启用验收代理
            skip_ecs_start: 是否跳过 ECS 启动 (Per-Tool-Call 架构中已由入口任务启动)
        """
        self.project = project
        self.requirement = requirement
        self.workspace_dir = Path(workspace_dir)
        self.execution_round_id = execution_round_id
        self.tenant_id = tenant_id
        self.api_key = api_key
        self.llm_model = llm_model
        self.max_rounds = max_rounds
        self.use_parallel = use_parallel
        self.skip_ecs_start = skip_ecs_start

        # Set global default workspace for claude_code_edit
        try:
            from agentscope.scripts._claude_code import set_default_workspace
            set_default_workspace(str(self.workspace_dir))
            logger.info(f"[HiveCoreRunner] Set default workspace: {self.workspace_dir}")
        except ImportError:
            pass
        self.enable_acceptance = enable_acceptance

        # 确保工作目录存在 (仅在本地模式下)
        if not skip_ecs_start:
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

        # P1 增强: Agent 同步和选择（启用以支持前端配置的团队成员）
        self._agent_sync_enabled: bool = True

        # 进度更新回调
        self._progress_callback: Optional[Callable[[str, str, str, int], None]] = None

        # 容器隔离支持 - 强制使用 ECS Fargate 容器
        self._runtime_workspace: Any = None
        # ECS 必需模式，禁用本地文件系统操作
        self._use_container: bool = True  # 强制启用，不可配置

        # Playwright MCP client for browser testing
        self._playwright_mcp: Any = None

    def set_progress_callback(
        self,
        callback: Callable[[str, str, str, int], None],
    ) -> None:
        """设置进度更新回调。

        Args:
            callback: 回调函数，签名为 (phase, agent, task, percent)
        """
        self._progress_callback = callback

    async def _start_container_workspace(self) -> None:
        """启动容器隔离的工作区。

        使用 AWSRuntimeWorkspace 启动独立的 ECS Fargate 任务，
        确保文件操作在 ECS 容器内进行，而不是在宿主机上。

        注意：此方法强制使用 ECS 容器，如果启动失败将抛出异常。
        如果 skip_ecs_start=True，则假设 ECS 已由外部启动，仅设置 workspace 路径。
        """
        # Per-Tool-Call 架构：如果 ECS 已由 execute_project_task_v2 启动，跳过启动步骤
        if self.skip_ecs_start:
            self.workspace_dir = "/workspace"
            logger.info("[HiveCoreRunner] Skipping ECS start (already started by entry task)")
            return

        try:
            from agentscope.scripts._aws_runtime import AWSRuntimeWorkspace
            from agentscope.scripts._claude_code import (
                set_ecs_context, clear_container_context, set_sse_context
            )

            # 清除可能遗留的旧 ECS context（防止多任务并行时状态污染）
            clear_container_context()
            logger.info("[HiveCoreRunner] Cleared old ECS context before starting new workspace")

            await self._update_progress_async("starting_ecs", "", "Starting AWS ECS workspace", 5)

            # 创建 AWSRuntimeWorkspace（ECS Fargate 任务）
            self._runtime_workspace = AWSRuntimeWorkspace(
                execution_id=f"exec-{self.execution_round_id[:8]}",
                tenant_id=self.tenant_id or f"tenant-{self.project.id}",
                project_id=str(self.project.id),
                cluster_name="hivecore-cluster",
                task_definition="hivecore-sandbox",
                region="ap-northeast-1",
                timeout=1800,  # 30分钟超时
            )

            # 启动 ECS 任务
            success = await self._runtime_workspace.start()
            if not success:
                raise RuntimeError("Failed to start AWS ECS task")

            logger.info(
                f"[HiveCoreRunner] ECS task started: {self._runtime_workspace.task_arn}"
            )

            # 设置 ECS 上下文，让 claude_code_edit 在 ECS 容器内执行
            set_ecs_context(
                task_arn=self._runtime_workspace.task_arn,
                cluster="hivecore-cluster",
                region="ap-northeast-1",
                container_name="sandbox",
                workspace="/workspace",
            )

            # 设置 SSE 上下文，让 ClaudeCode 工具调用事件推送到前端
            set_sse_context(
                execution_round_id=self.execution_round_id,
                tenant_id=self.tenant_id,
            )

            # 更新 workspace_dir 为容器内路径
            self.workspace_dir = "/workspace"

            # ⭐ Per-Tool-Call 架构: 保存 ecs_context 到数据库
            # 这样其他 Worker 可以 attach 到同一个 ECS 容器
            try:
                from asgiref.sync import sync_to_async
                from execution.models import ExecutionRound

                async def save_ecs_context():
                    execution_round = await sync_to_async(
                        ExecutionRound.objects.get, thread_sensitive=True
                    )(id=self.execution_round_id)
                    execution_round.ecs_context = {
                        'task_arn': self._runtime_workspace.task_arn,
                        'cluster': 'hivecore-cluster',
                        'region': 'ap-northeast-1',
                        'container_name': 'sandbox',
                        'workspace': '/workspace',
                    }
                    execution_round.execution_phase = 'ecs_started'
                    await sync_to_async(
                        execution_round.save,
                        thread_sensitive=True
                    )(update_fields=['ecs_context', 'execution_phase', 'updated_at'])
                    logger.info(f"[HiveCoreRunner] Saved ecs_context to ExecutionRound {self.execution_round_id}")

                await save_ecs_context()
            except Exception as e:
                logger.warning(f"[HiveCoreRunner] Failed to save ecs_context: {e}")

            # ⭐ Collect and install MCP configs for all project Agents
            # This enables Claude Code in the ECS container to use MCP tools
            try:
                from execution.tasks import (
                    _collect_project_mcp_configs,
                    _install_mcp_to_ecs_container,
                )

                logger.info("[HiveCoreRunner] Collecting MCP configs for project agents...")
                mcp_config = _collect_project_mcp_configs(self.project)

                if mcp_config.get('mcpServers'):
                    mcp_install_success = _install_mcp_to_ecs_container(
                        self._runtime_workspace, mcp_config
                    )
                    if mcp_install_success:
                        logger.info(
                            f"[HiveCoreRunner] MCP configs installed: "
                            f"{list(mcp_config['mcpServers'].keys())}"
                        )
                    else:
                        logger.warning(
                            "[HiveCoreRunner] MCP installation failed, "
                            "Claude Code may not have access to MCP tools"
                        )
                else:
                    logger.info("[HiveCoreRunner] No MCP configs found for project agents")
            except Exception as e:
                logger.warning(f"[HiveCoreRunner] Failed to install MCP configs: {e}")

            logger.info("[HiveCoreRunner] ECS context and SSE context set for claude_code_edit")

        except Exception as e:
            logger.error(f"[HiveCoreRunner] Failed to start ECS workspace: {e}")
            # 不再 fallback 到本地模式，直接抛出异常
            raise RuntimeError(
                f"ECS container isolation is required but failed to start: {e}. "
                f"Please ensure ECS cluster 'hivecore-cluster' and task definition "
                f"'hivecore-sandbox' are configured correctly."
            ) from e

    async def _stop_container_workspace(self) -> None:
        """停止容器工作区并清理资源。

        注意：如果 skip_ecs_start=True，则不停止 ECS 容器，
        由 finalize_execution_task 负责停止。
        """
        # 1. 清理 Playwright MCP client
        if self._playwright_mcp:
            try:
                await self._playwright_mcp.close()
                logger.info("[HiveCoreRunner] Playwright MCP client closed")
            except Exception as e:
                logger.warning(f"[HiveCoreRunner] Error closing Playwright MCP: {e}")
            finally:
                self._playwright_mcp = None

        # Per-Tool-Call 架构：如果 ECS 由外部启动，不在这里停止
        if self.skip_ecs_start:
            logger.info("[HiveCoreRunner] Skipping ECS stop (managed by finalize_execution_task)")
            return

        # 2. 停止 ECS 容器
        if self._runtime_workspace:
            try:
                from agentscope.scripts._claude_code import (
                    clear_container_context, set_default_workspace, clear_sse_context
                )

                # 清除容器上下文
                clear_container_context()

                # 清除 SSE 上下文
                clear_sse_context()

                # 清除全局默认 workspace
                set_default_workspace(None)

                # 停止 ECS 任务
                await self._runtime_workspace.stop()

                logger.info("[HiveCoreRunner] ECS task stopped")

            except Exception as e:
                logger.warning(f"[HiveCoreRunner] Error stopping ECS workspace: {e}")
            finally:
                self._runtime_workspace = None
        else:
            # 即使没有使用容器，也清除全局默认 workspace
            try:
                from agentscope.scripts._claude_code import set_default_workspace
                set_default_workspace(None)
            except ImportError:
                pass

    def _generate_presigned_upload_urls(
        self,
        file_paths: list[str],
        s3_bucket: str,
        s3_prefix: str,
        expires_in: int = 3600,
    ) -> dict[str, dict]:
        """为文件列表生成预签名 PUT URL。

        通过预签名 URL，Agent 可以使用 curl 命令直接上传文件到 S3，
        无需在容器内配置 AWS 凭证，也不依赖 ECS exec 的稳定性。

        Args:
            file_paths: 文件路径列表（相对于 delivery 目录）
            s3_bucket: S3 桶名
            s3_prefix: S3 前缀
            expires_in: URL 有效期（秒），默认 1 小时

        Returns:
            dict: {file_path: {"url": presigned_url, "s3_key": s3_key, "content_type": content_type}}
        """
        import boto3
        import os

        s3_client = boto3.client('s3', region_name='ap-northeast-1')
        result = {}

        # Content-Type 映射
        content_type_map = {
            '.html': 'text/html; charset=utf-8',
            '.css': 'text/css; charset=utf-8',
            '.js': 'text/javascript; charset=utf-8',
            '.json': 'application/json; charset=utf-8',
            '.png': 'image/png',
            '.jpg': 'image/jpeg',
            '.jpeg': 'image/jpeg',
            '.gif': 'image/gif',
            '.svg': 'image/svg+xml',
            '.ico': 'image/x-icon',
            '.webp': 'image/webp',
            '.woff': 'font/woff',
            '.woff2': 'font/woff2',
            '.ttf': 'font/ttf',
            '.eot': 'application/vnd.ms-fontobject',
            '.md': 'text/markdown; charset=utf-8',
            '.txt': 'text/plain; charset=utf-8',
            '.xml': 'application/xml; charset=utf-8',
            '.py': 'text/x-python; charset=utf-8',
            '.ts': 'text/typescript; charset=utf-8',
            '.tsx': 'text/typescript; charset=utf-8',
            '.jsx': 'text/javascript; charset=utf-8',
        }

        for file_path in file_paths:
            ext = os.path.splitext(file_path)[1].lower()
            content_type = content_type_map.get(ext, 'application/octet-stream')

            s3_key = f"{s3_prefix}/delivery/{file_path}"

            try:
                url = s3_client.generate_presigned_url(
                    'put_object',
                    Params={
                        'Bucket': s3_bucket,
                        'Key': s3_key,
                        'ContentType': content_type,
                    },
                    ExpiresIn=expires_in,
                )

                result[file_path] = {
                    'url': url,
                    's3_key': s3_key,
                    'content_type': content_type,
                }
                logger.debug(f"[HiveCoreRunner] Generated presigned URL for {file_path}")

            except Exception as e:
                logger.warning(f"[HiveCoreRunner] Failed to generate presigned URL for {file_path}: {e}")

        logger.info(f"[HiveCoreRunner] Generated {len(result)} presigned upload URLs")
        return result

    async def _sync_workspace_files_to_artifacts(
        self,
        execution_round: ExecutionRound,
    ) -> None:
        """从 S3 列出已上传的文件并创建 artifact 记录。

        文件已由 Agent 通过预签名 URL 直接上传到 S3。
        此方法从 S3 列出已上传的文件，并创建 ExecutionArtifact 记录。

        如果预签名 URL 上传失败，则回退到从 ECS 容器同步文件。

        Args:
            execution_round: 执行轮次实例
        """
        import boto3
        import os

        try:
            await self._update_progress_async("syncing_files", "", "Syncing generated files", 92)

            # 构建 S3 路径前缀（多租户层级结构）
            tenant_id = str(execution_round.tenant_id) if execution_round.tenant_id else None
            project_id = execution_round.project_id
            s3_bucket = getattr(settings, 'AWS_STORAGE_BUCKET_NAME', 'hivecore-media')

            if tenant_id and project_id:
                s3_prefix = f"tenants/{tenant_id}/projects/{project_id}/executions/{execution_round.id}/delivery"
            elif tenant_id:
                s3_prefix = f"tenants/{tenant_id}/executions/{execution_round.id}/delivery"
            else:
                s3_prefix = f"artifacts/{execution_round.id}/delivery"

            # 优先使用预签名 URL 上传记录的文件
            uploaded_files = {}
            if self._execution_loop and hasattr(self._execution_loop, '_uploaded_delivery_files'):
                uploaded_files = self._execution_loop._uploaded_delivery_files or {}
                logger.info(f"[HiveCoreRunner] Found {len(uploaded_files)} files uploaded via presigned URLs")

            # 如果没有预签名 URL 上传的记录，从 S3 列出文件
            if not uploaded_files:
                logger.info(f"[HiveCoreRunner] No presigned URL uploads recorded, listing S3: {s3_prefix}")

                try:
                    s3_client = boto3.client('s3', region_name='ap-northeast-1')

                    response = s3_client.list_objects_v2(
                        Bucket=s3_bucket,
                        Prefix=s3_prefix,
                        MaxKeys=100,
                    )

                    if 'Contents' in response:
                        for obj in response['Contents']:
                            s3_key = obj['Key']
                            # 从 s3_key 提取相对文件路径
                            file_path = s3_key.replace(f"{s3_prefix}/", "")
                            if (
                                file_path
                                and not file_path.startswith('.git')
                                and not file_path.startswith('node_modules/')
                                and '/node_modules/' not in file_path
                                and '/__pycache__/' not in file_path
                                and not file_path.endswith('.pyc')
                            ):
                                uploaded_files[f"delivery/{file_path}"] = s3_key

                        logger.info(f"[HiveCoreRunner] Found {len(uploaded_files)} files in S3")
                    else:
                        logger.info(f"[HiveCoreRunner] No files found in S3 prefix: {s3_prefix}")

                except Exception as s3_err:
                    logger.warning(f"[HiveCoreRunner] Failed to list S3 files: {s3_err}")

            # 如果仍然没有文件，尝试从 ECS 容器同步（回退方案）
            if not uploaded_files and self._runtime_workspace:
                logger.info("[HiveCoreRunner] No S3 files found, falling back to ECS sync...")

                all_files = await self._runtime_workspace.list_files_async(max_files=100)
                delivery_files = [
                    f for f in all_files
                    if f.startswith("delivery/")
                    and not f.startswith("delivery/.git")
                    and "/node_modules/" not in f
                    and "/__pycache__/" not in f
                    and not f.endswith(".pyc")
                ]

                if delivery_files:
                    # 构建不含 /delivery 后缀的 S3 prefix
                    base_prefix = s3_prefix.replace("/delivery", "")

                    new_uploaded = await self._runtime_workspace.sync_files_to_s3_async(
                        files=delivery_files,
                        s3_bucket=s3_bucket,
                        s3_prefix=base_prefix,
                        max_files=50,
                    )
                    uploaded_files = new_uploaded
                    logger.info(f"[HiveCoreRunner] Fallback sync uploaded {len(new_uploaded)} files")

            if not uploaded_files:
                logger.warning("[HiveCoreRunner] No files to create artifacts for")
                return

            logger.info(f"[HiveCoreRunner] Creating artifacts for {len(uploaded_files)} files")

            # 为上传的文件创建 ExecutionArtifact 记录
            from execution.models import ExecutionArtifact

            # 语言映射
            lang_map = {
                '.py': ('python', 'text/x-python'),
                '.js': ('javascript', 'text/javascript'),
                '.ts': ('typescript', 'text/typescript'),
                '.tsx': ('typescript', 'text/typescript-jsx'),
                '.jsx': ('javascript', 'text/javascript-jsx'),
                '.json': ('json', 'application/json'),
                '.yaml': ('yaml', 'text/yaml'),
                '.yml': ('yaml', 'text/yaml'),
                '.md': ('markdown', 'text/markdown'),
                '.html': ('html', 'text/html'),
                '.css': ('css', 'text/css'),
                '.sql': ('sql', 'text/x-sql'),
            }

            for file_path, s3_key in uploaded_files.items():
                # 移除 delivery/ 前缀
                clean_path = file_path
                if file_path.startswith("delivery/"):
                    clean_path = file_path[len("delivery/"):]

                # 确定 artifact 类型和语言
                ext = os.path.splitext(clean_path)[1].lower()
                artifact_type = 'code'
                language = ''

                if ext in lang_map:
                    language, _ = lang_map[ext]

                try:
                    # 使用 sync_to_async 包装 ORM 操作
                    def _create_artifact():
                        # 注意：文件内容直接存在 S3，不存在数据库
                        artifact, created = ExecutionArtifact.objects.update_or_create(
                            execution_round=execution_round,
                            file_path=clean_path,
                            defaults={
                                'tenant': execution_round.tenant,
                                'artifact_type': artifact_type,
                                'file_name': os.path.basename(clean_path),
                                'language': language,
                                'content': '',  # 内容在 S3
                                'content_hash': '',  # 可以后续计算
                                'size_bytes': 0,  # 可以从 S3 获取
                                's3_key': s3_key,
                            }
                        )

                        # 同时创建/更新 File 记录
                        from api.models import File
                        file_type_map = {
                            'code': File.FileType.CODE,
                            'config': File.FileType.OTHER,
                            'document': File.FileType.DOCUMENT,
                            'test': File.FileType.CODE,
                            'style': File.FileType.CODE,
                            'asset': File.FileType.OTHER,
                            'other': File.FileType.OTHER,
                        }
                        File.objects.update_or_create(
                            project=execution_round.project,
                            name=os.path.basename(clean_path),
                            defaults={
                                'file_type': file_type_map.get(artifact_type, File.FileType.OTHER),
                                'size': 0,
                                'description': f'Generated from execution round {execution_round.id}',
                            }
                        )
                        return artifact, created

                    artifact, created = await sync_to_async(_create_artifact, thread_sensitive=True)()

                    logger.info(
                        f"[HiveCoreRunner] Artifact {'created' if created else 'updated'}: "
                        f"{clean_path} -> s3://{s3_bucket}/{s3_key}"
                    )

                except Exception as e:
                    logger.warning(f"[HiveCoreRunner] Failed to save artifact {clean_path}: {e}")

            await self._update_progress_async("syncing_files", "", "Files synced successfully", 95)
            logger.info(f"[HiveCoreRunner] Created {len(uploaded_files)} artifact records")

        except Exception as e:
            logger.exception(f"[HiveCoreRunner] Error syncing workspace files: {e}")

    async def _update_progress_async(
        self,
        phase: str,
        agent: str = "",
        task: str = "",
        percent: int = 0,
    ) -> None:
        """更新执行进度 (异步版本)。

        Args:
            phase: 执行阶段
            agent: 当前 Agent
            task: 当前任务
            percent: 进度百分比
        """
        if self._progress_callback:
            try:
                await self._progress_callback(phase, agent, task, percent)
                logger.info(f"[Progress] Updated: phase={phase}, agent={agent}, task={task}, percent={percent}")
            except Exception as e:
                logger.warning(f"Progress callback failed: {e}")
                import traceback
                logger.warning(f"Progress callback traceback: {traceback.format_exc()}")

    def _update_progress(
        self,
        phase: str,
        agent: str = "",
        task: str = "",
        percent: int = 0,
    ) -> None:
        """更新执行进度 (同步包装版本，用于非 async 上下文)。

        Args:
            phase: 执行阶段
            agent: 当前 Agent
            task: 当前任务
            percent: 进度百分比
        """
        if self._progress_callback:
            try:
                import asyncio
                from asgiref.sync import async_to_sync
                try:
                    loop = asyncio.get_running_loop()
                    # 在运行的 async 上下文中，创建任务并尝试在后台执行
                    # 注意: 这里需要确保任务被执行，而不仅仅是创建
                    task_obj = asyncio.ensure_future(self._progress_callback(phase, agent, task, percent))
                    # 添加错误处理回调
                    def _on_done(fut):
                        if fut.exception():
                            logger.warning(f"Progress callback async error: {fut.exception()}")
                        else:
                            logger.info(f"[Progress] Updated (async): phase={phase}, agent={agent}, task={task[:50]}..., percent={percent}")
                    task_obj.add_done_callback(_on_done)
                except RuntimeError:
                    # 没有运行的事件循环，使用 async_to_sync 包装
                    async def _run_callback():
                        await self._progress_callback(phase, agent, task, percent)
                    async_to_sync(_run_callback)()
                    logger.info(f"[Progress] Updated (sync): phase={phase}, agent={agent}, task={task[:50]}..., percent={percent}")
            except Exception as e:
                # 进度更新失败不影响执行流程，只记录日志
                logger.warning(f"Progress callback failed: {e}")
                import traceback
                logger.warning(f"Progress callback traceback: {traceback.format_exc()}")

    def _update_team_member_status(
        self,
        agent_id: str,
        agent_name: str,
        event_type: str,
    ) -> None:
        """更新 TeamMember 状态。

        根据 agent 事件类型更新对应 TeamMember 的状态到数据库。
        使用后台线程执行数据库操作，避免在 async 上下文中阻塞。

        Args:
            agent_id: Agent ID（如 metaso_xxx）
            agent_name: Agent 名称
            event_type: 事件类型 (agent_started, agent_completed, agent_error)
        """
        import threading

        project_id = self.project.id

        def _do_update():
            """在后台线程中执行数据库操作。"""
            try:
                from api.models import TeamMember
                from django.db import connection

                # 映射事件类型到 TeamMember 状态
                status_map = {
                    'agent_started': 'Working',
                    'agent_completed': 'Complete',
                    'agent_error': 'Error',
                }

                new_status = status_map.get(event_type)
                if not new_status:
                    return

                # 确保数据库连接
                connection.ensure_connection()

                # 尝试通过 agent_no 匹配（agent_id 通常是 metaso_xxx 格式）
                # 或通过 agent name 匹配
                team_members = TeamMember.objects.filter(
                    project_id=project_id
                ).select_related('agent')

                updated = False
                for tm in team_members:
                    # 匹配方式1: agent_no 包含 agent_id
                    # 匹配方式2: agent name 匹配
                    # 匹配方式3: role 匹配 agent_name
                    if (tm.agent and (
                        tm.agent.agent_no == agent_id or
                        agent_id in (tm.agent.agent_no or '') or
                        tm.agent.name == agent_name or
                        tm.role == agent_name
                    )):
                        tm.status = new_status
                        tm.save(update_fields=['status'])
                        updated = True
                        logger.info(
                            f"[TeamMember] Updated status: project={project_id}, "
                            f"agent={tm.agent.name if tm.agent else 'N/A'}, "
                            f"status={new_status}"
                        )
                        break

                if not updated:
                    logger.debug(
                        f"[TeamMember] No matching member found for agent_id={agent_id}, "
                        f"agent_name={agent_name}"
                    )

            except Exception as e:
                logger.warning(f"[TeamMember] Failed to update status: {e}")

        # 在后台线程中执行，避免阻塞 async 上下文
        thread = threading.Thread(target=_do_update, daemon=True)
        thread.start()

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

    async def _initialize_hivecore_components(self, llm: Any) -> None:
        """初始化 HiveCore 核心组件。

        Args:
            llm: LLM 模型实例

        初始化的组件:
        - ObservabilityHub + WebhookExporter: 可观测性数据推送
        - SystemRegistry: 用户和 AA 绑定管理
        - ProjectPool: 项目上下文管理
        - MemoryPool: 内存池
        - ResourceLibrary: 资源库
        - AssistantOrchestrator: Agent 编排器
        - TaskGraphBuilder: 任务图构建器
        - KPITracker: KPI 追踪器
        - ExecutionLoop: 执行循环

        来源:
        - ObservabilityHub: agentscope/src/agentscope/observability/_hub.py:18-44
        - WebhookExporter: agentscope/src/agentscope/observability/_webhook.py:16-58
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
        # spawn_modular_agent 不再使用（禁止动态创建 Agent）

        await self._update_progress_async("initializing_components", "", "Initializing HiveCore components", 20)

        # DEBUG: Print to verify code execution
        print(f"[HiveCoreRunner] _initialize_hivecore_components called for project {self.project.id}")

        # 0. 启用 AgentScope tracing（用于收集 token 使用情况）
        try:
            from agentscope import _config
            _config.trace_enabled = True
            _config.current_project_id = str(self.project.id)
            logger.info(
                f"[HiveCoreRunner] Tracing enabled: trace_enabled=True, "
                f"project_id={_config.current_project_id}"
            )
            print(f"[HiveCoreRunner] Tracing enabled: project_id={_config.current_project_id}")
        except Exception as e:
            logger.warning(f"[HiveCoreRunner] Failed to enable tracing: {e}")
            print(f"[HiveCoreRunner] Failed to enable tracing: {e}")

        # 1. 初始化 ObservabilityHub + WebhookExporter + UsageCollector
        # 将 HiveCore 的可观测性数据推送到 Django Backend
        self._usage_collector = None  # 初始化为 None
        try:
            from agentscope.observability import ObservabilityHub, WebhookExporter, UsageCollector

            backend_url = getattr(settings, 'INTERNAL_API_URL', 'http://localhost:8000')
            observability_api_url = f"{backend_url}/api/v1/observability"

            # 使用传入的 api_key (避免在 async 上下文中访问 Django ORM)
            api_key = self.api_key
            if not api_key and self.tenant_id:
                try:
                    # 注意: sync_to_async 已在模块顶部导入，此处不再重复导入
                    # 避免创建局部变量遮蔽模块级导入
                    from tenants.models import Tenant

                    get_tenant = sync_to_async(
                        lambda: Tenant.objects.filter(id=self.tenant_id).first(),
                        thread_sensitive=True,
                    )
                    tenant = await get_tenant()
                    if tenant and tenant.api_key:
                        api_key = tenant.api_key
                        self.api_key = api_key
                except Exception as exception:
                    logger.warning(
                        "[HiveCoreRunner] Failed to load tenant API key: %s",
                        exception,
                    )

            print(f"[HiveCoreRunner] Initializing WebhookExporter: url={observability_api_url}, has_key={bool(api_key)}")

            exporter = WebhookExporter(
                api_url=observability_api_url,
                api_key=api_key,
                timeout=10.0,
                async_mode=True,  # 异步推送，不阻塞执行
                extra_headers={
                    "X-Execution-Round": str(self.execution_round_id),
                    "X-Tenant-Id": str(self.tenant_id) if self.tenant_id else "",
                },
            )

            hub = ObservabilityHub()
            hub.set_webhook(exporter)
            self._observability_hub = hub

            # 初始化 UsageCollector 用于收集 LLM token 使用
            self._usage_collector = UsageCollector(hub=hub)

            logger.info(
                f"[HiveCoreRunner] WebhookExporter configured: "
                f"api_url={observability_api_url}, "
                f"has_api_key={bool(api_key)}"
            )
            print(f"[HiveCoreRunner] WebhookExporter + UsageCollector configured successfully!")
        except Exception as e:
            import traceback
            logger.warning(
                f"[HiveCoreRunner] Failed to configure WebhookExporter: {e}\n"
                f"Traceback: {traceback.format_exc()}"
            )
            print(f"[HiveCoreRunner] WebhookExporter FAILED: {e}")
            print(f"Traceback: {traceback.format_exc()}")

        # 0. 初始化 Agent 注册表 (在使用 AssistantOrchestrator 之前)
        from execution.services.agent_registry import AgentRegistryService
        init_result = AgentRegistryService.initialize_registry()
        logger.info(
            f"[HiveCoreRunner] Registry initialized: "
            f"path={init_result['registry_path']}, "
            f"domains={init_result['core_domains_registered']}, "
            f"agents={init_result['builtin_agents_registered']}"
        )

        # 获取注册表路径供后续使用
        registry_path = AgentRegistryService.get_registry_for_orchestrator()

        # 1. SystemRegistry
        self._system_registry = SystemRegistry()

        # 2. ProjectPool
        self._project_pool = ProjectPool()

        # 3. MemoryPool
        self._memory_pool = MemoryPool()

        # 4. ResourceLibrary
        self._resource_library = ResourceLibrary()

        # 5. AssistantOrchestrator
        # spawn_factory=None: 禁止动态创建 Agent，所有任务只分配给 TeamMember
        self._orchestrator = AssistantOrchestrator(
            system_registry=self._system_registry,
            spawn_factory=None,
            enable_multi_agent=True,
            model_config_name=getattr(settings, 'HIVECORE_MODEL_CONFIG', None),
        )
        logger.info("[HiveCoreRunner] spawn_factory disabled, tasks assigned to TeamMembers only")

        # 从 registry 加载已注册的 agents (传递正确的路径)
        loaded_count = self._orchestrator.load_from_registry(registry_path=registry_path)
        logger.info(f"[HiveCoreRunner] Loaded {loaded_count} agents from registry")

        # 设置 workspace_dir 到 orchestrator，用于动态生成的 agent
        self._orchestrator.workspace_dir = str(self.workspace_dir)
        logger.info(f"[HiveCoreRunner] Set orchestrator.workspace_dir = {self.workspace_dir}")

        # 设置 _workspace 属性，启用 CollaborativeExecutor 的 Git Worktree 支持
        # 这使得多 Agent 并行执行时可以使用独立的 worktree 目录
        if self._runtime_workspace:
            self._orchestrator._workspace = self._runtime_workspace
            logger.info(
                f"[HiveCoreRunner] Set orchestrator._workspace for multi-agent collaboration "
                f"(container_id={getattr(self._runtime_workspace, 'container_id', None)})"
            )

        # P1: 同步 Backend Agent 到 HiveCore
        # 注意: 由于使用 assign_requirements_to_team_members 直接分配，
        # 全局 Agent 不再参与选择，此同步仅用于保持兼容性
        if self._agent_sync_enabled:
            await self._update_progress_async("syncing_agents", "", "Syncing Backend agents to HiveCore", 22)
            sync_result = await sync_to_async(AgentSyncService.sync_all_agents)(self._orchestrator)
            logger.info(
                f"[HiveCoreRunner] Synced {sync_result['synced_count']}/{sync_result['total_count']} "
                f"Backend agents to HiveCore (not used for selection)"
            )

        # P2: 同步项目团队 Agent（包括 Metaso Agent 的知识库构建）
        # 主要用途: 构建 Metaso Agent 的知识库
        # Agent 选择现在通过 assign_requirements_to_team_members 直接从 TeamMember 分配
        has_team_members = await sync_to_async(
            lambda: self.project.team_members.exists(),
            thread_sensitive=True
        )()
        if has_team_members:
            await self._update_progress_async("syncing_team", "", "Building knowledge bases for team agents", 24)
            team_sync_result = await sync_to_async(
                AgentSyncService.sync_project_team_agents
            )(self.project, self._orchestrator, build_knowledge_bases=True)
            logger.info(
                f"[HiveCoreRunner] Team knowledge bases built: "
                f"{team_sync_result['metaso_count']} metaso, "
                f"{team_sync_result['knowledge_built_count']} KB built"
            )

        # 6. TaskGraphBuilder
        self._task_graph_builder = TaskGraphBuilder(
            fallback_agent_id="developer",
            use_type_routing=True,
        )

        # 7. KPITracker
        self._kpi_tracker = KPITracker(target_reduction=0.9)

        # 8. AcceptanceAgent (完整集成)
        # 8.1 创建 Playwright MCP client 用于浏览器测试
        playwright_mcp = None
        if self.enable_acceptance:
            try:
                import os
                from agentscope.mcp import StdIOStatefulClient

                # Celery worker 使用 LoggingProxy 代理 stdout/stderr，
                # 它没有 fileno() 方法，会导致 MCP stdio client 初始化失败。
                # 通过传入 /dev/null 作为 errlog 来绕过这个问题。
                devnull = open(os.devnull, 'w')
                try:
                    playwright_mcp = StdIOStatefulClient(
                        name="playwright",
                        command="npx",
                        args=["@playwright/mcp@latest"],
                        env={**os.environ, "PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD": "0"},
                        errlog=devnull,  # 避免 LoggingProxy 的 fileno 问题
                    )
                    await playwright_mcp.connect()
                    self._playwright_mcp = playwright_mcp  # 保存引用以便后续清理
                    self._devnull = devnull  # 保存 devnull 以便后续清理
                    logger.info("[HiveCoreRunner] Playwright MCP client connected")
                except Exception:
                    devnull.close()
                    raise
            except Exception as e:
                logger.warning(f"[HiveCoreRunner] Failed to initialize Playwright MCP: {e}")
                # 如果 Playwright MCP 创建失败，记录警告但继续执行
                # AcceptanceAgent 会在验证时检测到 playwright_mcp 为 None 并报告错误

        # 8.2 创建 AcceptanceAgent
        acceptance_agent = None
        if self.enable_acceptance:
            try:
                acceptance_agent = AcceptanceAgentAdapter.initialize_agent(
                    model=llm,
                    project_id=str(self.project.id),
                    runtime_workspace=self._runtime_workspace,  # 传递 ECS runtime_workspace
                    playwright_mcp=playwright_mcp,  # 传递 Playwright MCP client
                )
                logger.info("[HiveCoreRunner] AcceptanceAgent initialized (P1 enhanced)")
            except Exception as e:
                logger.warning(f"[HiveCoreRunner] Failed to initialize AcceptanceAgent: {e}")

        # 9. 创建 agent 执行事件回调（用于 SSE 进度更新 + TeamMember 状态更新）
        def _create_agent_event_callback():
            """创建 agent 执行事件回调函数。

            这个回调会在每个 agent 执行前后被调用，
            用于发布 agent_started/agent_completed/agent_error 事件到 Redis SSE，
            并同步更新 TeamMember 的状态到数据库。
            """
            def callback(agent_id: str, event_type: str, node_id: str, message: str):
                """发布 agent 执行事件到 Redis 并更新 TeamMember 状态。

                Args:
                    agent_id: Agent ID
                    event_type: 事件类型 (agent_started, agent_completed, agent_error)
                    node_id: 任务节点 ID
                    message: 任务描述或输出内容
                """
                try:
                    from observability.pubsub import publish_agent_event

                    # 获取 agent 名称
                    agent_name = agent_id
                    if self._system_registry:
                        try:
                            agent_info = self._system_registry.get(agent_id)
                            if agent_info:
                                agent_name = getattr(agent_info, 'name', agent_id)
                        except Exception:
                            pass

                    # 在 agent 完成时，从数据库查询统计并更新 ExecutionRound
                    tokens_used = 0
                    if event_type == "agent_completed":
                        try:
                            from observability.models import UsageRecord
                            from execution.models import ExecutionRound
                            from decimal import Decimal
                            from django.db.models import Sum, Count

                            project_id = str(self.project.id)
                            # 直接从数据库聚合查询 (WebhookExporter 已异步写入)
                            stats = UsageRecord.objects.filter(project_id=project_id).aggregate(
                                total_tokens=Sum('total_tokens'),
                                total_cost=Sum('cost_usd'),
                                total_calls=Count('id'),
                            )
                            total_tokens = stats['total_tokens'] or 0
                            total_cost = stats['total_cost'] or 0
                            total_llm_calls = stats['total_calls'] or 0

                            # 更新 ExecutionRound 数据库
                            ExecutionRound.objects.filter(id=self.execution_round_id).update(
                                total_tokens=total_tokens,
                                total_cost_usd=Decimal(str(total_cost)),
                                total_llm_calls=total_llm_calls,
                            )
                            tokens_used = total_tokens
                            logger.debug(f"[AgentCallback] Updated stats from DB: tokens={total_tokens}, cost={total_cost}, calls={total_llm_calls}")
                        except Exception as stats_error:
                            logger.debug(f"[AgentCallback] Failed to update stats: {stats_error}")

                    # 解析稳定 agent_no（用于前端事件匹配）
                    stable_agent_no = agent_id
                    try:
                        from execution.models import ExecutionRound as ER
                        er = ER.objects.get(id=self.execution_round_id)
                        tgs = er.task_graph_state
                        if tgs:
                            stable_agent_no = get_node_agent_no(tgs, node_id) or agent_id
                    except Exception:
                        pass

                    # 发布事件到 Redis SSE
                    publish_agent_event(
                        execution_round_id=self.execution_round_id,
                        tenant_id=self.tenant_id or "",
                        event_type=event_type,  # type: ignore
                        agent_name=agent_name,
                        agent_id=stable_agent_no,
                        task=message[:200],  # 限制长度
                        output=message if event_type == "agent_completed" else "",
                        error=message if event_type == "agent_error" else "",
                        tokens_used=tokens_used,
                    )

                    # 同步更新 TeamMember 状态到数据库
                    self._update_team_member_status(agent_id, agent_name, event_type)

                except Exception as e:
                    logger.debug(f"[AgentCallback] Failed to publish event: {e}")

            return callback

        # 9.1 创建协作消息回调（用于 SSE 推送协作事件）
        def _create_collaboration_callback():
            """创建协作消息回调函数。"""
            def callback(msg):
                try:
                    from observability.pubsub import publish_collaboration_event
                    publish_collaboration_event(
                        execution_round_id=self.execution_round_id,
                        tenant_id=self.tenant_id or "",
                        sender_agent_id=msg.sender_id,
                        sender_role=msg.sender_role,
                        msg_type=msg.msg_type.value,
                        content=msg.content,
                        target_role=msg.target_role,
                        target_agent_id=msg.target_agent_id,
                        artifact_key=msg.artifact_key,
                    )
                except Exception as e:
                    logger.debug(f"[CollabCallback] Error: {e}")
            return callback

        # 10. ExecutionLoop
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
            enable_task_validation=True,  # 启用任务级验证和 cherry-pick 到 delivery
            on_agent_execute=_create_agent_event_callback(),  # 添加 agent 执行事件回调
            on_collaboration_message=_create_collaboration_callback(),  # 添加协作消息回调
            # SSE context for publishing task board events to frontend
            sse_execution_round_id=self.execution_round_id,
            sse_tenant_id=self.tenant_id,
        )
        self._execution_loop._project_id = str(self.project.id)
        self._execution_loop._observability_hub = getattr(self, "_observability_hub", None)

        # === Set S3 config for immediate delivery sync after cherry-pick ===
        # This allows ExecutionLoop to sync delivery files to S3 right after validation passes
        s3_bucket = getattr(settings, 'AWS_STORAGE_BUCKET_NAME', 'hivecore-media')
        tenant_id = self.tenant_id
        project_id = self.project.id if self.project else None
        execution_round_id = self.execution_round_id

        if tenant_id and project_id:
            s3_prefix = f"tenants/{tenant_id}/projects/{project_id}/executions/{execution_round_id}"
        elif tenant_id:
            s3_prefix = f"tenants/{tenant_id}/executions/{execution_round_id}"
        else:
            s3_prefix = f"artifacts/{execution_round_id}"

        self._execution_loop._s3_bucket = s3_bucket
        self._execution_loop._s3_prefix = s3_prefix
        self._execution_loop._presigned_url_generator = self._generate_presigned_upload_urls
        logger.info(f"[HiveCoreRunner] S3 sync config: bucket={s3_bucket}, prefix={s3_prefix}")

        # 设置 LLM 到 orchestrator 的 team_selector
        self._orchestrator.set_team_selector_model(llm)

        logger.info("[HiveCoreRunner] All HiveCore components initialized (P1 enhanced)")

    async def run(self) -> dict[str, Any]:
        """执行 HiveCore 任务。

        Returns:
            Backend 兼容的结果字典，包含:
            - status: 'completed' �� 'failed'
            - summary: 执行摘要
            - total_tokens: 总 token 数
            - total_cost: 总成本
            - total_llm_calls: LLM 调用次数
            - deliverables: 交付物字典
            - rounds: 轮次结果列表
        """
        # DEBUG: Verify code is loaded
        import sys
        import os
        print(f"[HiveCoreRunner.run] ENTRY POINT - project={self.project.id}, python_version={sys.version_info.major}.{sys.version_info.minor}")
        print(f"[HiveCoreRunner.run] File location: {__file__}")
        print(f"[HiveCoreRunner.run] PWD: {os.getcwd()}")
        logger.info(f"[HiveCoreRunner.run] Starting execution for project {self.project.id}")

        await self._update_progress_async("starting", "", "Starting HiveCore execution", 10)

        # 启动容器工作区（用于隔离文件操作）
        await self._start_container_workspace()

        try:
            # 1. 初始化 LLM
            llm = self._initialize_llm()

            # 2. 初始化 HiveCore 组件
            await self._initialize_hivecore_components(llm)

            # 3. 构建 IntentRequest 和 AcceptanceCriteria
            await self._update_progress_async("building_intent", "", "Analyzing requirements", 25)

            # ⭐ 使用 from_project 从数据库读取结构化需求
            # 这样每个需求会创建独立的 TaskNode，分配不同的 Agent
            # 使用 sync_to_async 包装同步 ORM 操作
            from asgiref.sync import sync_to_async

            _project_ref = self.project  # capture for lambda
            build_intent = sync_to_async(
                lambda: IntentRequestAdapter.from_project(
                    project=_project_ref,
                    user_id=f"tenant-{self.tenant_id}" if self.tenant_id else f"user-{_project_ref.id}",
                    artifact_type=getattr(_project_ref, 'artifact_type', '') or None,
                ),
                thread_sensitive=True,
            )
            intent = await build_intent()

            # 记录创建的需求数量
            logger.info(
                f"[HiveCoreRunner] Created IntentRequest with {len(intent.requirements)} requirements: "
                f"{list(intent.requirements.keys())}"
            )

            acceptance = AcceptanceCriteriaAdapter.build_from_project(self.project)

            logger.info(
                f"[HiveCoreRunner] Intent created: user={intent.user_id}, "
                f"project={intent.project_id}"
            )

            # 4. 同步 ProjectMemory
            # NOTE: 在 ECS 模式下不传入 workspace_dir，因为：
            # - self.workspace_dir 指向 ECS 容器内路径 (/workspace)
            # - 但 ProjectMemory 在 Celery Worker (服务器) 上执行
            # - 服务器上没有这个路径，会导致 PermissionError
            # 因此在 ECS 模式下只使用内存存储，不持久化到磁盘
            await self._update_progress_async("syncing_memory", "", "Syncing project memory", 30)
            project_memory = ProjectMemoryAdapter.from_project(
                self.project,
                workspace_dir=None,  # ECS 模式下不使用本地持久化
            )
            # 设置到 execution loop
            self._execution_loop._project_memories[str(self.project.id)] = project_memory

            # 5. 执行任务
            await self._update_progress_async("executing", "", "Running agents", 40)

            # 使用 async 版本避免事件循环冲突
            report = await self._execution_loop.run_cycle_async(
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
            await self._update_progress_async("finalizing", "", "Processing results", 90)

            # 获取 ExecutionRound 实例 - 使用 sync_to_async 包装
            # 使用 select_related 预加载 project，避免后续懒加载触发同步 ORM 错误
            from asgiref.sync import sync_to_async
            get_round = sync_to_async(
                lambda: ExecutionRound.objects.select_related('project').get(id=self.execution_round_id),
                thread_sensitive=True
            )
            execution_round = await get_round()

            # 转换为 Backend 格式
            result = ExecutionReportAdapter.to_dict(report, execution_round)

            # 更新 ExecutionRound
            # 使用 sync_to_async 包装 ORM 操作
            from execution.models import ExecutionRound as ER

            # 更新统计信息
            if hasattr(report.kpi, "token_cost_snapshot"):
                snapshot = report.kpi.token_cost_snapshot
                execution_round.total_tokens = getattr(snapshot, "total_tokens", 0)
                from decimal import Decimal
                execution_round.total_cost_usd = Decimal(str(getattr(snapshot, "total_cost_usd", 0.0)))

            if hasattr(report.kpi, "total_llm_calls"):
                execution_round.total_llm_calls = report.kpi.total_llm_calls

            # 更新状态 - 使用 sync_to_async 包装
            if report.accepted:
                execution_round.status = "completed"
                execution_round.summary = "Execution completed successfully"
            else:
                execution_round.status = "failed"
                execution_round.error_message = "Execution failed acceptance criteria"

            # 更新 summary 和 acceptance_map
            logger.info(f"[HiveCoreRunner] report.acceptance_result = {report.acceptance_result}")
            if report.acceptance_result:
                logger.info(f"[HiveCoreRunner] Saving acceptance_map: score={report.acceptance_result.score}, passed={report.acceptance_result.passed}")
                execution_round.summary = report.acceptance_result.summary or execution_round.summary
                execution_round.acceptance_map = report.acceptance_result.to_dict()
            else:
                logger.warning("[HiveCoreRunner] acceptance_result is None, not saving acceptance_map")

            # ============ 保存 parsed_spec 和需求统计 ============
            # 从 intent 对象构建 parsed_spec，使前端可以显示需求列表和状态
            def _build_parsed_spec_sync() -> dict:
                """同步构建 parsed_spec。"""
                requirements_list = []
                # 从数据库获取原始需求（包含交付标准）
                db_requirements = []
                if self.project.main_conversation:
                    db_requirements = list(
                        self.project.main_conversation.requirements.prefetch_related(
                            "delivery_standards"
                        ).order_by("created_at")
                    )

                for i, db_req in enumerate(db_requirements, 1):
                    req_id = f"req-{i:03d}"
                    # 获取交付标准
                    acceptance_criteria = [
                        ds.content
                        for ds in db_req.delivery_standards.order_by("order")
                    ]
                    requirements_list.append({
                        "id": req_id,
                        "content": db_req.content,
                        "acceptance_criteria": acceptance_criteria,
                    })

                return {"requirements": requirements_list}

            build_spec = sync_to_async(_build_parsed_spec_sync, thread_sensitive=True)
            parsed_spec = await build_spec()
            execution_round.parsed_spec = parsed_spec
            logger.info(f"[HiveCoreRunner] Saved parsed_spec with {len(parsed_spec.get('requirements', []))} requirements")

            # 更新需求统计字段
            total_reqs = len(parsed_spec.get("requirements", []))
            execution_round.total_requirements = total_reqs

            # 从 acceptance_map 计算通过/失败数量
            if execution_round.acceptance_map:
                acc_map = execution_round.acceptance_map
                # acceptance_map 可能是整体结果或按需求分组
                # 尝试按需求 ID 分组的格式
                passed_count = 0
                failed_count = 0
                for req in parsed_spec.get("requirements", []):
                    req_id = req.get("id")
                    if req_id and req_id in acc_map:
                        if acc_map[req_id].get("is_passed"):
                            passed_count += 1
                        else:
                            failed_count += 1
                    elif "passed" in acc_map:
                        # 整体结果格式，按比例估算
                        pass_rate = acc_map.get("score", 0)
                        passed_count = int(total_reqs * pass_rate)
                        failed_count = total_reqs - passed_count
                        break

                execution_round.passed_requirements = passed_count
                execution_round.failed_requirements = failed_count
            else:
                # 没有验收结果时，根据整体状态设置
                if report.accepted:
                    execution_round.passed_requirements = total_reqs
                    execution_round.failed_requirements = 0
                else:
                    execution_round.passed_requirements = 0
                    execution_round.failed_requirements = total_reqs

            logger.info(
                f"[HiveCoreRunner] Requirements stats: total={execution_round.total_requirements}, "
                f"passed={execution_round.passed_requirements}, failed={execution_round.failed_requirements}"
            )

            # 设置完成时间
            from django.utils import timezone
            execution_round.completed_at = timezone.now()

            # 保存到数据库
            save_round = sync_to_async(lambda r: r.save(), thread_sensitive=True)
            await save_round(execution_round)

            # ============ 发送轮次完成事件 ============
            # 通知前端该轮次的验收结果（不包含 acceptance_map，只有统计数据）
            try:
                from observability.pubsub import publish_round_completed
                tenant_id = str(execution_round.tenant_id) if execution_round.tenant_id else ''
                if tenant_id:
                    publish_round_completed(
                        execution_round_id=str(execution_round.id),
                        tenant_id=tenant_id,
                        round_number=execution_round.round_number,
                        status=execution_round.status,
                        total_requirements=execution_round.total_requirements,
                        passed_requirements=execution_round.passed_requirements,
                        failed_requirements=execution_round.failed_requirements,
                        summary=execution_round.summary or '',
                    )
                    logger.info(
                        f"[HiveCoreRunner] Published round_completed event: round={execution_round.round_number}, "
                        f"passed={execution_round.passed_requirements}/{execution_round.total_requirements}"
                    )
            except Exception as e:
                logger.warning(f"[HiveCoreRunner] Failed to publish round_completed event: {e}")

            # ============ 保存执行数据快照到项目 ============
            # 在执行完成时，将执行数据保存到项目的 execution_snapshot 字段
            # 这样交付页面可以直接从项目数据中获取执行信息
            if report.accepted:
                await save_execution_snapshot_to_project(execution_round, report)

            # 同步 memory 回 project - 暂时跳过 (sync_to_project 是 pass 函数)
            # sync_memory = sync_to_async(ProjectMemoryAdapter.sync_to_project, thread_sensitive=True)
            # await sync_memory(project_memory, self.project)

            # ============ 同步工作区文件到数据库 ============
            # 在容器停止之前，从 ECS 容器中提取生成的文件并保存为 artifacts
            # 注意：无论是否通过验收（accepted），都应该同步文件，让用户可以查看生成的内容
            if self._runtime_workspace:
                await self._sync_workspace_files_to_artifacts(execution_round)

            await self._update_progress_async("completed", "", "", 100)

            return result

        except Exception as e:
            logger.exception(f"[HiveCoreRunner] Execution failed: {e}")
            await self._update_progress_async("failed", "", str(e), 0)
            raise
        finally:
            # 确保容器被停止（无论成功或失败）
            await self._stop_container_workspace()


async def run_hivecore_for_api(
    execution_round_id: str,
    project_id: str,
    requirement: str,
    tenant_id: str | None = None,
    api_key: str | None = None,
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
        api_key: 租户 API Key (用于 WebhookExporter)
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

            # 使用 sync_to_async 包装模型方法调用（这些方法内部有 .save()）
            update_phase_async = sync_to_async(progress.update_phase, thread_sensitive=True)
            await update_phase_async(phase, agent, task)

            if percent > 0:
                update_progress_async = sync_to_async(progress.update_progress, thread_sensitive=True)
                await update_progress_async(percent)

            # 推送 SSE 事件
            get_round = sync_to_async(
                lambda: ExecutionRound.objects.select_related('tenant').get(id=execution_round_id),
                thread_sensitive=True
            )
            execution_round = await get_round()
            if execution_round.tenant:
                # Query real-time stats from UsageRecord table
                total_tokens = 0
                total_cost_usd = 0.0
                total_llm_calls = 0
                try:
                    from observability.models import UsageRecord
                    from django.db.models import Sum, Count
                    get_stats = sync_to_async(
                        lambda: UsageRecord.objects.filter(project_id=str(project.id)).aggregate(
                            total_tokens=Sum('total_tokens'),
                            total_cost=Sum('cost_usd'),
                            total_calls=Count('id'),
                        ),
                        thread_sensitive=True
                    )
                    stats = await get_stats()
                    total_tokens = stats['total_tokens'] or 0
                    total_cost_usd = float(stats['total_cost'] or 0)
                    total_llm_calls = stats['total_calls'] or 0
                except Exception as stats_err:
                    logger.debug(f"Failed to query UsageRecord stats: {stats_err}")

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
                    # Usage statistics (directly passed for frontend display)
                    total_tokens=total_tokens,
                    total_cost_usd=total_cost_usd,
                    total_llm_calls=total_llm_calls,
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
        api_key=api_key,
        llm_model=llm_model,
        max_rounds=max_rounds,
        use_parallel=use_parallel,
    )

    runner.set_progress_callback(update_progress)

    return await runner.run()


# ============ Per-Tool-Call 架构辅助函数 ============
# 以下函数用于在 Celery tasks 中独立调用 HiveCore 组件，
# 实现细粒度的任务拆分和调度。


def initialize_llm_for_task() -> Any:
    """初始化 LLM 模型（独立于 HiveCoreRunner）。

    Uses the cached LLM instance from get_llm() to avoid creating
    new httpx Client / boto3 sessions on every Celery task invocation.

    Returns:
        LLM 模型实例

    来源: agentscope/scripts/_llm_utils.py:get_llm
    """
    from agentscope.scripts._llm_utils import get_llm

    llm, provider = get_llm()
    logger.info(f"[initialize_llm_for_task] LLM initialized (cached): {provider}")
    return llm


async def initialize_hivecore_components_for_task(
    project: Project,
    execution_round: ExecutionRound,
    llm: Any,
    workspace_dir: str = "/workspace",
) -> dict:
    """初始化 HiveCore 核心组件（用于 Per-Tool-Call 任务）。

    这是一个轻量级的初始化函数，初始化规划和 Agent 调度所需的组件，
    以及 WebhookExporter 用于推送 token 统计。不启动 ECS 容器。

    Args:
        project: Django Project 实例
        execution_round: ExecutionRound 实例（需要 select_related('tenant')）
        llm: LLM 模型实例
        workspace_dir: 工作目录路径

    Returns:
        包含核心组件的字典:
        - orchestrator: AssistantOrchestrator
        - task_graph_builder: TaskGraphBuilder
        - system_registry: SystemRegistry
        - project_pool: ProjectPool
        - memory_pool: MemoryPool
    """
    from agentscope.ones import (
        SystemRegistry,
        ProjectPool,
        MemoryPool,
        ResourceLibrary,
        AssistantOrchestrator,
        TaskGraphBuilder,
    )
    # 启用 AgentScope tracing
    try:
        from agentscope import _config
        _config.trace_enabled = True
        _config.current_project_id = str(project.id)
        logger.info(
            f"[initialize_hivecore_components_for_task] Tracing enabled: "
            f"project_id={_config.current_project_id}"
        )
    except Exception as e:
        logger.warning(f"[initialize_hivecore_components_for_task] Failed to enable tracing: {e}")

    # ⭐ 配置 WebhookExporter 用于推送 token 统计
    try:
        from agentscope.observability import ObservabilityHub, WebhookExporter

        backend_url = getattr(settings, 'INTERNAL_API_URL', 'http://localhost:8000')
        observability_api_url = f"{backend_url}/api/v1/observability"

        # 获取 tenant API key
        api_key = None
        if execution_round.tenant and execution_round.tenant.api_key:
            api_key = execution_round.tenant.api_key

        logger.info(
            f"[initialize_hivecore_components_for_task] Configuring WebhookExporter: "
            f"url={observability_api_url}, has_api_key={bool(api_key)}"
        )

        exporter = WebhookExporter(
            api_url=observability_api_url,
            api_key=api_key,
            timeout=10.0,
            async_mode=True,
            extra_headers={
                "X-Execution-Round": str(execution_round.id),
                "X-Tenant-Id": str(execution_round.tenant_id) if execution_round.tenant_id else "",
            },
        )

        hub = ObservabilityHub()
        hub.set_webhook(exporter)
        logger.info("[initialize_hivecore_components_for_task] WebhookExporter configured successfully")
    except Exception as e:
        logger.warning(f"[initialize_hivecore_components_for_task] Failed to configure WebhookExporter: {e}")

    # 初始化 Agent 注册表
    from execution.services.agent_registry import AgentRegistryService
    init_result = AgentRegistryService.initialize_registry()
    registry_path = AgentRegistryService.get_registry_for_orchestrator()
    logger.info(
        f"[initialize_hivecore_components_for_task] Registry initialized: "
        f"agents={init_result['builtin_agents_registered']}"
    )

    # 初始化核心组件
    system_registry = SystemRegistry()
    project_pool = ProjectPool()
    memory_pool = MemoryPool()
    resource_library = ResourceLibrary()

    # AssistantOrchestrator
    # spawn_factory=None: 禁止动态创建 Agent
    # 原因: 动态创建的 Agent 不在 TeamMember 列表中，
    # 导致前端 Agent 卡片无法匹配 SSE 事件（agent_name 不一致）。
    # 所有任务只分配给用户已选择的 TeamMember，通过 AA 评分匹配。
    orchestrator = AssistantOrchestrator(
        system_registry=system_registry,
        spawn_factory=None,
        enable_multi_agent=True,
        model_config_name=getattr(settings, 'HIVECORE_MODEL_CONFIG', None),
    )
    loaded_count = orchestrator.load_from_registry(registry_path=registry_path)
    orchestrator.workspace_dir = workspace_dir

    # 设置 LLM 到 TeamSelector，用于分析需求复杂度和协作模式
    orchestrator.set_team_selector_model(llm)

    logger.info(f"[initialize_hivecore_components_for_task] Loaded {loaded_count} agents")

    # TaskGraphBuilder (fallback_agent_id=None: 不使用预设的 fallback agent)
    task_graph_builder = TaskGraphBuilder(
        fallback_agent_id=None,
        use_type_routing=True,
    )

    return {
        'orchestrator': orchestrator,
        'task_graph_builder': task_graph_builder,
        'system_registry': system_registry,
        'project_pool': project_pool,
        'memory_pool': memory_pool,
        'resource_library': resource_library,
    }


def _build_sequential_chain(nodes_data: list[dict]) -> list[tuple[str, str]]:
    """Build a linear dependency chain across all nodes.

    This forces strictly sequential execution so that each agent can
    build upon its predecessor's output in the shared workspace.

    Args:
        nodes_data: List of node dicts (must contain ``node_id``).

    Returns:
        List of ``(predecessor_id, successor_id)`` edge tuples.
    """
    node_ids = [n['node_id'] for n in nodes_data]
    edges: list[tuple[str, str]] = []
    for i in range(len(node_ids) - 1):
        edges.append((node_ids[i], node_ids[i + 1]))
    return edges


def _build_scaffold_node(
    nodes_data: list[dict],
    requirement: str,
) -> dict:
    """构建 scaffold 节点，包含所有需求的概要作为上下文。

    Args:
        nodes_data (`list[dict]`):
            已有的节点数据列表
        requirement (`str`):
            用户原始需求文本

    Returns:
        `dict`:
            scaffold 节点的 node_data dict
    """
    # 收集所有需求摘要，供 scaffold 了解项目全貌
    req_summaries = []
    for i, n in enumerate(nodes_data, 1):
        req = n.get('requirement', {})
        notes = (
            req.get('notes', '') if isinstance(req, dict) else str(req or '')
        )
        brief = notes[:150] + '...' if len(notes) > 150 else notes
        req_summaries.append(f"{i}. {brief}")

    summaries_text = '\n'.join(req_summaries)
    node_count = len(nodes_data)

    scaffold_requirement = {
        'notes': f"""【项目框架搭建】
请为本项目创建可插拔的项目骨架。后续有 {node_count} 个 Agent 将基于你的骨架并行开发。

## 项目需求概览
{summaries_text}

## 用户原始需求
{requirement}

## 你的任务
1. 分析上述需求，确定项目类型和技术栈
2. 创建完整的项目目录结构
3. 创建入口文件（index.html / main.go / app.py 等）
4. 创建配置文件（package.json / go.mod / requirements.txt 等）
5. 在入口文件中预留扩展点，使后续 Agent 只需添加文件而不需要修改入口

## 可插拔设计要求【关键】
后续 Agent 会在你的骨架基础上添加各自的功能模块。你的骨架必须设计成"可插拔"的：
- 路由/导航：使用动态加载或目录扫描模式，后续 Agent 只需在约定目录下添加文件
- 入口文件：提供清晰的挂载点/组件槽位，后续 Agent 添加组件不需要修改入口
- 配置文件：一次性配置好依赖，后续 Agent 不需要修改
- 如果无法做到完全可插拔，至少在入口文件中用注释标记扩展点位置""",
        'tags': ['scaffold'],
        'domains': [],
    }

    return {
        'node_id': 'scaffold',
        'agent_id': 'scaffold',
        'agent_name': '框架搭建',
        'agent_ids': ['scaffold'],
        'requirement': scaffold_requirement,
        'status': 'pending',
        'metadata': {
            'is_scaffold': True,
        },
    }


def _infer_tech_constraints(requirement: str) -> list[str]:
    """通过 LLM 推断需求隐含的技术栈约束。

    分析用户需求文本，推断出必须遵守的技术栈约束。
    例如用户说"网页"→ 必须用 HTML/CSS/JS，禁止桌面 GUI。

    Args:
        requirement: 用户需求原文

    Returns:
        技术栈约束字符串列表（可能为空）
    """
    from asgiref.sync import async_to_sync
    from agentscope.scripts._llm_utils import call_llm_json

    llm = initialize_llm_for_task()

    prompt = f"""分析以下用户需求，推断技术栈约束和架构建议。

【用户需求】
{requirement}

【平台上下文】
本平台的交付物通过浏览器在线预览和访问。因此：
- 如果需求是软件/应用类，优先推荐 Web 技术（HTML/CSS/JS 或 Web 框架），因为浏览器可直接预览
- 桌面 GUI（tkinter、PyQt、Electron）和纯命令行程序无法在线预览，除非用户明确要求，否则不推荐
- 平台支持前后端分离架构，也支持纯前端单页应用，根据需求复杂度判断

【任务】
输出两类内容：

1. **硬约束**（constraints）：用户需求明确隐含的技术要求，必须遵守
   - 提到"网页""网站""Web""浏览器" → 必须 Web 技术
   - 提到"APP""移动应用" → 必须移动端
   - 提到"CLI""命令行" → 必须终端界面
   - 提到特定技术（React、Vue、Go 等）→ 必须使用该技术

2. **架构建议**（recommendations）：基于需求复杂度的架构引导（软性建议）
   - 简单需求（计算器、展示页、小工具）→ 纯前端 HTML/CSS/JS 即可
   - 中等需求（带数据管理的应用，如待办事项、博客）→ 建议前后端分离
   - 复杂需求（涉及用户系统、数据持久化、多角色权限）→ 建议前端 + 后端 API + 管理后台
   - 纯文档/报告类需求 → 不需要技术架构建议

【输出格式】
```json
{{
  "constraints": ["硬约束（强制）"],
  "recommendations": ["架构建议（引导性）"]
}}
```

没有则填空列表。constraints 最多 2 条，recommendations 最多 2 条，精炼概括。"""

    try:
        result, _ = async_to_sync(call_llm_json)(
            llm,
            [
                {"role": "system", "content": "你是技术架构分析师。根据需求和平台特性，给出精准的技术约束和合理的架构建议。"},
                {"role": "user", "content": prompt},
            ],
            temperature=0.1,
            label="infer_tech_constraints",
        )

        hard = result.get("constraints", [])
        soft = result.get("recommendations", [])
        if not isinstance(hard, list):
            hard = []
        if not isinstance(soft, list):
            soft = []

        # 硬约束原样输出，软建议加前缀区分
        combined = list(hard)
        for rec in soft:
            combined.append(f"【建议】{rec}")

        if combined:
            logger.info(
                f"[_infer_tech_constraints] Inferred {len(hard)} constraints + "
                f"{len(soft)} recommendations: {combined}"
            )
        return combined

    except Exception as e:
        logger.warning(f"[_infer_tech_constraints] Failed: {e}")
        return []


def build_task_graph_from_requirement(
    orchestrator: Any,
    task_graph_builder: Any,
    project: Project,
    requirement: str,
) -> dict:
    """根据需求构建 TaskGraph。

    Args:
        orchestrator: AssistantOrchestrator 实例
        task_graph_builder: TaskGraphBuilder 实例
        project: Django Project 实例
        requirement: 需求文本

    Returns:
        TaskGraph 状态字典，可序列化存储到数据库:
        {
            'nodes': [...],
            'topological_order': [...],
            'completed_nodes': [],
            'node_dependencies': {...},
        }
    """
    # ⭐ 使用 from_project 从数据库读取结构化需求
    # 这样每个需求会创建独立的 TaskNode，分配不同的 Agent
    intent = IntentRequestAdapter.from_project(
        project=project,
        user_id=f"project-{project.id}",
        artifact_type=getattr(project, 'artifact_type', '') or None,
    )

    # 记录创建的需求数量
    logger.info(
        f"[build_task_graph_from_requirement] Created IntentRequest with "
        f"{len(intent.requirements)} requirements: {list(intent.requirements.keys())}"
    )

    acceptance = AcceptanceCriteriaAdapter.build_from_project(project)

    # ⭐ 通过 AA 智能匹配分配需求到最合适的 Agent
    # 项目团队成员注册到 orchestrator 候选池，AA 负责：
    # 1. 为每个需求选择最匹配的 Agent（基于 RequirementFitScorer 评分）
    # 2. 决定是否需要多 Agent 协作（LLM 分析复杂度）
    # 3. 确定协作模式（SINGLE/PARALLEL/SEQUENTIAL/ITERATIVE）
    try:
        TaskGraphAdapter.register_team_members_as_candidates(
            project=project,
            orchestrator=orchestrator,
        )
        logger.info(
            f"[build_task_graph_from_requirement] Registered team members as candidates, "
            f"total candidates: {len(orchestrator._candidates)}"
        )

        plan = orchestrator.plan_strategy(
            intent=intent,
            acceptance=acceptance,
        )
        logger.info(
            f"[build_task_graph_from_requirement] AA plan: "
            f"rankings={len(plan.rankings)}, team_selections={len(plan.team_selections)}"
        )
    except Exception as e:
        logger.warning(
            f"[build_task_graph_from_requirement] AA plan_strategy failed: {e}, "
            f"falling back to direct assignment"
        )
        try:
            from observability.pubsub import publish_event
            publish_event(
                tenant_id=str(project.tenant_id),
                event_type="aa_fallback",
                data={
                    "message": (
                        f"AA plan_strategy failed, falling back to direct assignment: {e}"
                    ),
                    "level": "warning",
                    "source": "build_task_graph_from_requirement",
                    "project_name": project.name,
                },
                project_id=str(project.id),
            )
        except Exception:
            pass
        plan = TaskGraphAdapter.assign_requirements_to_team_members(
            project=project,
            intent=intent,
            acceptance=acceptance,
        )

    # 构建 TaskGraph（优先使用数据库中的依赖关系，否则使用 plan 中 LLM 分析的依赖）
    db_edges = TaskGraphAdapter.build_dependency_edges(project)
    edges = db_edges or plan.edges
    try:
        from observability.pubsub import publish_event
        publish_event(
            tenant_id=str(project.tenant_id),
            event_type="dependency_analysis",
            data={
                "message": (
                    f"Dependency edges resolved: db={len(db_edges)}, "
                    f"plan={len(plan.edges)}, final={len(edges)}"
                ),
                "source": "build_task_graph_from_requirement",
                "db_edges": len(db_edges),
                "plan_edges": len(plan.edges),
                "final_edges": len(edges),
                "edges": [{"from": e[0], "to": e[1]} for e in edges],
            },
            project_id=str(project.id),
        )
    except Exception:
        pass
    graph = task_graph_builder.build(
        requirements=plan.requirement_map,
        rankings=plan.rankings,
        edges=edges,
        team_selections=plan.team_selections,
    )

    # 序列化为可存储的状态
    # 构建 TeamMember agent_no → display_name 映射
    team_member_name_map = {}
    try:
        from api.models import TeamMember
        for tm in TeamMember.objects.filter(project=project).select_related('agent'):
            if tm.agent and tm.agent.agent_no:
                team_member_name_map[tm.agent.agent_no] = tm.agent.name
    except Exception:
        pass  # 映射失败不影响执行

    nodes_data = []
    node_dependencies = {}
    for node in graph.nodes():
        # TaskNode 属性: node_id, assigned_agent_id (property), requirement, status, metadata
        # 从 metadata 中获取 agent_name（友好名称）
        agent_name = node.metadata.get('agent_name', node.assigned_agent_id) if node.metadata else node.assigned_agent_id

        # 通过 TeamMember 解析前端显示名称和稳定 agent_no
        matched_agent_no = None  # 稳定的 TeamMember agent_no（用于前端事件匹配）
        if team_member_name_map:
            matched = False
            # 1) 精确匹配 assigned_agent_id == tm_agent_no
            for tm_agent_no, tm_name in team_member_name_map.items():
                if (node.assigned_agent_id == tm_agent_no
                        or node.assigned_agent_id in tm_agent_no):
                    agent_name = tm_name
                    matched_agent_no = tm_agent_no
                    matched = True
                    break
            # 2) 检查 team_roles 元数据中是否包含 TeamMember 的 agent_no
            #    team_roles 格式: "role1:agent_id1, role2:agent_id2, ..."
            #    多个匹配时，选 team_roles 中位置最靠前的（与主 agent 角色最相关）
            if not matched and node.metadata:
                team_roles_str = node.metadata.get('team_roles', '')
                if team_roles_str:
                    best_pos = len(team_roles_str)
                    best_name = None
                    best_no = None
                    for tm_agent_no, tm_name in team_member_name_map.items():
                        pos = team_roles_str.find(tm_agent_no)
                        if 0 <= pos < best_pos:
                            best_pos = pos
                            best_name = tm_name
                            best_no = tm_agent_no
                    if best_name:
                        agent_name = best_name
                        matched_agent_no = best_no
                        matched = True
            # 3) 前缀匹配: metaso-3QUcPbgi → metaso_17d12a5d
            #    runtime ID 格式: {type}-{random}, agent_no 格式: {type}_{hash}
            if not matched:
                prefix = node.assigned_agent_id.split('-')[0].split('_')[0]
                for tm_agent_no, tm_name in team_member_name_map.items():
                    tm_prefix = tm_agent_no.split('_')[0]
                    if prefix and prefix == tm_prefix:
                        agent_name = tm_name
                        matched_agent_no = tm_agent_no
                        matched = True
                        break
        node_data = {
            'node_id': node.node_id,
            'agent_id': node.assigned_agent_id,  # 使用 property 获取主 agent
            'agent_no': matched_agent_no or node.assigned_agent_id,  # 稳定的 agent_no（前端匹配用）
            'agent_name': agent_name,  # 友好名称（显示用）
            'agent_ids': node.assigned_agent_ids,  # 保留完整的 agent 列表（协作任务用）
            'requirement': node.requirement.to_dict() if node.requirement else None,
            'status': node.status.value if hasattr(node.status, 'value') else str(node.status),
            'metadata': node.metadata if node.metadata else {},
        }
        nodes_data.append(node_data)
        # 收集依赖关系（来源: TaskNode.dependencies set）
        node_dependencies[node.node_id] = sorted(node.dependencies)

    try:
        from observability.pubsub import publish_event
        publish_event(
            tenant_id=str(project.tenant_id),
            event_type="task_graph_built",
            data={
                "message": (
                    f"TaskGraph built: {len(nodes_data)} nodes, "
                    f"dependencies: {node_dependencies}"
                ),
                "source": "build_task_graph_from_requirement",
                "node_count": len(nodes_data),
                "node_dependencies": node_dependencies,
                "nodes": [
                    {"id": n["node_id"], "agent": n["agent_name"]}
                    for n in nodes_data
                ],
            },
            project_id=str(project.id),
        )
    except Exception:
        pass

    topological_order = list(graph.nodes())  # 已按拓扑排序

    # 序列化 plan 数据（复杂对象需要转换为可 JSON 序列化的格式）
    def serialize_object(obj):
        """将复杂对象序列化为可 JSON 存储的格式."""
        if obj is None:
            return None
        if isinstance(obj, (str, int, float, bool)):
            return obj
        if isinstance(obj, (list, tuple)):
            return [serialize_object(item) for item in obj]
        if isinstance(obj, dict):
            return {k: serialize_object(v) for k, v in obj.items()}
        if isinstance(obj, set):
            return list(obj)
        if hasattr(obj, '__dict__'):
            result = {}
            for k, v in obj.__dict__.items():
                if not k.startswith('_'):  # 跳过私有属性
                    result[k] = serialize_object(v)
            return result
        # 其他类型转为字符串
        return str(obj)

    # 查询约束条件（constraint/preference），存入 state 供 Agent prompt 注入
    constraints = []
    if project.main_conversation:
        constraint_reqs = project.main_conversation.requirements.filter(
            type__in=['constraint', 'preference']
        )
        constraints = [r.content for r in constraint_reqs]
        if constraints:
            logger.info(
                f"[build_task_graph_from_requirement] Collected "
                f"{len(constraints)} constraints for agent prompt injection"
            )

    # LLM 推断技术栈约束（如"网页"→ 必须用 Web 技术）
    tech_constraints = _infer_tech_constraints(requirement)
    if tech_constraints:
        constraints.extend(tech_constraints)
        logger.info(
            f"[build_task_graph_from_requirement] Added {len(tech_constraints)} "
            f"inferred tech constraints, total constraints: {len(constraints)}"
        )

    # 多节点时：插入 scaffold 节点，先搭建项目骨架再并行开发
    if len(nodes_data) > 1:
        scaffold_node = _build_scaffold_node(nodes_data, requirement)
        nodes_data.insert(0, scaffold_node)

        # 让所有其他节点依赖 scaffold
        for nid in list(node_dependencies.keys()):
            deps = node_dependencies[nid]
            if 'scaffold' not in deps:
                node_dependencies[nid] = ['scaffold'] + deps
        node_dependencies['scaffold'] = []

        logger.info(
            f"[build_task_graph_from_requirement] Scaffold node inserted, "
            f"all {len(nodes_data) - 1} nodes now depend on scaffold"
        )

    topo_order = [n.node_id for n in topological_order]
    # 如果插入了 scaffold，将其放在拓扑排序最前面
    if 'scaffold' in node_dependencies and 'scaffold' not in topo_order:
        topo_order.insert(0, 'scaffold')

    return {
        'nodes': nodes_data,
        'topological_order': topo_order,
        'completed_nodes': [],
        'code_complete_nodes': [],
        'merge_queue': {},
        'node_dependencies': node_dependencies,
        'constraints': constraints,
        'plan': serialize_object({
            'requirement_map': plan.requirement_map,
            'rankings': plan.rankings,
            'team_selections': plan.team_selections,
        })
    }


def get_ready_nodes_from_state(task_graph_state: dict) -> list[str]:
    """从 TaskGraph 状态中获取可以启动的节点。

    一个节点可以启动当且仅当：
    1. 它尚未完成
    2. 它的所有依赖节点都已完成

    Args:
        task_graph_state: TaskGraph 状态字典

    Returns:
        可以启动的节点 ID 列表
    """
    completed = set(task_graph_state.get('completed_nodes', []))
    dependencies = task_graph_state.get('node_dependencies', {})
    all_nodes = [n['node_id'] for n in task_graph_state.get('nodes', [])]

    ready_nodes = []
    for node_id in all_nodes:
        if node_id in completed:
            continue
        deps = dependencies.get(node_id, [])
        if all(dep in completed for dep in deps):
            ready_nodes.append(node_id)

    return ready_nodes


def get_node_agent_id(task_graph_state: dict, node_id: str) -> str | None:
    """从 TaskGraph 状态中获取节点对应的 Agent ID。

    Args:
        task_graph_state: TaskGraph 状态字典
        node_id: 节点 ID

    Returns:
        Agent ID，如果未找到返回 None
    """
    for node in task_graph_state.get('nodes', []):
        if node['node_id'] == node_id:
            return node['agent_id']
    return None


def get_node_agent_name(task_graph_state: dict, node_id: str) -> str | None:
    """从 TaskGraph 状态中获取节点对应的 Agent 友好名称。

    Args:
        task_graph_state: TaskGraph 状态字典
        node_id: 节点 ID

    Returns:
        Agent 友好名称，如果未找到返回 None
    """
    for node in task_graph_state.get('nodes', []):
        if node['node_id'] == node_id:
            # 优先返回 agent_name，如果没有则返回 agent_id
            return node.get('agent_name') or node.get('agent_id')
    return None


def get_node_agent_no(task_graph_state: dict, node_id: str) -> str | None:
    """从 TaskGraph 状态中获取节点对应的稳定 agent_no。

    agent_no 是 TeamMember 在数据库中的 Agent.agent_no，
    与前端 team member tabs 的 agentNo 对应，用于事件匹配。

    Args:
        task_graph_state: TaskGraph 状态字典
        node_id: 节点 ID

    Returns:
        稳定的 agent_no，如果未找到返回 None
    """
    for node in task_graph_state.get('nodes', []):
        if node['node_id'] == node_id:
            return node.get('agent_no') or node.get('agent_id')
    return None


def all_nodes_completed(task_graph_state: dict) -> bool:
    """检查是否所有节点都已完成。

    Args:
        task_graph_state: TaskGraph 状态字典

    Returns:
        如果所有节点都已完成返回 True
    """
    completed = set(task_graph_state.get('completed_nodes', []))
    all_nodes = set(n['node_id'] for n in task_graph_state.get('nodes', []))

    if completed != all_nodes:
        return False

    # 额外检查: merge_queue 中不能有未完成的 merge
    merge_queue = task_graph_state.get('merge_queue', {})
    for node_id, status in merge_queue.items():
        if node_id in all_nodes and status not in ('merged',):
            return False

    return True


async def run_acceptance_validation(
    project: Project,
    execution_round: ExecutionRound,
    llm: Any,
    runtime_workspace: Any = None,
) -> dict:
    """运行验收 Agent 进行验收验证。

    Args:
        project: Django Project 实例
        execution_round: ExecutionRound 实例
        llm: LLM 模型实例
        runtime_workspace: 可选的 ECS runtime workspace

    Returns:
        验收结果字典:
        {
            'passed': bool,
            'score': float,
            'summary': str,
            'checks': [...],
        }
    """
    try:
        acceptance_agent = AcceptanceAgentAdapter.initialize_agent(
            model=llm,
            project_id=str(project.id),
            runtime_workspace=runtime_workspace,
            playwright_mcp=None,  # 简化版本，不使用 Playwright
        )

        acceptance_criteria_obj = AcceptanceCriteriaAdapter.build_from_project(project)

        # 运行验收 - AcceptanceCriteria 只有 description 和 metrics，转换为 list
        acceptance_criteria_list = [acceptance_criteria_obj.description] if acceptance_criteria_obj.description else []

        result = await acceptance_agent.validate(
            workspace_dir="/workspace",
            user_requirement=execution_round.requirement_text or "",
            acceptance_criteria=acceptance_criteria_list,
        )

        # Serialize ValidationCheck objects to dicts
        from dataclasses import asdict, is_dataclass
        raw_checks = getattr(result, 'checks', [])
        serialized_checks = [
            asdict(c) if is_dataclass(c) else c
            for c in raw_checks
        ]
        # Convert Enum values to strings
        for check in serialized_checks:
            if isinstance(check, dict) and 'environment' in check:
                check['environment'] = str(check['environment'])

        return {
            'passed': result.passed if hasattr(result, 'passed') else result.status == 'accepted',
            'score': getattr(result, 'score', 0.0),
            'summary': getattr(result, 'summary', ''),
            'checks': serialized_checks,
        }
    except Exception as e:
        logger.error(f"[run_acceptance_validation] Failed: {e}")
        return {
            'passed': False,
            'score': 0.0,
            'summary': f"Acceptance validation failed: {e}",
            'checks': [],
        }


def create_agent_for_task(
    agent_id: str,
    node_id: str,
    task_graph_state: dict,
    workspace_dir: str = "/workspace",
    gathered_information: dict | None = None,
    agent_context: dict | None = None,
    design_context: dict | None = None,
    has_multimodal_mcp: bool = False,
) -> Any:
    """为 Celery 任务创建 Agent 实例.

    这个函数在 agent_reasoning_task 中调用，用于创建一个可以执行任务的 Agent。
    它使用简化的初始化流程，只配置执行所需的最小组件。

    三阶段架构优化：
    - 支持注入 gathered_information（信息收集阶段的结果）
    - 支持注入 agent_context（Agent 的专业背景知识）
    - 支持注入 design_context（设计原型参考信息）

    Args:
        agent_id: Agent 标识符
        node_id: TaskGraph 节点 ID
        task_graph_state: TaskGraph 状态字典
        workspace_dir: 工作目录路径
        gathered_information: 信息收集阶段通过 MCP 获取的信息（可选）
        agent_context: Agent 的专业背景知识和角色定义（可选）
        design_context: 设计原型上下文信息（可选）
        has_multimodal_mcp: 是否注入了多模态 MCP 工具（可选）

    Returns:
        Agent 实例 (ModularAgent 或 ReActAgent)
    """
    from agentscope.ones._modular_agent import ModularAgent, AgentPrompt
    from agentscope.scripts.hive_toolkit import HiveToolkitManager

    # 1. 初始化 LLM
    llm = initialize_llm_for_task()

    # 2. 获取节点的 requirement 信息
    node_data = None
    for node in task_graph_state.get('nodes', []):
        if node['node_id'] == node_id:
            node_data = node
            break

    if not node_data:
        raise ValueError(f"Node {node_id} not found in task_graph_state")

    # 3. 使用 HiveToolkitManager 创建 toolkit
    # 重要: 只注册 claude_code_edit 和 claude_code_chat 工具
    # 不注册 execute_shell_command/execute_python_code，因为这些在 Worker 本地执行
    # 而不是在 ECS 容器内执行。claude_code_edit 会通过 set_ecs_context 在 ECS 内执行。
    toolkit_manager = HiveToolkitManager(llm=llm)
    toolkit = toolkit_manager.build_toolkit(
        tools_filter={"claude_code_edit", "claude_code_chat"}
    )

    # Debug: 确认 toolkit 中注册的工具
    if hasattr(toolkit, "get_json_schemas"):
        tool_schemas = toolkit.get_json_schemas()
        tool_names = [t.get("function", {}).get("name", "?") for t in (tool_schemas or [])]
        logger.info(f"[create_agent_for_task] Toolkit created with {len(tool_schemas or [])} tools: {tool_names}")
    else:
        logger.warning(f"[create_agent_for_task] Toolkit has no get_json_schemas method")

    # 4. 构建 Agent 的 system prompt
    requirement_raw = node_data.get('requirement', '')
    if isinstance(requirement_raw, dict):
        requirement_text = requirement_raw.get('notes', '')
    else:
        requirement_text = str(requirement_raw) if requirement_raw else ''

    # 4.0 多 Agent 时，注入协作开发 prompt
    total_nodes = len(task_graph_state.get('nodes', []))
    workspace_subdir_section = ""
    node_metadata = node_data.get('metadata', {}) or {}
    is_scaffold = node_metadata.get('is_scaffold', False)

    if is_scaffold:
        # Scaffold 节点：prompt 已在 requirement 中，不需要额外协作规范
        logger.info(
            f"[create_agent_for_task] Scaffold node: {agent_id}"
        )
    elif total_nodes > 1:
        # 在 scaffold 骨架基础上并行开发
        coding_agents = total_nodes - 1  # 排除 scaffold
        workspace_subdir_section = f"""
## 协作开发规范【重要】
本项目有 {coding_agents} 个 Agent 并行开发同一个产品。
框架搭建 Agent 已经创建了项目骨架（入口文件、配置文件、目录结构）。

**必须遵守的规则：**
1. **先检查现有文件**：用 ls 查看 workspace 中已有的文件结构，理解项目骨架
2. **在现有骨架基础上开发**：直接在已有文件中添加你负责的功能，不要重新创建项目结构
3. **禁止重新创建入口/配置文件**：index.html、main.go、package.json 等已由框架 Agent 创建，你直接使用
4. **保持技术栈一致**：沿用骨架中的技术选型、命名规范
5. **函数和变量命名要有辨识度**：避免使用过于通用的名称
"""
        logger.info(
            f"[create_agent_for_task] Building on scaffold: {agent_id} "
            f"(coding_agents={coding_agents})"
        )

    # ============ 三阶段架构: 整合专业背景和收集的信息 ============

    # 4.1 构建 Agent 专业背景部分
    # 注意: 不使用 agent_context['system_prompt']，因为它可能来自旧项目上下文
    # （跨项目复用 Agent 时的污染源）。改为注入 project_requirement 作为项目上下文。
    agent_context_section = ""
    if agent_context:
        role = agent_context.get('role', '')
        expertise = agent_context.get('expertise', '')
        project_requirement = agent_context.get('project_requirement', '')

        if role or expertise:
            agent_context_section = f"""
## 你的专业背景
- **角色**: {role or '软件开发工程师'}
- **专长**: {expertise or '全栈开发'}
"""
        # 注入项目级需求上下文，确保 Agent 始终清楚自己服务的项目
        if project_requirement:
            agent_context_section += f"""
## 项目概述
本项目的整体需求是：**{project_requirement}**
你的所有工作都必须围绕上述项目需求展开，不要偏离项目主题。
"""

    # 4.2 构建收集的信息部分
    # 已收集的数据保存在 ECS 文件中，agents 通过读取文件获取数据
    gathered_info_section = ""
    if gathered_information and gathered_information.get('status') == 'completed':
        collected_items = gathered_information.get('collected_items', [])
        summary = gathered_information.get('summary', '')

        if collected_items:
            # 数据由项目需求生成的查询词收集，无需二次判定相关性
            gathered_info_section = f"""
## 【重要】真实调研数据（必须使用）

⚠️ **项目已通过网络搜索收集了 {len(collected_items)} 条真实数据，保存在 `/workspace/assets/research_data.md`。**

在开始编码前，你**必须**先读取此文件获取真实数据：
```
cat /workspace/assets/research_data.md
```

- 禁止编造数据，必须使用文件中的真实信息
- ⚠️ 严重警告：使用 LLM 训练知识编造"看起来真实"的数据（如编造名称、编号、地址等）比使用明显的占位符更危险，会导致验收直接失败
- 在传给 claude_code_edit 的 prompt 中，必须明确写出：从 /workspace/assets/research_data.md 读取数据，不要使用 AI 记忆中的数据
- 如果文件不存在，请参考下方摘要
"""
            if summary:
                gathered_info_section += f"""
### 数据摘要（简要参考）
{summary[:500]}
"""

    # 4.2.1 构建设计原型参考部分
    design_context_section = ""
    if design_context:
        filename = design_context.get('filename', 'design_state.json')
        state_summary = design_context.get('state_summary', {})
        page_count = state_summary.get('page_count', 0)
        element_count = state_summary.get('element_count', 0)
        pages_info = ", ".join(
            p.get('name', p.get('id', ''))
            for p in state_summary.get('pages', [])
        )

        design_context_section = f"""
## 设计原型参考
项目有一个已完成的设计稿 JSON 文件，位于 `/workspace/assets/{filename}`。
- 页面数: {page_count}，元素数: {element_count}
- 页面: {pages_info or '未命名'}
- 文件格式: JSON，包含 pages（页面定义）和 elements（元素定义，含坐标、颜色、文字、尺寸等）

如果你的任务涉及前端页面或 UI 实现，**必须先读取此设计稿**（`cat /workspace/assets/{filename}`），然后：
1. 页面布局、组件结构与设计稿一致
2. 颜色、字体、间距等样式尽量还原设计稿
3. 如果设计稿中有图片占位，使用合适的 placeholder
如果你的任务与前端 UI 无关（如纯后端 API、数据库等），可以忽略此设计稿。
"""

    # 4.3 检测修复任务，构建修复上下文
    fix_context_section = ""
    node_metadata = node_data.get('metadata', {}) or {}
    if node_metadata.get('is_fix_task'):
        fix_feedback = node_metadata.get('fix_feedback', {})
        fix_score = fix_feedback.get('score', 0)
        fix_round = fix_feedback.get('round', 1)
        fix_summary = fix_feedback.get('summary', '未知')
        fix_checks = fix_feedback.get('failed_checks', [])

        fix_items_text = ""
        for check in fix_checks:
            check_name = check.get('name', '未知检查')
            check_output = check.get('output', '无详情')
            fix_items_text += f"- **{check_name}**: {check_output}\n"

        fix_context_section = f"""
## 【重要】这是修复任务（第 {fix_round + 1} 轮）

上一轮验收未通过（得分: {fix_score:.0%}）。
验收摘要: {fix_summary}

### 需要修复的问题
{fix_items_text}
### 修复要求
1. **不要从零开始** — 你的工作目录已包含上轮所有代码（基于最新 delivery 的 worktree）
2. **先用 ls/cat 检查现有代码结构和内容**，了解上一轮的成果
3. **只修改需要修复的部分**，不要重写已经正确的代码
4. 针对上述每个失败项，逐一修复并验证
"""
        logger.info(
            f"[create_agent_for_task] Injecting fix context for agent {agent_id}: "
            f"score={fix_score}, failed_checks={len(fix_checks)}"
        )

    # 4.3.0.5 构建合并冲突修复部分
    merge_fix_section = ""
    merge_conflict = node_metadata.get('merge_conflict')
    if merge_conflict:
        conflict_files = ', '.join(merge_conflict.get('conflicts', []))
        instruction = merge_conflict.get('instruction', '')
        merge_fix_section = f"""
## 合并冲突修复【重要】
你之前的代码与其他 Agent 已合并的代码产生了冲突。
冲突文件: {conflict_files}
{instruction}
你的工作目录已经包含其他 Agent 合并后的最新代码。
请在此基础上重新实现你负责的功能，确保不破坏已有功能。
"""
        logger.info(
            f"[create_agent_for_task] Injecting merge conflict context for agent {agent_id}: "
            f"conflicts={merge_conflict.get('conflicts', [])}, "
            f"retry={merge_conflict.get('retry_count', 0)}"
        )

    # 4.3.1 构建项目约束条件部分
    constraints_section = ""
    constraints = task_graph_state.get('constraints', [])
    if constraints:
        items = "\n".join(f"- {c}" for c in constraints)
        constraints_section = f"""
## 项目约束条件
以下是项目的约束和限制，你的实现必须满足这些条件：
{items}
"""

    # 4.3.2 构建多模态工具提示部分
    multimodal_section = ""
    if has_multimodal_mcp:
        multimodal_section = """
## 多模态 MCP 工具（可在 claude_code_edit 中使用）

ECS 容器中已配置 multimodal MCP Server，Claude Code 可直接调用以下工具：

| 工具 | 用途 | 示例 prompt |
|------|------|-------------|
| `text_to_image` | 根据文字描述生成图片 | "使用 text_to_image 工具生成一张科技感的 hero banner" |
| `generate_video` | 根据文字描述生成视频 | "使用 generate_video 工具生成产品介绍视频" |
| `text_to_audio` | 文字转语音 | "使用 text_to_audio 工具生成中文语音旁白" |

### 图片生成规则【强制】
- **需要图片时，必须在 claude_code_edit 的 prompt 中要求调用 `text_to_image` 工具生成**
- ❌ 禁止使用 Unsplash、Pexels 等外部图片链接（离线不可用、不可控）
- ❌ 禁止使用 placeholder.com 等占位图服务
- ✅ 正确做法：在 prompt 中写 "使用 MCP text_to_image 工具为 hero section 生成一张 16:9 的科技主题图片，然后将生成的图片 URL 写入 HTML 的 img src"
- 生成后的图片 URL 可直接用于 HTML img src 属性
"""

    # 4.4 组装完整的 system prompt
    # P1 修复: 将 gathered_info 放在任务之前，确保 agent 先看到数据再看任务
    # Skills 匹配由 Claude Code 原生发现机制处理（.claude/skills/ frontmatter 扫描），
    # 无需在此层手动匹配。find-skills skill 负责从外部生态补充缺失 skills。
    system_prompt = f"""你是一个软件开发 Agent。你必须立即使用工具完成任务，不要询问确认。
{agent_context_section}
{workspace_subdir_section}
{gathered_info_section}
{design_context_section}
{fix_context_section}
{merge_fix_section}
{constraints_section}
{multimodal_section}
## 任务（立即执行）
{requirement_text}

## 执行要求
你**必须**调用 claude_code_edit 工具来完成此任务。不要只是描述或确认任务，直接调用工具。

## 效率要求
每次调用 claude_code_edit 都有时间和资源成本，请高效使用：
1. **一次性给出完整指令**：将所有开发需求写在一个 prompt 中，不要拆成多次小调用
2. **避免冗余验证**：不要用 claude_code_edit 做"列出目录"、"检查文件是否存在"等纯检查操作，工具内部会自行验证
3. **收到工具成功结果后**：如果任务已完成，用纯文本总结成果即可
4. **需要多轮时放心调用**：如果任务复杂（如需要先调研再实现、先生成再修复），可以多次调用工具，确保交付质量优先

## 数据真实性要求【强制 - 违反将导致验收失败】

⚠️ **核心原则：你没有任何真实世界的数据。你的训练知识中的名称、编号、地址、统计数据等全部不可信。**

### 强制规则
1. **涉及真实数据时，必须在 claude_code_edit prompt 中明确写出联网搜索指令**
   - ✅ 正确：在 prompt 中写 "先使用 WebSearch/fetch 工具从权威官方网站搜索获取真实数据，然后将获取到的真实数据写入代码"
   - ❌ 错误：直接要求"创建一个包含 XX 数据的文件"（Agent 会用训练知识编造）

2. **禁止以下数据来源**
   - ❌ 从 LLM 记忆中"回忆"名称、编号、地址、电话等实体数据
   - ❌ 使用看似真实但未经验证的数据（如编造注册号、许可证号等）
   - ❌ 仅列出"知名"条目而忽略完整列表

3. **必须在 prompt 中包含数据验证指令**
   - 在 claude_code_edit 的 prompt 末尾加上："注意：所有真实世界数据必须通过联网搜索获取，禁止使用 AI 记忆中的数据。如果无法联网获取，必须在代码注释中标注 TODO: 需要联网获取真实数据"

4. **如果 /workspace/assets/research_data.md 中有调研数据，优先使用该文件中的数据作为数据源**

## 工具调用格式
调用 claude_code_edit 工具时：
- prompt: 具体的实现指令（中文描述你要实现什么，涉及真实数据时明确要求联网搜索）
- workspace: {workspace_dir}

**如果任务涉及真实世界数据，你的 claude_code_edit prompt 必须以下面这段话开头（直接复制）：**
> 重要：本项目涉及真实世界数据。在编写任何数据文件之前，你必须先使用 WebSearch 或 fetch 工具从权威网站搜索获取真实数据。禁止使用你的训练知识编造任何名称、编号、地址等实体数据。如果联网搜索失败，必须在代码中用 TODO 注释标注，不要用假数据填充。

现在，立即调用 claude_code_edit 工具完成上述任务。用 1 次调用完成所有开发工作。"""

    # 5. 创建 AgentPrompt
    prompt = AgentPrompt(system_prompt=system_prompt)

    # 6. 创建 ModularAgent
    agent = ModularAgent(
        name=agent_id,
        llm=llm,
        toolkit=toolkit,
        prompt=prompt,
        workspace_dir=workspace_dir,
    )

    # 将 agent_context 附加到 agent 实例，供工具调用时自动注入
    # agent_context 包含 role, expertise, gathered_info_summary 等
    if agent_context:
        agent._agent_context = agent_context
    # 将 gathered_info summary 附加到 agent_context，确保 Claude Code 能收到调研数据
    if gathered_information and gathered_information.get('status') == 'completed':
        if not hasattr(agent, '_agent_context') or agent._agent_context is None:
            agent._agent_context = {}
        summary = gathered_information.get('summary', '')
        if summary:
            agent._agent_context['gathered_info_summary'] = summary[:5000]

    logger.info(
        f"[create_agent_for_task] Created agent {agent_id} for node {node_id}, "
        f"with gathered_info={'yes' if gathered_information else 'no'}, "
        f"agent_context={'yes' if agent_context else 'no'}, "
        f"_agent_context={'yes' if getattr(agent, '_agent_context', None) else 'no'}"
    )
    return agent


def get_node_requirement(task_graph_state: dict, node_id: str) -> str | None:
    """从 TaskGraph 状态中获取节点的 requirement 文本.

    Args:
        task_graph_state: TaskGraph 状态字典
        node_id: 节点 ID

    Returns:
        Requirement 文本，如果未找到返回 None
    """
    for node in task_graph_state.get('nodes', []):
        if node['node_id'] == node_id:
            return node.get('requirement')
    return None
