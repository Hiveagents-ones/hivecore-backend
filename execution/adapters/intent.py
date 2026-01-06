# -*- coding: utf-8 -*-
"""IntentRequest 和 AcceptanceCriteria 适配器

将 Django Backend 的 requirement 和 decisions 转换为 HiveCore 的 IntentRequest 和 AcceptanceCriteria。
"""
from typing import Any

from api.models import Project


class AcceptanceCriteriaAdapter:
    """将 Backend Project.decisions 转换为 HiveCore AcceptanceCriteria。"""

    @staticmethod
    def from_project(project: "Project") -> "AcceptanceCriteria":
        """从 Project 构建 AcceptanceCriteria。

        Args:
            project: Django Project 模型实例

        Returns:
            HiveCore AcceptanceCriteria 实例

        来源: /Users/prayer/yiju/agentscope/src/agentscope/ones/intent.py:42-48
        """
        from agentscope.ones.intent import AcceptanceCriteria

        # 收集所有决策的验收标准
        metrics: dict[str, float] = {"quality": 0.9}  # 默认质量要求 90%

        # 从 Project decisions 中提取验收标准 (如果字段存在)
        project_decisions = getattr(project, 'decisions', None)
        if project_decisions:
            for decision in project_decisions:
                # 决策中可能包含验收标准的阈值
                if decision.get("acceptance_threshold"):
                    metrics["quality"] = float(decision.get("acceptance_threshold", 0.9))

        # 生成描述
        criteria_descriptions = []
        project_reqs = getattr(project, 'requirements', None)
        if project_reqs:
            for req in project_reqs:
                if req.get("acceptance_criteria"):
                    criteria_descriptions.append(req.get("acceptance_criteria"))
                else:
                    # 默认验收标准
                    criteria_descriptions.append(f"- {req.get('description', '')}: 功能完整，代码可运行")

        description = "验收标准:\n" + "\n".join(criteria_descriptions) if criteria_descriptions else "生成可运行的代码"

        return AcceptanceCriteria(
            description=description,
            metrics=metrics,
            sla_version="v1",
        )


class IntentRequestAdapter:
    """将 Backend requirement 转换为 HiveCore IntentRequest。"""

    @staticmethod
    def from_requirement(
        requirement: str,
        project: "Project",
        user_id: str | None = None,
        artifact_type: str | None = None,
    ) -> "IntentRequest":
        """从 requirement 和 Project 构建 IntentRequest。

        Args:
            requirement: 用户需求文本
            project: Django Project 模型实例
            user_id: 用户 ID
            artifact_type: 产物类型 (web, api, mobile 等)

        Returns:
            HiveCore IntentRequest 实例

        来源: /Users/prayer/yiju/agentscope/src/agentscope/ones/intent.py:29-39
        """
        from agentscope.ones.intent import IntentRequest
        from agentscope.aa import Requirement

        # 构建 requirements 字典
        requirements: dict[str, Requirement] = {}

        # 从 project.requirements 构建 HiveCore Requirement (如果字段存在)
        project_reqs = getattr(project, 'requirements', None)
        if project_reqs:
            for idx, req_data in enumerate(project_reqs):
                req_id = req_data.get("id", f"REQ-{idx + 1:03d}")
                req_type = req_data.get("type", "backend")
                req_title = req_data.get("title", f"Requirement {idx + 1}")
                req_description = req_data.get("description", "")
                req_category = req_data.get("category", "")

                # 构造 HiveCore Requirement
                # 来源: agentscope/src/agentscope/aa/__init__.py 中的 Requirement 定义
                requirements[req_id] = Requirement(
                    type=req_type,
                    title=req_title,
                    description=req_description,
                    category=req_category,
                    notes=req_data.get("notes", ""),
                )
        else:
            # 如果没有结构化需求，创建一个默认需求
            requirements["REQ-001"] = Requirement(
                type="backend",
                title="Main Requirement",
                description=requirement,
                category="implementation",
                notes="",
            )

        # 构建 IntentRequest
        return IntentRequest(
            user_id=user_id or f"user-{project.id}",
            utterance=requirement,
            project_id=str(project.id),
            notes=project.description or "",
            artifact_type=artifact_type or getattr(project, 'artifact_type', None) or "web",
            requirements=requirements,
            sandbox_decision=None,  # 暂不使用 sandbox_decision
        )

    @staticmethod
    def build_acceptance_criteria(project: "Project") -> "AcceptanceCriteria":
        """构建 AcceptanceCriteria 的便捷方法。

        Args:
            project: Django Project 模型实例

        Returns:
            HiveCore AcceptanceCriteria 实例
        """
        return AcceptanceCriteriaAdapter.from_project(project)
