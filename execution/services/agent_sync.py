# -*- coding: utf-8 -*-
"""Backend Agent 同步服务

从 Backend Agent 模型同步到 HiveCore SystemRegistry。
支持 Predefined 和 Metaso 两种类型的 Agent。
"""
import logging
from typing import Any, Optional, TYPE_CHECKING

from django.core.cache import cache

from api.models import Agent
from execution.adapters.selection import AgentSelectionAdapter

if TYPE_CHECKING:
    from api.models import Project
    from agentscope.ones import AssistantOrchestrator

logger = logging.getLogger(__name__)


class AgentSyncService:
    """Backend Agent 同步服务。

    提供:
    1. 从 Backend 同步 Agent 到 HiveCore
    2. 维护 Agent 能力缓存
    3. 支持 Agent 动态更新
    4. 自动同步触发机制
    """

    # 缓存键前缀
    CACHE_PREFIX = "hivecore:agent_sync"

    # 缓存过期时间 (秒)
    CACHE_TIMEOUT = 300  # 5 分钟

    @staticmethod
    def sync_all_agents(orchestrator: "AssistantOrchestrator") -> dict[str, Any]:
        """将所有 Backend Agent 同步到 HiveCore。

        Args:
            orchestrator: HiveCore AssistantOrchestrator 实例

        Returns:
            同步结果字典，包含:
            - synced_count: 成功同步的 Agent 数量
            - total_count: 总 Agent 数量
            - agent_ids: 同步的 Agent ID 列表
        """
        backend_agents = AgentSelectionAdapter.get_all_backend_agents()

        synced_count = AgentSelectionAdapter.sync_backend_agents_to_registry(
            backend_agents=backend_agents,
            orchestrator=orchestrator,
        )

        agent_ids = [agent.agent_no for agent in backend_agents]

        # 更新缓存
        AgentSyncService._update_cache(agent_ids)

        result = {
            "synced_count": synced_count,
            "total_count": len(backend_agents),
            "agent_ids": agent_ids,
        }

        logger.info(
            f"[AgentSyncService] Synced {synced_count}/{len(backend_agents)} agents to HiveCore"
        )

        return result

    @staticmethod
    def sync_single_agent(
        agent: Agent,
        orchestrator: "AssistantOrchestrator",
    ) -> bool:
        """同步单个 Agent 到 HiveCore。

        Args:
            agent: Backend Agent 实例
            orchestrator: HiveCore AssistantOrchestrator 实例

        Returns:
            True 如果同步成功，False 否则
        """
        try:
            profile = AgentSelectionAdapter.build_agent_profile_from_backend(agent)
            orchestrator.register_candidates([profile])

            # 更新缓存
            AgentSyncService._add_to_cache(agent.agent_no)

            logger.info(f"[AgentSyncService] Synced agent: {agent.agent_no} - {agent.name}")
            return True

        except Exception as e:
            logger.error(f"[AgentSyncService] Failed to sync agent {agent.agent_no}: {e}")
            return False

    @staticmethod
    def get_cached_agent_ids() -> Optional[list[str]]:
        """从缓存中获取已同步的 Agent ID 列表。

        Returns:
            Agent ID 列表，或 None 如果缓存不存在
        """
        cache_key = f"{AgentSyncService.CACHE_PREFIX}:agent_ids"
        return cache.get(cache_key)

    @staticmethod
    def _update_cache(agent_ids: list[str]) -> None:
        """更新缓存中的 Agent ID 列表。

        Args:
            agent_ids: Agent ID 列表
        """
        cache_key = f"{AgentSyncService.CACHE_PREFIX}:agent_ids"
        cache.set(cache_key, agent_ids, timeout=AgentSyncService.CACHE_TIMEOUT)
        logger.debug(f"[AgentSyncService] Updated cache with {len(agent_ids)} agent IDs")

    @staticmethod
    def _add_to_cache(agent_id: str) -> None:
        """将 Agent ID 添加到缓存。

        Args:
            agent_id: Agent ID
        """
        cache_key = f"{AgentSyncService.CACHE_PREFIX}:agent_ids"
        agent_ids = cache.get(cache_key, [])

        if agent_id not in agent_ids:
            agent_ids.append(agent_id)
            cache.set(cache_key, agent_ids, timeout=AgentSyncService.CACHE_TIMEOUT)

    @staticmethod
    def clear_cache() -> None:
        """清除同步缓存。"""
        cache_key = f"{AgentSyncService.CACHE_PREFIX}:agent_ids"
        cache.delete(cache_key)
        logger.debug("[AgentSyncService] Cleared agent sync cache")

    @staticmethod
    def get_agent_capability_summary() -> dict[str, Any]:
        """获取 Agent 能力摘要。

        Returns:
            能力摘要字典，包含:
            - total_agents: 总 Agent 数量
            - capabilities: 能力分布 {capability: count}
            - duties: duty 分布 {duty: count}
        """
        backend_agents = AgentSelectionAdapter.get_all_backend_agents()

        capabilities_count = {}
        duties_count = {}

        for agent in backend_agents:
            # 统计 duty
            duty = agent.duty or "未知"
            duties_count[duty] = duties_count.get(duty, 0) + 1

            # 统计 capability
            capability = AgentSelectionAdapter.DUTY_TO_CAPABILITY_MAP.get(duty, "general")
            capabilities_count[capability] = capabilities_count.get(capability, 0) + 1

        return {
            "total_agents": len(backend_agents),
            "capabilities": capabilities_count,
            "duties": duties_count,
        }

    @staticmethod
    def validate_agent_coverage(requirements: list[dict[str, Any]]) -> dict[str, Any]:
        """验证 Agent 能力是否覆盖需求。

        Args:
            requirements: 需求列表，每个需求包含 type/category 字段

        Returns:
            覆盖验证结果，包含:
            - covered: 已覆盖的需求 ID 列表
            - uncovered: 未覆盖的需求 ID 列表
            - coverage_rate: 覆盖率 (0.0 - 1.0)
            - missing_capabilities: 缺失的能力列表
        """
        backend_agents = AgentSelectionAdapter.get_all_backend_agents()
        available_capabilities = set()

        for agent in backend_agents:
            capability = AgentSelectionAdapter.DUTY_TO_CAPABILITY_MAP.get(
                agent.duty, "general"
            )
            available_capabilities.add(capability)

        covered = []
        uncovered = []
        missing_capabilities = set()

        for req in requirements:
            req_id = req.get("id", "unknown")
            req_type = req.get("type", "unknown")

            # 简单映射: type -> capability
            required_capability = req_type

            if required_capability in available_capabilities:
                covered.append(req_id)
            else:
                uncovered.append(req_id)
                missing_capabilities.add(required_capability)

        coverage_rate = len(covered) / len(requirements) if requirements else 0.0

        return {
            "covered": covered,
            "uncovered": uncovered,
            "coverage_rate": coverage_rate,
            "missing_capabilities": list(missing_capabilities),
        }

    @staticmethod
    def get_agent_load_stats(execution_rounds: list["ExecutionRound"]) -> dict[str, Any]:
        """获取 Agent 负载统计。

        Args:
            execution_rounds: ExecutionRound 实例列表

        Returns:
            负载统计字典，包含:
            - agent_selection_count: {agent_id: count}
            - agent_success_rate: {agent_id: rate}
        """
        from execution.models import AgentSelectionDecision

        agent_selection_count = {}
        agent_success_count = {}

        for round in execution_rounds:
            decisions = AgentSelectionDecision.objects.filter(
                execution_round=round,
                is_selected=True,
            )

            for decision in decisions:
                agent_id = decision.agent.agent_no if decision.agent else "unknown"
                agent_selection_count[agent_id] = agent_selection_count.get(agent_id, 0) + 1

                # 统计成功率 (round completed)
                if round.status == "completed":
                    agent_success_count[agent_id] = agent_success_count.get(agent_id, 0) + 1

        agent_success_rate = {}
        for agent_id, count in agent_selection_count.items():
            success = agent_success_count.get(agent_id, 0)
            agent_success_rate[agent_id] = success / count if count > 0 else 0.0

        return {
            "agent_selection_count": agent_selection_count,
            "agent_success_rate": agent_success_rate,
        }

    @staticmethod
    def recommend_agent_for_requirement(
        requirement: dict[str, Any],
        orchestrator: Optional["AssistantOrchestrator"] = None,
    ) -> dict[str, Any]:
        """推荐适合需求的 Agent。

        Args:
            requirement: 需求字典
            orchestrator: 可选的 HiveCore AssistantOrchestrator 实例

        Returns:
            推荐结果，包含:
            - recommended_agent_id: 推荐的 Agent ID
            - score: 推荐得分
            - reason: 推荐理由
        """
        from agentscope.aa import Requirement

        # 构建 HiveCore Requirement
        hivecore_req = Requirement(
            type=requirement.get("type", "unknown"),
            title=requirement.get("title", ""),
            description=requirement.get("description", ""),
            category=requirement.get("category", ""),
            notes="",
        )

        # 如果有 orchestrator，使用 HiveCore 的选择逻辑
        if orchestrator:
            from agentscope.aa import AssistantAgentSelector

            selector = AssistantAgentSelector()
            decision = selector.select(
                requirement=hivecore_req,
                candidates=list(orchestrator._candidates),
            )

            if decision.selected:
                return {
                    "recommended_agent_id": decision.selected.profile.agent_id,
                    "score": decision.selected.combined_score,
                    "reason": " | ".join(decision.selected.requirement_fit.rationales),
                }

        # Fallback: 简单的 type/duty 映射
        req_type = requirement.get("type", "unknown")
        backend_agent = AgentSelectionAdapter.get_agent_by_duty(req_type)

        if backend_agent:
            return {
                "recommended_agent_id": backend_agent.agent_no,
                "score": 0.7,
                "reason": f"基于 type/duty 匹配: {req_type}",
            }

        return {
            "recommended_agent_id": None,
            "score": 0.0,
            "reason": "未找到合适的 Agent",
        }

    @staticmethod
    def sync_project_team_agents(
        project: "Project",
        orchestrator: "AssistantOrchestrator",
        build_knowledge_bases: bool = True,
    ) -> dict[str, Any]:
        """同步项目团队的 Agent 到 HiveCore。

        此方法专门用于同步 confirm_team 后的团队成员。
        对于 Metaso 类型的 Agent，会构建知识库（首次执行时）。

        Args:
            project: Project 实例
            orchestrator: HiveCore AssistantOrchestrator 实例
            build_knowledge_bases: 是否构建知识库（默认 True）

        Returns:
            同步结果字典:
            - synced_count: 成功同步的 Agent 数量
            - total_count: 总 Agent 数量
            - metaso_count: Metaso Agent 数量
            - knowledge_built_count: 成功构建知识库的数量
            - agent_configs: Agent 配置列表
        """
        from execution.services.agent_loader import get_agent_loader

        team_members = project.team_members.select_related('agent').all()
        total_count = len(team_members)

        if total_count == 0:
            logger.warning(f"[AgentSyncService] No team members found for project {project.id}")
            return {
                "synced_count": 0,
                "total_count": 0,
                "metaso_count": 0,
                "knowledge_built_count": 0,
                "agent_configs": [],
            }

        loader = get_agent_loader()
        synced_count = 0
        metaso_count = 0
        knowledge_built_count = 0
        agent_configs = []

        for member in team_members:
            # Phase 4: prefer TeamMember flat fields; fall back to the FK
            # for AgentLoader / orchestrator profile builder (still take
            # Agent until Phase 5 migrates their signatures).
            agent = member.agent

            try:
                # 使用 AgentLoader 加载 Agent 配置
                # 对于 Metaso Agent，这会自动构建知识库
                if build_knowledge_bases and agent is not None:
                    agent_config = loader.load_agent(agent)
                else:
                    # 不构建知识库或 agent FK 空，直接从 TeamMember 取
                    profile = member.profile_json or {}
                    agent_config = {
                        "agent_id": member.runtime_agent_id or str(member.id),
                        "db_agent_id": member.agent_id,
                        "name": member.agent_name,
                        "source_type": member.source_type,
                        "system_prompt": profile.get("system_prompt", ""),
                        "tags": member.tags or [],
                        "domains": member.domains or [],
                        "knowledge_collection": member.knowledge_collection,
                        "knowledge_initialized": member.knowledge_initialized,
                        "profile": profile,
                    }

                # 添加角色信息
                agent_config["role"] = member.role
                agent_config["team_member_id"] = member.id
                agent_configs.append(agent_config)

                # 统计 Metaso Agent (read flat field)
                if member.source_type == Agent.SourceType.METASO:
                    metaso_count += 1
                    if member.knowledge_initialized:
                        knowledge_built_count += 1

                # 同步到 HiveCore orchestrator — still goes through Agent
                # FK until Phase 5 migrates the adapter signature.
                if agent is not None:
                    profile = AgentSelectionAdapter.build_agent_profile_from_backend(agent)

                    if member.source_type == Agent.SourceType.METASO:
                        profile_dict = profile.__dict__ if hasattr(profile, '__dict__') else {}
                        profile_dict['knowledge_collection'] = member.knowledge_collection
                        profile_dict['search_query'] = (member.profile_json or {}).get('search_query', '')

                    orchestrator.register_candidates([profile])
                synced_count += 1

                logger.info(
                    f"[AgentSyncService] Synced agent: {member.agent_no} - {member.agent_name} "
                    f"(type={member.source_type}, knowledge_init={member.knowledge_initialized})"
                )

            except Exception as e:
                logger.error(f"[AgentSyncService] Failed to sync agent {member.agent_id}: {e}")

        result = {
            "synced_count": synced_count,
            "total_count": total_count,
            "metaso_count": metaso_count,
            "knowledge_built_count": knowledge_built_count,
            "agent_configs": agent_configs,
        }

        logger.info(
            f"[AgentSyncService] Project team sync complete: "
            f"{synced_count}/{total_count} agents, "
            f"{metaso_count} metaso, "
            f"{knowledge_built_count} KB built"
        )

        return result

    @staticmethod
    def get_project_team_agent_configs(project: "Project") -> list[dict[str, Any]]:
        """获取项目团队的 Agent 配置列表（不构建知识库）。

        Args:
            project: Project 实例

        Returns:
            Agent 配置字典列表
        """
        from execution.services.agent_loader import AgentLoader

        team_members = project.team_members.all()
        configs = []

        for member in team_members:
            # Phase 4: read flat fields off the TeamMember row instead of
            # joining through the (now-nullable) Agent FK. Existing rows
            # were backfilled by migration 0060.
            profile = member.profile_json or {}
            config = {
                "agent_id": member.runtime_agent_id or str(member.id),
                "db_agent_id": member.agent_id,  # legacy field name; may be None
                "name": member.agent_name,
                "source_type": member.source_type,
                "system_prompt": profile.get("system_prompt", ""),
                "tags": member.tags or [],
                "domains": member.domains or [],
                "knowledge_collection": member.knowledge_collection,
                "knowledge_initialized": member.knowledge_initialized,
                "role": member.role,
                "team_member_id": member.id,
            }
            configs.append(config)

        return configs
