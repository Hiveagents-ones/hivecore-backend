# -*- coding: utf-8 -*-
"""TaskGraph 编排适配器

将 Project.dependencies 转换为 TaskGraph，实现依赖感知的任务调度。
"""
import logging
from typing import Any, List, Optional, Tuple

from api.models import Project
from execution.models import RequirementExecution

logger = logging.getLogger(__name__)


class TaskGraphAdapter:
    """TaskGraph 的 Backend 集成适配器。

    提供:
    1. 将 Project.dependencies 转换为 TaskGraph 依赖边
    2. 实现依赖感知的任务调度
    3. 支持任务状态追踪
    4. 与 RequirementExecution 模型同步
    """

    @staticmethod
    def build_dependency_edges(project: Project) -> list[tuple[str, str]]:
        """从 Project 构建 TaskGraph 依赖边。

        Args:
            project: Django Project 模型

        Returns:
            依赖边列表 [(from_node, to_node), ...]

        来源: agentscope/src/agentscope/ones/task_graph.py:179-301
        """
        edges = []

        # 从 project.dependencies 中提取依赖关系
        if project.dependencies:
            for dep in project.dependencies:
                # 依赖格式: {"from": "REQ-001", "to": "REQ-002"}
                from_node = dep.get("from")
                to_node = dep.get("to")

                if from_node and to_node:
                    edges.append((from_node, to_node))
                    logger.debug(f"[TaskGraphAdapter] Dependency: {from_node} -> {to_node}")

        # 从 project.requirements 中提取依赖 (如果字段存在)
        project_reqs = getattr(project, 'requirements', None)
        if project_reqs:
            requirement_ids = []
            for req in project_reqs:
                req_id = req.get("id")
                if req_id:
                    requirement_ids.append(req_id)

            # 如果 requirement 指定了 depends_on
            for req in project_reqs:
                req_id = req.get("id")
                depends_on = req.get("depends_on", [])

                if req_id and depends_on:
                    for dep_id in depends_on:
                        if dep_id in requirement_ids:
                            edges.append((dep_id, req_id))
                            logger.debug(f"[TaskGraphAdapter] Dependency: {dep_id} -> {req_id}")

        logger.info(f"[TaskGraphAdapter] Built {len(edges)} dependency edges")
        return edges

    @staticmethod
    def sync_task_graph_to_requirement_executions(
        task_graph: "TaskGraph",
        execution_round: "ExecutionRound",
    ) -> list[RequirementExecution]:
        """将 TaskGraph 节点同步到 RequirementExecution 模型。

        Args:
            task_graph: HiveCore TaskGraph 实��
            execution_round: Django ExecutionRound 实例

        Returns:
            创建的 RequirementExecution 实例列表

        来源: agentscope/src/agentscope/ones/task_graph.py:22-114
        """
        created_executions = []

        for node in task_graph.nodes():
            # 检查是否已存在
            existing = RequirementExecution.objects.filter(
                execution_round=execution_round,
                requirement_id=node.node_id,
            ).first()

            if existing:
                # 更新状态
                existing.status = TaskGraphAdapter._map_task_status(node.status)
                existing.depends_on = list(node.dependencies)
                existing.save(update_fields=["status", "depends_on", "updated_at"])
                continue

            # 创建新的 RequirementExecution
            execution = RequirementExecution.objects.create(
                execution_round=execution_round,
                requirement_id=node.node_id,
                requirement_content=node.requirement.description or "",
                requirement_type=node.requirement.type or "unknown",
                depends_on=list(node.dependencies),
                status=TaskGraphAdapter._map_task_status(node.status),
            )

            created_executions.append(execution)
            logger.debug(
                f"[TaskGraphAdapter] Created RequirementExecution: {node.node_id} "
                f"(status: {node.status.value})"
            )

        logger.info(f"[TaskGraphAdapter] Synced {len(task_graph.nodes())} task nodes")
        return created_executions

    @staticmethod
    def _map_task_status(task_status: "TaskStatus") -> str:
        """映射 TaskStatus 到 RequirementExecution.status。

        Args:
            task_status: HiveCore TaskStatus 枚举

        Returns:
            RequirementExecution status 字符串

        来源: agentscope/src/agentscope/ones/task_graph.py:13-19
        """
        # TaskStatus: PENDING, READY, RUNNING, COMPLETED, FAILED
        # RequirementExecution: pending, scheduled, running, completed, failed, skipped
        status_map = {
            "pending": "pending",
            "ready": "pending",  # READY 视为 PENDING
            "running": "running",
            "completed": "completed",
            "failed": "failed",
        }
        return status_map.get(task_status.value, "pending")

    @staticmethod
    def update_task_status_from_execution(
        task_graph: "TaskGraph",
        requirement_execution: RequirementExecution,
    ) -> None:
        """从 RequirementExecution 更新 TaskGraph 节点状态。

        Args:
            task_graph: HiveCore TaskGraph 实例 (会被修改)
            requirement_execution: Django RequirementExecution 实例
        """
        node_id = requirement_execution.requirement_id

        try:
            node = task_graph.get(node_id)

            # 映射状态
            status_map = {
                "pending": "pending",
                "scheduled": "pending",
                "running": "running",
                "completed": "completed",
                "failed": "failed",
                "skipped": "failed",  # skipped 视为 failed
            }

            new_status = status_map.get(requirement_execution.status, "pending")

            # 更新节点状态
            if new_status == "completed":
                task_graph.mark_completed(node_id)
            elif new_status == "failed":
                task_graph.mark_failed(node_id, reason=requirement_execution.error_message)
            elif new_status == "running":
                task_graph.mark_running(node_id)

            logger.debug(
                f"[TaskGraphAdapter] Updated node {node_id} status to {new_status}"
            )

        except KeyError:
            logger.warning(f"[TaskGraphAdapter] Node {node_id} not found in TaskGraph")

    @staticmethod
    def get_ready_tasks(
        task_graph: "TaskGraph",
        execution_round: "ExecutionRound",
    ) -> list[RequirementExecution]:
        """获取可以执行的任务 (依赖已满足)。

        Args:
            task_graph: HiveCore TaskGraph 实例
            execution_round: Django ExecutionRound 实例

        Returns:
            可以执行的 RequirementExecution 列表

        来源: agentscope/src/agentscope/ones/task_graph.py:136-145
        """
        ready_nodes = task_graph.ready_nodes()
        ready_executions = []

        for node in ready_nodes:
            execution = RequirementExecution.objects.filter(
                execution_round=execution_round,
                requirement_id=node.node_id,
                status="pending",
            ).first()

            if execution:
                ready_executions.append(execution)

        logger.info(f"[TaskGraphAdapter] Found {len(ready_executions)} ready tasks")
        return ready_executions

    @staticmethod
    def build_task_graph_from_plan(
        strategy_plan: "StrategyPlan",
        dependency_edges: Optional[List[Tuple[str, str]]] = None,
    ) -> "TaskGraph":
        """从 StrategyPlan 构建 TaskGraph。

        Args:
            strategy_plan: HiveCore StrategyPlan 实例
            dependency_edges: 可选的依赖边列表

        Returns:
            TaskGraph 实例

        来源: agentscope/src/agentscope/ones/task_graph.py:179-301
        """
        from agentscope.ones.task_graph import TaskGraphBuilder

        builder = TaskGraphBuilder(
            fallback_agent_id=None,
            use_type_routing=False,  # 禁用类型路由，使用 plan 中的 ranking
        )

        task_graph = builder.build(
            requirements=strategy_plan.requirement_map,
            rankings=strategy_plan.rankings,
            edges=dependency_edges,
            team_selections=strategy_plan.team_selections,
        )

        logger.info(
            f"[TaskGraphAdapter] Built TaskGraph with {len(task_graph.nodes())} nodes "
            f"and {len(dependency_edges or [])} dependencies"
        )

        return task_graph

    @staticmethod
    def calculate_progress_percentage(
        task_graph: "TaskGraph",
    ) -> int:
        """计算任务图执行进度百分比。

        Args:
            task_graph: HiveCore TaskGraph 实例

        Returns:
            进度百分比 (0-100)
        """
        nodes = task_graph.nodes()
        if not nodes:
            return 0

        # 计算权重: COMPLETED=1.0, RUNNING=0.5, 其他=0
        total_weight = 0.0
        for node in nodes:
            if node.status.value == "completed":
                total_weight += 1.0
            elif node.status.value == "running":
                total_weight += 0.5

        progress = int(total_weight / len(nodes) * 100)
        logger.debug(f"[TaskGraphAdapter] Progress: {progress}%")
        return progress

    @staticmethod
    def get_failed_tasks(
        task_graph: "TaskGraph",
        execution_round: "ExecutionRound",
    ) -> list[RequirementExecution]:
        """获取失败的任务。

        Args:
            task_graph: HiveCore TaskGraph 实例
            execution_round: Django ExecutionRound 实例

        Returns:
            失败的 RequirementExecution 列表
        """
        failed_executions = []

        for node in task_graph.nodes():
            if node.status.value == "failed":
                execution = RequirementExecution.objects.filter(
                    execution_round=execution_round,
                    requirement_id=node.node_id,
                ).first()

                if execution:
                    failed_executions.append(execution)

        return failed_executions

    @staticmethod
    def validate_dependency_acyclic(edges: list[tuple[str, str]]) -> bool:
        """验证依赖关系是否有环。

        Args:
            edges: 依赖边列表

        Returns:
            True 如果无环，False 如果有环
        """
        from collections import defaultdict, deque

        # 构建图
        graph = defaultdict(list)
        in_degree = defaultdict(int)

        for from_node, to_node in edges:
            graph[from_node].append(to_node)
            in_degree[to_node] += 1
            if from_node not in in_degree:
                in_degree[from_node] = 0

        # 拓扑排序
        queue = deque([node for node in in_degree if in_degree[node] == 0])
        visited = 0

        while queue:
            node = queue.popleft()
            visited += 1

            for neighbor in graph[node]:
                in_degree[neighbor] -= 1
                if in_degree[neighbor] == 0:
                    queue.append(neighbor)

        is_acyclic = visited == len(in_degree)
        logger.info(f"[TaskGraphAdapter] Dependency graph is {'acyclic' if is_acyclic else 'cyclic'}")

        return is_acyclic

    @staticmethod
    def export_task_graph_dot(task_graph: "TaskGraph") -> str:
        """将 TaskGraph 导出为 DOT 格式 (用于可视化)。

        Args:
            task_graph: HiveCore TaskGraph 实例

        Returns:
            DOT 格式字符串
        """
        lines = ["digraph TaskGraph {", "  rankdir=TB;"]

        for node in task_graph.nodes():
            # 节点样式根据状态
            color_map = {
                "pending": "lightgray",
                "ready": "lightblue",
                "running": "yellow",
                "completed": "lightgreen",
                "failed": "lightcoral",
            }
            color = color_map.get(node.status.value, "white")

            lines.append(
                f'  "{node.node_id}" [label="{node.node_id}", fillcolor="{color}", style="filled"];'
            )

        # 添加边
        for node in task_graph.nodes():
            for dep in node.dependencies:
                lines.append(f'  "{dep}" -> "{node.node_id}";')

        lines.append("}")

        return "\n".join(lines)

    @staticmethod
    def register_team_members_as_candidates(
        project: Project,
        orchestrator: "AssistantOrchestrator",
    ) -> int:
        """将项目团队成员注册为 orchestrator 的候选 Agent。

        Args:
            project (`Project`):
                Django Project 实例
            orchestrator (`AssistantOrchestrator`):
                AssistantOrchestrator 实例

        Returns:
            `int`:
                注册成功的 Agent 数量

        来源: backend/execution/adapters/selection.py:481 (build_agent_profile_from_backend)
        来源: backend/src/agentscope/ones/intent.py:126 (register_candidates)
        """
        from execution.adapters.selection import AgentSelectionAdapter

        team_members = list(project.team_members.select_related("agent").all())
        registered = 0
        for tm in team_members:
            try:
                profile = AgentSelectionAdapter.build_agent_profile_from_backend(
                    tm.agent,
                )
                orchestrator.register_candidates([profile])
                registered += 1
            except Exception as e:
                logger.warning(
                    f"[TaskGraphAdapter] Failed to register {tm.agent.id}: {e}"
                )
        logger.info(
            f"[TaskGraphAdapter] Registered {registered}/{len(team_members)} "
            f"team members as candidates"
        )
        return registered

    @staticmethod
    def assign_requirements_to_team_members(
        project: Project,
        intent: "IntentRequest",
        acceptance: "AcceptanceCriteria",
    ) -> "StrategyPlan":
        """直接将需求分配给项目团队成员，跳过 AA 评分选择。

        ⭐ 核心改进：用户在招聘 Agent 时已经完成了选择，无需再次评分。
        此方法直接将需求轮询分配给 TeamMember。

        Args:
            project: Django Project 实例
            intent: IntentRequest 包含需求列表
            acceptance: 验收标准

        Returns:
            StrategyPlan 实例，包含直接分配的 agent

        来源: 用户需求 - "直接分配需求到 Agent 就可以了"
        """
        from agentscope.ones.intent import StrategyPlan
        from agentscope.aa import (
            CandidateRanking,
            RequirementFitBreakdown,
            SelectionDecision,
            SelectionRound,
            TeamSelection,
            RoleAssignment,
            TeamRole,
            CollaborationMode,
        )
        from execution.adapters.selection import AgentSelectionAdapter

        rankings: dict[str, CandidateRanking] = {}
        decisions: dict[str, SelectionDecision] = {}
        team_selections: dict[str, TeamSelection] = {}

        # 获取项目团队成员
        team_members = list(project.team_members.select_related("agent").all())

        if not team_members:
            logger.warning(
                f"[TaskGraphAdapter] Project {project.id} has no team members, "
                "cannot assign requirements"
            )
            return StrategyPlan(
                requirement_map=intent.requirements,
                rankings={},
                decision={},
                acceptance=acceptance,
                team_selections={},
            )

        logger.info(
            f"[TaskGraphAdapter] Direct assignment: {len(intent.requirements)} requirements "
            f"-> {len(team_members)} team members"
        )

        # 将 TeamMember 转换为 AgentProfile 列表
        agent_profiles = []
        for tm in team_members:
            try:
                profile = AgentSelectionAdapter.build_agent_profile_from_backend(tm.agent)
                agent_profiles.append((tm, profile))
                logger.debug(
                    f"[TaskGraphAdapter] Team member: {tm.agent.name} ({tm.agent.agent_no})"
                )
            except Exception as e:
                logger.warning(f"[TaskGraphAdapter] Failed to build profile for {tm.agent.id}: {e}")

        if not agent_profiles:
            logger.error(
                f"[TaskGraphAdapter] No valid agent profiles for project {project.id}"
            )
            return StrategyPlan(
                requirement_map=intent.requirements,
                rankings={},
                decision={},
                acceptance=acceptance,
                team_selections={},
            )

        # 轮询分配需求到 Agent
        requirement_ids = list(intent.requirements.keys())
        for i, req_id in enumerate(requirement_ids):
            requirement = intent.requirements[req_id]

            # 轮询选择 Agent
            tm, profile = agent_profiles[i % len(agent_profiles)]

            # 创建 "完美匹配" 的 CandidateRanking（因为用户已选择）
            perfect_fit = RequirementFitBreakdown(
                score=1.0,
                matched={},
                missing={},
                partial_matches={},
                rationales=["用户已选择此 Agent 加入项目团队"],
            )

            ranking = CandidateRanking(
                profile=profile,
                s_base=profile.s_base,
                requirement_fit=perfect_fit,
                combined_score=1.0,  # 满分，因为用户已选择
                cold_start_slot_reserved=False,
                risk_notes=["直接分配（跳过 AA 评分）"],
            )

            rankings[req_id] = ranking

            # 创建 SelectionDecision
            decision = SelectionDecision(
                selected=ranking,
                ranked_candidates=[ranking],
                decision_source="direct_assignment",
                batch_index=0,
                audit_round=SelectionRound(
                    batch_index=0,
                    requirement=requirement,
                    candidates=[ranking],
                    decision_source="direct_assignment",
                    selected_agent_id=profile.agent_id,
                ),
            )
            decisions[req_id] = decision

            # 创建 TeamSelection（单 Agent 团队）
            role_assignment = RoleAssignment(
                role=TeamRole.FULLSTACK_DEV,  # 默认为全栈开发角色
                agent=profile,
                ranking=ranking,
                is_required=True,
            )

            team_selection = TeamSelection(
                requirement_id=req_id,
                assignments=[role_assignment],
                collaboration_mode=CollaborationMode.SINGLE,  # 单 Agent，无需协作
                llm_analysis=None,
            )
            team_selections[req_id] = team_selection

            logger.info(
                f"[TaskGraphAdapter] Assigned {req_id} -> {profile.agent_id} ({profile.name})"
            )

        logger.info(
            f"[TaskGraphAdapter] Direct assignment complete: "
            f"{len(rankings)} requirements assigned"
        )

        return StrategyPlan(
            requirement_map=intent.requirements,
            rankings=rankings,
            decision=decisions,
            acceptance=acceptance,
            team_selections=team_selections,
        )
