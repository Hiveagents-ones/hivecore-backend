# -*- coding: utf-8 -*-
"""ProjectMemory 适配器

将 Django Backend Project 同步到 HiveCore ProjectMemory。
"""
from typing import Any

from api.models import Project


class ProjectMemoryAdapter:
    """将 Backend Project 同步到 HiveCore ProjectMemory。"""

    @staticmethod
    def from_project(project: "Project", workspace_dir: str) -> "ProjectMemory":
        """从 Project 构建 ProjectMemory。

        Args:
            project: Django Project 模型实例
            workspace_dir: 工作目录路径

        Returns:
            HiveCore ProjectMemory 实例

        来源: /Users/prayer/yiju/agentscope/src/agentscope/ones/memory.py:64-112
        """
        from agentscope.ones.memory import (
            ProjectMemory,
            DecisionCategory,
        )

        memory = ProjectMemory(
            project_id=str(project.id),
            workspace_dir=workspace_dir,
        )

        # 同步 tech_stack 决策
        if project.tech_stack:
            for key, value in project.tech_stack.items():
                if isinstance(value, dict):
                    # 处理嵌套的 tech_stack 结构
                    for sub_key, sub_value in value.items():
                        memory.record_decision(
                            category=DecisionCategory.TECH_STACK,
                            key=f"{key}_{sub_key}",
                            value=str(sub_value),
                            description=f"Tech stack: {key} - {sub_key}",
                            made_by="system",
                            round_index=0,
                        )
                else:
                    memory.record_decision(
                        category=DecisionCategory.TECH_STACK,
                        key=key,
                        description=f"Tech stack: {key}",
                        value=str(value),
                        made_by="system",
                        round_index=0,
                    )

        # 同步 decisions 中的决策 (如果字段存在)
        project_decisions = getattr(project, 'decisions', None)
        if project_decisions:
            for decision in project_decisions:
                decision_type = decision.get("type", "architecture")
                decision_key = decision.get("key", "")
                decision_value = decision.get("value", "")
                decision_description = decision.get("description", "")

                # 映射 decision type 到 DecisionCategory
                category_map = {
                    "tech_stack": DecisionCategory.TECH_STACK,
                    "architecture": DecisionCategory.ARCHITECTURE,
                    "file_structure": DecisionCategory.FILE_STRUCTURE,
                    "api_design": DecisionCategory.API_DESIGN,
                    "component": DecisionCategory.COMPONENT,
                    "constraint": DecisionCategory.CONSTRAINT,
                    "dependency": DecisionCategory.DEPENDENCY,
                    "tooling": DecisionCategory.TOOLING,
                }
                category = category_map.get(decision_type, DecisionCategory.ARCHITECTURE)

                memory.record_decision(
                    category=category,
                    key=decision_key,
                    value=decision_value,
                    description=decision_description,
                    made_by="system",
                    round_index=0,
                )

        # 同步 conversations 中包含的决策 (如果字段存在)
        project_conversations = getattr(project, 'conversations', None)
        if project_conversations:
            for conv in project_conversations:
                # 从对话历史中提取决策记录
                if conv.get("role") == "assistant":
                    content = conv.get("content", "")
                    # 使用 ProjectMemory 的 parse_decisions_from_output 方法
                    memory.parse_decisions_from_output(
                        output=content,
                        agent_id=conv.get("agent_id", "unknown"),
                        round_index=0,
                    )

        return memory

    @staticmethod
    def sync_to_project(
        memory: "ProjectMemory",
        project: "Project",
    ) -> None:
        """将 ProjectMemory 中的决策同步回 Django Project。

        Args:
            memory: HiveCore ProjectMemory 实例
            project: Django Project 模型实例 (会被修改)
        """
        # 收集所有决策
        all_decisions = []

        for category_key, decision in memory._decisions.items():
            all_decisions.append({
                "type": decision.category.value,
                "key": decision.key,
                "value": decision.value,
                "description": decision.description,
                "made_by": decision.made_by,
                "round_index": decision.round_index,
            })

        # 更新 project.decisions (如果字段存在)
        if hasattr(project, 'decisions'):
            if project.decisions is None:
                project.decisions = []
            project.decisions.extend(all_decisions)
            project.save(update_fields=["decisions"])

    @staticmethod
    def get_context_for_prompt(project: "Project", workspace_dir: str) -> str:
        """获取用于 Agent 提示的项目上下文。

        Args:
            project: Django Project 模型实例
            workspace_dir: 工作目录路径

        Returns:
            格式化的上下文字符串
        """
        memory = ProjectMemoryAdapter.from_project(project, workspace_dir)
        return memory.get_context_for_prompt()
