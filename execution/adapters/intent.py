# -*- coding: utf-8 -*-
"""IntentRequest 和 AcceptanceCriteria 适配器。

将 Django Backend 数据转换为 HiveCore 的 IntentRequest 和 AcceptanceCriteria。

注意: 只使用实际存在的数据库字段，不添加假数据。
"""
import logging

logger = logging.getLogger(__name__)


class AcceptanceCriteriaAdapter:
    """AcceptanceCriteria 适配器。"""

    @staticmethod
    def build_from_project(project: "Project") -> "AcceptanceCriteria":
        """从 Project 构建 AcceptanceCriteria。

        Args:
            project: Django Project 模型实例

        Returns:
            HiveCore AcceptanceCriteria 实例

        来源: agentscope/src/agentscope/ones/intent.py:42-48
        """
        from agentscope.ones.intent import AcceptanceCriteria

        # 基础验收指标 - 不添加假数据，只使用实际配置
        metrics: dict[str, float] = {"quality": 0.9}  # 默认 90% 验收阈值

        # TODO: 从 ProjectDeliveryStandard 或其他实际来源获取验收标准
        # 当前 Project 模型没有存储验收标准的位置，使用默认值

        description = "代码可运行且功能完整"

        return AcceptanceCriteria(
            description=description,
            metrics=metrics,
            sla_version="v1",
        )


class IntentRequestAdapter:
    """IntentRequest 适配器。"""

    @staticmethod
    def from_requirement(
        requirement: str,
        project: "Project",
        user_id: str | None = None,
        artifact_type: str | None = None,
    ) -> "IntentRequest":
        """从用户需求构建 IntentRequest。

        Args:
            requirement: 用户需求文本
            project: Django Project 模型实例
            user_id: 用户 ID
            artifact_type: 产物类型 (可选，Project 模型暂无此字段)

        Returns:
            HiveCore IntentRequest 实例

        来源: agentscope/src/agentscope/ones/intent.py:29-39
        """
        from agentscope.ones.intent import IntentRequest
        from agentscope.aa import Requirement

        # 检查项目是否有 TeamMember
        # 如果有，为每个 TeamMember 创建独立的 requirement
        requirements, pre_assigned_agents = IntentRequestAdapter._build_requirements_from_team(
            project, requirement
        )

        # 构建 IntentRequest
        return IntentRequest(
            user_id=user_id or f"project-{project.id}",
            utterance=requirement,
            project_id=str(project.id),
            notes=project.description or "",
            artifact_type=artifact_type,  # 不提供默认值，由调用方决定
            requirements=requirements,
            sandbox_decision=None,
            pre_assigned_agents=pre_assigned_agents,
        )

    @staticmethod
    def _build_requirements_from_team(
        project: "Project",
        requirement_text: str,
    ) -> tuple[dict[str, "Requirement"], dict[str, str]]:
        """从项目团队构建 requirements 字典和预分配 Agent 映射。

        如果项目有 TeamMember，为每个成员创建独立的 requirement，
        并记录对应的 Agent ID 到 pre_assigned_agents 映射中。
        这样 TaskGraphBuilder 会为每个 Agent 创建一个 TaskNode，
        并直接使用预分配的 Agent，跳过选择过程。

        Args:
            project: Django Project 模型实例
            requirement_text: 用户需求文本

        Returns:
            (requirements, pre_assigned_agents) 元组:
            - requirements: 字典，key 是 agent_no，value 是 Requirement
            - pre_assigned_agents: 字典，key 是 agent_no，value 是 agent_no（用于 TaskGraphBuilder）
        """
        from agentscope.aa import Requirement

        requirements = {}
        pre_assigned_agents = {}

        try:
            # 获取项目的 TeamMember 列表
            team_members = list(
                project.team_members.select_related('agent').all()
            )

            if team_members:
                logger.info(
                    f"[IntentRequestAdapter] Building requirements for {len(team_members)} "
                    f"team members in project {project.id}"
                )

                for idx, member in enumerate(team_members, start=1):
                    agent = member.agent
                    if not agent:
                        continue

                    # 使用 agent_no 作为 requirement ID（保证唯一性）
                    req_id = agent.agent_no or f"member-{idx}"

                    # 从 Agent 配置中提取 skills 和 domains
                    agent_skills = set(agent.skills or [])
                    agent_domains = set(agent.domains or [])

                    # 如果 Agent 没有配置 skills/domains，使用默认值
                    if not agent_skills:
                        agent_skills = {"programming", "software-engineering"}
                    if not agent_domains:
                        agent_domains = {"specialist"}

                    # 使用 member.role 作为任务描述的一部分
                    role_desc = member.role or agent.duty or agent.name
                    task_notes = f"[{role_desc}] {requirement_text}"

                    # 为每个 TeamMember 创建独立的 Requirement
                    member_requirement = Requirement(
                        skills=agent_skills,
                        tools=set(),
                        domains=agent_domains,
                        languages={"zh", "en"},
                        notes=task_notes,
                    )

                    requirements[req_id] = member_requirement

                    # 记录预分配的 Agent ID
                    # 使用 runtime_agent_id 如果有，否则使用 agent_no
                    assigned_agent_id = agent.runtime_agent_id or agent.agent_no
                    pre_assigned_agents[req_id] = assigned_agent_id

                    logger.debug(
                        f"[IntentRequestAdapter] Created requirement '{req_id}' "
                        f"for agent {agent.name} with role '{role_desc}', "
                        f"pre_assigned_agent={assigned_agent_id}"
                    )

                logger.info(
                    f"[IntentRequestAdapter] Created {len(requirements)} requirements "
                    f"from team members with pre_assigned_agents={list(pre_assigned_agents.values())}"
                )

        except Exception as e:
            logger.warning(
                f"[IntentRequestAdapter] Failed to build requirements from team: {e}"
            )

        # 如果没有 TeamMember 或提取失败，使用默认的单一 requirement
        if not requirements:
            default_requirement = Requirement(
                skills={"web-development", "programming", "software-engineering"},
                tools=set(),
                domains={"backend", "frontend", "specialist"},
                languages={"zh", "en"},
                notes=requirement_text,
            )
            requirements = {"req-001": default_requirement}
            logger.debug(
                "[IntentRequestAdapter] Using default single requirement (no team members)"
            )

        return requirements, pre_assigned_agents
