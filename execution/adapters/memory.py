# -*- coding: utf-8 -*-
"""ProjectMemory 适配器。

将 Django Backend 数据与 HiveCore ProjectMemory 同步。

注意: 只使用实际存在的数据库字段，不添加假数据。
"""
import logging

logger = logging.getLogger(__name__)


class ProjectMemoryAdapter:
    """ProjectMemory 适配器。"""

    @staticmethod
    def from_project(
        project: "Project",
        workspace_dir: str | None = None,
    ) -> "ProjectMemory":
        """从 Project 构建 ProjectMemory。

        Args:
            project: Django Project 模型实例
            workspace_dir: 工作目录路径，用于持久化 ProjectMemory

        Returns:
            HiveCore ProjectMemory 实例

        来源: agentscope/src/agentscope/ones/memory.py:591-608
        """
        from agentscope.ones import ProjectMemory

        # 创建基础 ProjectMemory
        # 传入 workspace_dir 以启用持久化功能
        memory = ProjectMemory(
            project_id=str(project.id),
            workspace_dir=workspace_dir,
        )

        logger.info(
            f"[ProjectMemoryAdapter] Created ProjectMemory for project {project.id}, "
            f"workspace_dir={workspace_dir}"
        )

        # TODO: 从实际数据源同步决策记录
        # 可能的数据源:
        # - ProjectDecision 模型 (如果存在)
        # - Conversation 消息历史
        # - Agent 决策记录

        return memory

    @staticmethod
    def sync_to_project(memory: "ProjectMemory", project: "Project") -> None:
        """将 ProjectMemory 同步回 Project。

        Args:
            memory: HiveCore ProjectMemory 实例
            project: Django Project 模型实例
        """
        # TODO: 实现 Memory 到 Project 的同步
        # 需要决策数据存储在 Project 的哪个字段
        pass

    @staticmethod
    def get_context_for_prompt(project: "Project", workspace_dir: str) -> str:
        """获取用于 Agent 提示的项目上下文。

        Args:
            project: Django Project 模型实例
            workspace_dir: 工作目录路径

        Returns:
            项目上下文字符串
        """
        # 基础上下文，只使用实际数据
        context_parts = [
            f"Project: {project.name}",
            f"Description: {project.description or 'None'}",
            f"Status: {project.status}",
            f"Phase: {project.phase}",
        ]

        # TODO: 添加决策上下文 (如果有数据源)
        # TODO: 添加技术栈上下文 (如果有数据源)

        return "\n".join(context_parts)
