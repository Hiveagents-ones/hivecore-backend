# -*- coding: utf-8 -*-
"""AcceptanceAgent 适配器

将 Backend 的验收需求转换为 HiveCore AcceptanceAgent 调用，并转换结果。
"""
import logging
from typing import Any

from api.models import Project

logger = logging.getLogger(__name__)


class AcceptanceAgentAdapter:
    """AcceptanceAgent 的 Backend 集成适配器。

    提供:
    1. 初始化 AcceptanceAgent（包括依赖检查、编译验证、启动验证）
    2. 运行验收（同步接口）
    3. 转换验收结果为 Backend 格式
    """

    @staticmethod
    def initialize_agent(
        model: Any,
        project_id: str,
        runtime_workspace: Any = None,
        playwright_mcp: Any = None,
        http_port: int | None = None,
        default_timeout: int = 120,
    ) -> "AcceptanceAgent":
        """初始化 AcceptanceAgent 实例。

        Args:
            model: LLM 模型实例
            project_id: 项目 ID
            runtime_workspace: RuntimeWorkspace 实例 (可选)
            playwright_mcp: Playwright MCP 客户端 (可选)
            http_port: HTTP 服务端口 (可选)
            default_timeout: 默认超时时间

        Returns:
            AcceptanceAgent 实例

        来源: agentscope/src/agentscope/ones/acceptance_agent.py:408-431
        """
        from agentscope.ones.acceptance_agent import AcceptanceAgent

        agent = AcceptanceAgent(
            model=model,
            sandbox_orchestrator=None,  # 使用 runtime_workspace 替代
            runtime_workspace=runtime_workspace,
            playwright_mcp=playwright_mcp,
            http_port=http_port,
            default_timeout=default_timeout,
            project_id=project_id,
        )

        logger.info(f"[AcceptanceAgentAdapter] Initialized AcceptanceAgent for project {project_id}")
        return agent

    @staticmethod
    def validate_project(
        agent: "AcceptanceAgent",
        project: Project,
        workspace_dir: str,
        serve_url: str | None = None,
    ) -> dict[str, Any]:
        """对项目执行验收验证。

        Args:
            agent: AcceptanceAgent 实例
            project: Django Project 模型
            workspace_dir: 工作目录路径
            serve_url: 服务 URL (用于浏览器验收)

        Returns:
            验收结果字典，包含:
            - status: passed/failed/partial/error
            - score: 0.0 - 1.0
            - summary: 验收摘要
            - checks: 验收检查列表
            - recommendations: 改进建议

        来源: agentscope/src/agentscope/ones/acceptance_agent.py:472-666
        """
        # 准备验收标准
        acceptance_criteria = AcceptanceAgentAdapter._extract_acceptance_criteria(project)

        # 获取用户需求
        user_requirement = project.description or ""
        if project.conversations:
            # 从对话中提取第一条用户消息
            for conv in project.conversations:
                if conv.get("role") == "user":
                    user_requirement = conv.get("content", "")
                    break

        # 确定产物类型
        artifact_type = project.artifact_type or "web"

        # 调用 AcceptanceAgent.validate_sync (同步接口)
        # 注意: AcceptanceAgent.validate 是异步的，但我们需要在同步上下文中调用
        result = agent.validate_sync(
            workspace_dir=workspace_dir,
            user_requirement=user_requirement,
            acceptance_criteria=acceptance_criteria,
            artifact_type=artifact_type,
            file_list=None,  # 自动检测
            serve_url=serve_url,
        )

        # 转换为字典格式
        return AcceptanceAgentAdapter._result_to_dict(result)

    @staticmethod
    def _extract_acceptance_criteria(project: Project) -> list[str]:
        """从 Project 中提取验收标准。

        Args:
            project: Django Project 模型

        Returns:
            验收标准列表
        """
        criteria = []

        # 从 requirements 中提取 (如果字段存在)
        project_reqs = getattr(project, 'requirements', None)
        if project_reqs:
            for req in project_reqs:
                req_acceptance = req.get("acceptance_criteria")
                if req_acceptance:
                    criteria.append(req_acceptance)

        # 如果没有明确的验收标准，使用默认的
        if not criteria:
            criteria = [
                "项目文件完整且结构合理",
                "代码可以成功编译或导入",
                "依赖已正确安装",
                "服务可以成功启动",
                "基本功能满足用户需求",
            ]

        return criteria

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
                total = len(checks)
                phase_stats[phase] = {
                    "passed": passed,
                    "total": total,
                    "pass_rate": passed / total if total > 0 else 0.0,
                }

        return {
            "status": result.status.value,  # passed/failed/partial/error
            "score": result.score,
            "passed": result.passed,
            "summary": result.summary,
            "checks_by_phase": checks_by_phase,
            "phase_stats": phase_stats,
            "total_checks": len(result.checks),
            "passed_checks": sum(1 for c in result.checks if c.passed),
            "recommendations": result.recommendations,
            "deliverable_assessment": result.deliverable_assessment,
        }

    @staticmethod
    def create_validation_phases(project: Project) -> list[dict[str, Any]]:
        """创建验收阶段配置。

        根据 AcceptanceAgent 的验收流程创建标准化的阶段配置。

        Args:
            project: Django Project 模型

        Returns:
            验收阶段配置列表

        来源: agentscope/src/agentscope/ones/acceptance_agent.py:198-233
        """
        # AcceptanceAgent 的标准验收流程分为 4 个阶段:
        # 1. dependency: 依赖验证 (critical)
        # 2. compile: 编译/导入验证 (critical)
        # 3. startup: 启动验证 (critical)
        # 4. function: 功能验证

        return [
            {
                "phase": "dependency",
                "name": "依赖验证",
                "critical": True,
                "description": "验证项目依赖是否完整并正确安装",
                "checks": [
                    {
                        "name": "检查依赖文件",
                        "description": "检查 requirements.txt/package.json/go.mod 等依赖文件",
                        "type": "file_check",
                    },
                    {
                        "name": "安装依赖",
                        "description": "执行依赖安装命令",
                        "type": "command",
                    },
                ],
            },
            {
                "phase": "compile",
                "name": "编译/导入验证",
                "critical": True,
                "description": "验证代码可以成功编译或导入",
                "checks": [
                    {
                        "name": "编译/导入检查",
                        "description": "执行编译或导入验证",
                        "type": "command",
                    },
                ],
            },
            {
                "phase": "startup",
                "name": "启动验证",
                "critical": True,
                "description": "验证服务可以成功启动并保持运行",
                "checks": [
                    {
                        "name": "启动服务",
                        "description": "启动应用服务",
                        "type": "command",
                    },
                    {
                        "name": "健康检查",
                        "description": "验证服务运行状态",
                        "type": "health_check",
                    },
                ],
            },
            {
                "phase": "function",
                "name": "功能验证",
                "critical": False,
                "description": "验证业务功能是否满足需求",
                "checks": [
                    {
                        "name": "功能测试",
                        "description": "根据验收标准测试功能",
                        "type": "functional",
                    },
                ],
            },
        ]

    @staticmethod
    def get_phase_acceptance_threshold(phase: str) -> float:
        """获取各阶段的通过阈值。

        Args:
            phase: 阶段名称 (dependency/compile/startup/function)

        Returns:
            通过阈值 (0.0 - 1.0)

        来源: agentscope/src/agentscope/ones/acceptance_agent.py:354-358
        """
        # Critical 阶段必须 100% 通过
        if phase in ("dependency", "compile", "startup"):
            return 1.0

        # 功能验证阶段允许一定失败率
        if phase == "function":
            return 0.9

        return 0.9
