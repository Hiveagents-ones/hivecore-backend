# -*- coding: utf-8 -*-
"""Agent Selection System 适配器

将 Backend Agent 模型同步到 HiveCore SystemRegistry，并记录选择决策。
"""
import logging
from typing import Any

from api.models import Agent, Project
from execution.models import AgentSelectionDecision, ExecutionRound

logger = logging.getLogger(__name__)


class AgentSelectionAdapter:
    """Agent Selection System 的 Backend 集成适配器。

    提供:
    1. 将 Backend Agent 同步到 HiveCore AgentProfile
    2. 记录 Agent 选择决策到 AgentSelectionDecision 模型
    3. 提供能力映射 (duty -> capability)
    4. 提供 duty -> manifest_path 映射用于加载 HiveCore Agent
    """

    # Backend Agent duty 字段到 HiveCore capability 的映射
    DUTY_TO_CAPABILITY_MAP = {
        # 前端相关
        "前端开发": "frontend",
        "Frontend Developer": "frontend",
        "Frontend": "frontend",
        "UI/UX": "ui_ux",
        "界面设计": "ui_ux",

        # 后端相关
        "后端开发": "backend",
        "Backend Developer": "backend",
        "Backend": "backend",
        "API开发": "api",
        "API Developer": "api",

        # 数据库相关
        "数据库设计": "database",
        "Database Designer": "database",
        "Database": "database",
        "DBA": "database",

        # 测试相关
        "测试工程师": "qa",
        "QA Engineer": "qa",
        "QA": "qa",
        "测试": "qa",

        # 产品相关
        "产品经理": "product",
        "Product Manager": "product",
        "PM": "product",
        "需求分析": "product",

        # 策略相关
        "策略专家": "strategy",
        "Strategy Expert": "strategy",
        "架构师": "strategy",
        "Architect": "strategy",

        # 审查相关
        "代码审查": "reviewer",
        "Code Reviewer": "reviewer",
        "Reviewer": "reviewer",

        # 通用
        "全栈开发": "fullstack",
        "Full Stack Developer": "fullstack",
        "Developer": "general",
        "工程师": "general",
    }

    # Backend Agent duty 字段到 HiveCore Agent manifest 路径的映射
    # 用于在执行时懒加载 HiveCore ModularAgent
    DUTY_TO_MANIFEST_MAP = {
        # 后端开发 -> Django Expert (默认 Python 后端)
        "后端开发": "/opt/hivecore/backend/src/agentscope/ones/agents/django_expert/manifest.json",
        "Backend Developer": "/opt/hivecore/backend/src/agentscope/ones/agents/django_expert/manifest.json",
        "Backend": "/opt/hivecore/backend/src/agentscope/ones/agents/django_expert/manifest.json",
        "后端": "/opt/hivecore/backend/src/agentscope/ones/agents/django_expert/manifest.json",

        # 前端开发 -> Vite Expert (默认现代前端)
        "前端开发": "/opt/hivecore/backend/src/agentscope/ones/agents/vite_expert/manifest.json",
        "Frontend Developer": "/opt/hivecore/backend/src/agentscope/ones/agents/vite_expert/manifest.json",
        "Frontend": "/opt/hivecore/backend/src/agentscope/ones/agents/vite_expert/manifest.json",
        "前端": "/opt/hivecore/backend/src/agentscope/ones/agents/vite_expert/manifest.json",

        # 产品/策划 -> Product (使用 builtin_core agent)
        # 注意: 实际目录名是 product 而非 product_core
        "产品经理": "/opt/hivecore/backend/agent_market/product/manifest.json",
        "产品": "/opt/hivecore/backend/agent_market/product/manifest.json",
        "策划": "/opt/hivecore/backend/agent_market/product/manifest.json",
        "PM": "/opt/hivecore/backend/agent_market/product/manifest.json",
        "Product Manager": "/opt/hivecore/backend/agent_market/product/manifest.json",

        # 测试 -> QA (使用 builtin_core agent)
        # 注意: 实际目录名是 qa 而非 qa_core
        "测试工程师": "/opt/hivecore/backend/agent_market/qa/manifest.json",
        "QA Engineer": "/opt/hivecore/backend/agent_market/qa/manifest.json",
        "QA": "/opt/hivecore/backend/agent_market/qa/manifest.json",
        "测试": "/opt/hivecore/backend/agent_market/qa/manifest.json",

        # 建筑/架构 -> Builder/Strategist (使用 builtin_core agent)
        # 注意: 实际目录名是 builder 而非 builder_core
        "架构师": "/opt/hivecore/backend/agent_market/builder/manifest.json",
        "Architect": "/opt/hivecore/backend/agent_market/builder/manifest.json",
        "架构": "/opt/hivecore/backend/agent_market/builder/manifest.json",

        # 审查 -> Reviewer (使用 builtin_core agent)
        # 注意: 实际目录名是 reviewer 而非 reviewer_core
        "代码审查": "/opt/hivecore/backend/agent_market/reviewer/manifest.json",
        "Code Reviewer": "/opt/hivecore/backend/agent_market/reviewer/manifest.json",
        "Reviewer": "/opt/hivecore/backend/agent_market/reviewer/manifest.json",

        # 设计 -> UX Designer (使用 builtin_core agent)
        # 注意: 实际目录名是 ux_designer 而非 ux_core
        "UI/UX": "/opt/hivecore/backend/agent_market/ux_designer/manifest.json",
        "界面设计": "/opt/hivecore/backend/agent_market/ux_designer/manifest.json",
        "设计师": "/opt/hivecore/backend/agent_market/ux_designer/manifest.json",
        "UX Designer": "/opt/hivecore/backend/agent_market/ux_designer/manifest.json",
    }

    @staticmethod
    def _get_manifest_path_for_duty(duty: str | None) -> str | None:
        """根据 duty 获取对应的 HiveCore Agent manifest 路径。

        Args:
            duty: Backend Agent 的 duty 字段值

        Returns:
            manifest.json 的绝对路径，如果找不到映射则返回 None
        """
        if not duty:
            return None

        # 精确匹配
        if duty in AgentSelectionAdapter.DUTY_TO_MANIFEST_MAP:
            return AgentSelectionAdapter.DUTY_TO_MANIFEST_MAP[duty]

        # 模糊匹配 (包含关键词)
        duty_lower = duty.lower()
        for key, path in AgentSelectionAdapter.DUTY_TO_MANIFEST_MAP.items():
            if key.lower() in duty_lower or duty_lower in key.lower():
                return path

        return None

    @staticmethod
    def sync_backend_agents_to_registry(
        backend_agents: list[Agent],
        orchestrator: "AssistantOrchestrator",
    ) -> int:
        """将 Backend Agent 同步到 HiveCore SystemRegistry。

        Args:
            backend_agents: Django Agent 模型列表
            orchestrator: HiveCore AssistantOrchestrator 实例

        Returns:
            成功同步的 Agent 数量

        来源: agentscope/src/agentscope/aa/__init__.py 中的 AgentProfile 定义
        """
        from agentscope.aa import AgentProfile, Capability

        synced_count = 0

        for backend_agent in backend_agents:
            try:
                # 解析能力
                capabilities = AgentSelectionAdapter._parse_agent_capabilities(backend_agent)

                # 获取 manifest 路径 (用于懒加载 HiveCore Agent)
                manifest_path = AgentSelectionAdapter._get_manifest_path_for_duty(backend_agent.duty)

                # 构建 AgentProfile
                # 来源: agentscope/src/agentscope/aa/__init__.py:AgentProfile
                profile = AgentProfile(
                    agent_id=backend_agent.agent_no,  # 使用 agent_no 作为 ID
                    name=backend_agent.name,
                    role=backend_agent.duty,
                    capabilities=capabilities,
                    # 其他字段
                    s_base=0.8,  # 默认基础能力分数
                    cold_start_slots=1,  # 默认冷启动槽数
                    metadata={
                        "backend_id": str(backend_agent.id),
                        "duty": backend_agent.duty,
                        "detail": backend_agent.detail,
                        "cost_per_min": float(backend_agent.cost_per_min),
                        "avatar": backend_agent.avatar or "",
                        # 关键: 添加 manifest_path 用于懒加载
                        "manifest_path": manifest_path,
                    },
                )

                # 注册到 orchestrator
                orchestrator.register_candidates([profile])
                synced_count += 1

                logger.debug(
                    f"[AgentSelectionAdapter] Synced agent: {backend_agent.agent_no} - {backend_agent.name} "
                    f"manifest={manifest_path or 'None'}"
                )

            except Exception as e:
                logger.warning(
                    f"[AgentSelectionAdapter] Failed to sync agent {backend_agent.agent_no}: {e}"
                )

        logger.info(f"[AgentSelectionAdapter] Synced {synced_count}/{len(backend_agents)} agents")
        return synced_count

    @staticmethod
    def _parse_agent_capabilities(agent: Agent) -> list["AgentCapabilities"]:
        """从 Backend Agent 解析能力列表。

        Args:
            agent: Django Agent 模型

        Returns:
            AgentCapabilities 列表

        来源: agentscope/src/agentscope/aa/_types.py:AgentCapabilities 定义
        """
        from agentscope.aa import AgentCapabilities

        capabilities = []

        # 从 duty 字段映射主要能力
        duty = agent.duty or ""
        primary_capability = AgentSelectionAdapter.DUTY_TO_CAPABILITY_MAP.get(duty, "general")

        # 添加主要能力
        capabilities.append(
            AgentCapabilities(
                skills={primary_capability},
                domains={primary_capability},
                description=f"{duty} specialist",
            )
        )

        # 从 detail 字段解析次要能力
        detail = agent.detail or ""

        # 简单的关键词匹配
        capability_keywords = {
            "python": "python",
            "javascript": "javascript",
            "react": "react",
            "vue": "vue",
            "django": "django",
            "fastapi": "fastapi",
            "sql": "database",
            "api": "api",
            "测试": "qa",
            "设计": "ui_ux",
            "架构": "architecture",
        }

        for keyword, cap_skill in capability_keywords.items():
            if keyword.lower() in detail.lower():
                # 避免重复 - 检查 skills 集合
                existing_skills = set()
                for cap in capabilities:
                    existing_skills.update(cap.skills)
                if cap_skill not in existing_skills:
                    capabilities.append(
                        AgentCapabilities(
                            skills={cap_skill},
                            domains={cap_skill},
                            description=f"Secondary: {keyword}",
                        )
                    )

        return capabilities

    @staticmethod
    def record_selection_decision(
        execution_round: ExecutionRound,
        requirement_id: str,
        ranking: "CandidateRanking",
        selection_order: int = 0,
    ) -> AgentSelectionDecision:
        """记录 Agent 选择决策到数据库。

        Args:
            execution_round: Django ExecutionRound 实例
            requirement_id: 需求 ID (如 REQ-001)
            ranking: HiveCore CandidateRanking 实例
            selection_order: 选择顺序 (0 = 最佳)

        Returns:
            AgentSelectionDecision 实例

        来源: agentscope/src/agentscope/aa/__init__.py:CandidateRanking
        """
        # 查找对应的 Backend Agent
        backend_agent = Agent.objects.filter(agent_no=ranking.profile.agent_id).first()

        # 构建 scoring_breakdown
        scoring_breakdown = {
            "s_base": ranking.s_base,
            "requirement_fit_score": ranking.requirement_fit.score,
            "combined_score": ranking.combined_score,
        }

        # 构建 requirement_fit_* 字段
        requirement_fit_matched = {}
        requirement_fit_missing = {}
        requirement_fit_partial = {}

        for field, values in ranking.requirement_fit.matched.items():
            requirement_fit_matched[field] = list(values)

        for field, values in ranking.requirement_fit.missing.items():
            requirement_fit_missing[field] = list(values)

        for field, score in ranking.requirement_fit.partial_matches.items():
            requirement_fit_partial[field] = score

        # 创建 AgentSelectionDecision
        decision = AgentSelectionDecision.objects.create(
            execution_round=execution_round,
            agent=backend_agent,
            agent_name=ranking.profile.name,
            s_base_score=ranking.s_base,
            requirement_fit_score=ranking.requirement_fit.score,
            total_score=ranking.combined_score,
            scoring_breakdown=scoring_breakdown,
            requirement_fit_matched=requirement_fit_matched,
            requirement_fit_missing=requirement_fit_missing,
            requirement_fit_partial=requirement_fit_partial,
            requirement_fit_rationales=ranking.requirement_fit.rationales,
            is_cold_start=ranking.cold_start_slot_reserved,
            cold_start_slot_reserved=ranking.cold_start_slot_reserved,
            risk_notes=ranking.risk_notes,
            is_selected=(selection_order == 0),  # 第一个是选中的
            decision_source="system",
            selection_order=selection_order,
            role_assigned=ranking.profile.role,
            batch_index=0,  # TODO: 从 SelectionDecision 中获取
        )

        logger.debug(
            f"[AgentSelectionAdapter] Recorded selection: {ranking.profile.agent_id} "
            f"for {requirement_id} (score: {ranking.combined_score:.4f})"
        )

        return decision

    @staticmethod
    def record_selection_decision_from_dict(
        execution_round: ExecutionRound,
        requirement_id: str,
        decision_data: dict[str, Any],
    ) -> AgentSelectionDecision:
        """从字典数据记录 Agent 选择决策。

        Args:
            execution_round: Django ExecutionRound 实例
            requirement_id: 需求 ID
            decision_data: 决策数据字典

        Returns:
            AgentSelectionDecision 实例
        """
        # 查找 Backend Agent
        agent_no = decision_data.get("agent_id", "")
        backend_agent = Agent.objects.filter(agent_no=agent_no).first()

        decision = AgentSelectionDecision.objects.create(
            execution_round=execution_round,
            agent=backend_agent,
            agent_name=decision_data.get("agent_name", ""),
            s_base_score=decision_data.get("s_base", 0.0),
            requirement_fit_score=decision_data.get("requirement_fit_score", 0.0),
            total_score=decision_data.get("total_score", 0.0),
            scoring_breakdown=decision_data.get("scoring_breakdown", {}),
            requirement_fit_matched=decision_data.get("requirement_fit_matched", {}),
            requirement_fit_missing=decision_data.get("requirement_fit_missing", {}),
            requirement_fit_partial=decision_data.get("requirement_fit_partial", {}),
            requirement_fit_rationales=decision_data.get("requirement_fit_rationales", []),
            is_cold_start=decision_data.get("is_cold_start", False),
            cold_start_slot_reserved=decision_data.get("cold_start_slot_reserved", False),
            risk_notes=decision_data.get("risk_notes", []),
            is_selected=decision_data.get("is_selected", False),
            decision_source=decision_data.get("decision_source", "system"),
            selection_order=decision_data.get("selection_order", 0),
            role_assigned=decision_data.get("role_assigned", ""),
            batch_index=decision_data.get("batch_index", 0),
        )

        return decision

    @staticmethod
    def get_all_backend_agents() -> list[Agent]:
        """获取所有 Backend Agent。

        Returns:
            Agent 模型列表
        """
        return list(Agent.objects.all().order_by("agent_no"))

    @staticmethod
    def get_agent_by_duty(duty: str) -> Agent | None:
        """根据 duty 获取 Agent。

        Args:
            duty: Agent duty/role

        Returns:
            Agent 实例或 None
        """
        return Agent.objects.filter(duty__icontains=duty).first()

    @staticmethod
    def build_agent_profile_from_backend(backend_agent: Agent) -> "AgentProfile":
        """从 Backend Agent 构建 HiveCore AgentProfile。

        Args:
            backend_agent: Django Agent 模型

        Returns:
            HiveCore AgentProfile 实例

        来源: agentscope/src/agentscope/aa/__init__.py:AgentProfile
        """
        from agentscope.aa import AgentProfile, Capability

        capabilities = AgentSelectionAdapter._parse_agent_capabilities(backend_agent)

        return AgentProfile(
            agent_id=backend_agent.agent_no,
            name=backend_agent.name,
            role=backend_agent.duty,
            capabilities=capabilities,
            s_base=0.8,
            cold_start_slots=1,
            metadata={
                "backend_id": str(backend_agent.id),
                "duty": backend_agent.duty,
                "detail": backend_agent.detail,
                "cost_per_min": float(backend_agent.cost_per_min),
                "avatar": backend_agent.avatar or "",
            },
        )
