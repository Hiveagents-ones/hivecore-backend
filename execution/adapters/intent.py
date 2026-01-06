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

        # HiveCore 的 requirements 字段用于 Agent 选择 (skills, tools, domains)
        # 不是用于存储用户需求描述
        # 当前版本传空 dict，由 HiveCore 内部处理
        requirements: dict[str, Requirement] = {}

        # 构建 IntentRequest
        return IntentRequest(
            user_id=user_id or f"project-{project.id}",
            utterance=requirement,
            project_id=str(project.id),
            notes=project.description or "",
            artifact_type=artifact_type,  # 不提供默认值，由调用方决定
            requirements=requirements,
            sandbox_decision=None,
        )
