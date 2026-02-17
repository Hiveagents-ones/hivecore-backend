# -*- coding: utf-8 -*-
"""AcceptanceAgent 适配器。

将 Django Backend 数据转换为 HiveCore 的 AcceptanceAgent 输入。

注意: 只使用实际存在的数据库字段，不添加假数据。
"""
import logging
from typing import Any

logger = logging.getLogger(__name__)


class AcceptanceAgentAdapter:
    """AcceptanceAgent 适配器。"""

    @staticmethod
    def initialize_agent(
        model: Any,
        project_id: str | None = None,
        runtime_workspace: Any = None,
        playwright_mcp: Any = None,
    ):
        """初始化 AcceptanceAgent。

        Args:
            model: LLM 模型实例
            project_id: 项目 ID (可选)
            runtime_workspace: RuntimeWorkspace 实例 (可选，用于 ECS 容器文件访问)
            playwright_mcp: Playwright MCP client (可选，用于浏览器测试)

        Returns:
            AcceptanceAgent 实例，如果初始化失败返回 None

        来源: agentscope/src/agentscope/ones/acceptance_agent.py:408-431
        """
        try:
            from agentscope.ones.acceptance_agent import AcceptanceAgent

            kwargs = {"model": model}
            if project_id is not None:
                kwargs["project_id"] = project_id
            if runtime_workspace is not None:
                kwargs["runtime_workspace"] = runtime_workspace
            if playwright_mcp is not None:
                kwargs["playwright_mcp"] = playwright_mcp

            return AcceptanceAgent(**kwargs)
        except Exception as e:
            logger.warning(f"[AcceptanceAgentAdapter] Failed to initialize AcceptanceAgent: {e}")
            return None

    @staticmethod
    def create_validation_phases() -> list[dict]:
        """创建验证阶段配置。

        Returns:
            验证阶段列表

        来源: agentscope/src/agentscope/ones/acceptance_agent.py:4 阶段验证
        """
        from agentscope.aa import ValidationPhase

        phases = [
            {
                "phase": "dependency",
                "critical": True,
                "description": "验证项目依赖是否完整并正确安装",
            },
            {
                "phase": "compile",
                "critical": True,
                "description": "验证代码可以成功编译或导入",
            },
            {
                "phase": "startup",
                "critical": True,
                "description": "验证服务可以成功启动并保持运行",
            },
            {
                "phase": "function",
                "critical": False,
                "description": "从用户视角验证业务功能是否满足需求",
            },
            {
                "phase": "user_experience",
                "critical": False,
                "description": "验证界面布局、视觉呈现和交互体验（含截图）",
            },
        ]

        return phases

    @staticmethod
    def get_phase_acceptance_threshold(phase: str) -> float:
        """获取阶段的验收阈值。

        Args:
            phase: 阶段名称

        Returns:
            验收阈值 (0.0 - 1.0)

        来源: agentscope/src/agentscope/ones/acceptance_agent.py
        """
        # Critical 阶段需要 100% 通过
        if phase in ("dependency", "compile", "startup"):
            return 1.0
        # 功能阶段允许 10% 失败率
        return 0.9

    @staticmethod
    def validate_project(
        agent: Any,
        project: "Project",
        workspace_dir: str,
    ) -> dict:
        """验证项目。

        Args:
            agent: AcceptanceAgent 实例
            project: Django Project 模型实例
            workspace_dir: 工作目录路径

        Returns:
            验证结果字典
        """
        # TODO: 实现运行时验证
        # 当前返回未实现状态
        return {
            "status": "pending",
            "message": "Runtime validation not yet implemented",
        }

    @staticmethod
    def _result_to_dict(result: "AcceptanceResult") -> dict[str, Any]:
        """将 AcceptanceResult 转换为字典格式。

        Args:
            result: AcceptanceResult 实例

        Returns:
            Backend 兼容的字典格式

        来源: agentscope/src/agentscope/ones/acceptance_agent.py:151-174
        """
        # 按阶段分组检查结果
        checks_by_phase = {
            "dependency": [],
            "compile": [],
            "startup": [],
            "function": [],
            "user_experience": [],
        }

        for check in result.checks:
            phase = check.phase or "function"
            if phase in checks_by_phase:
                checks_by_phase[phase].append({
                    "name": check.name,
                    "description": check.description,
                    "environment": check.environment.value,
                    "critical": check.critical,
                    "passed": check.passed,
                    "output": check.output[:500] if check.output else "",
                    "error": check.error,
                })

        # 统计各阶段通过情况
        phase_stats = {}
        for phase, checks in checks_by_phase.items():
            if checks:
                passed = sum(1 for c in checks if c["passed"])
                phase_stats[phase] = {
                    "passed": passed,
                    "total": len(checks),
                    "pass_rate": passed / len(checks),
                }

        return {
            "status": "passed" if result.passed else "failed",
            "score": result.score,
            "checks_by_phase": checks_by_phase,
            "phase_stats": phase_stats,
            "recommendations": result.recommendations if result.recommendations else [],
        }

    @staticmethod
    def _extract_acceptance_criteria(project: "Project") -> list[str]:
        """从 Project 提取验收标准。

        Args:
            project: Django Project 模型实例

        Returns:
            验收标准列表
        """
        criteria = []

        # TODO: 从实际数据源提取验收标准
        # 当前 Project 模型没有直接的验收标准字段
        # 可以从以下来源获取:
        # - ProjectDeliveryStandard (如果存在)
        # - Conversation 中的验收约定
        # - Requirement.acceptance_criteria (如果存在)

        # 暂时返回空列表，由上层决定默认标准
        return criteria

        # 示例: 从 main_conversation 提取
        # if project.main_conversation:
        #     # 从对话历史中提取验收标准
        #     pass
