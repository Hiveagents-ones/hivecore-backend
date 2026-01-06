# -*- coding: utf-8 -*-
"""Backend Agent 同步服务

从 Backend Agent 模型同步到 HiveCore SystemRegistry。
"""
import logging
from typing import Any, Optional

from django.core.cache import cache

from api.models import Agent
from execution.adapters.selection import AgentSelectionAdapter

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
