# -*- coding: utf-8 -*-
"""ExecutionReport 适配器

将 HiveCore ExecutionReport 转换为 Backend 期望的 dict 格式。
"""
from typing import Any

from execution.models import ExecutionRound


class ExecutionReportAdapter:
    """将 HiveCore ExecutionReport 转换为 Backend API 格式。"""

    @staticmethod
    def to_dict(
        report: "ExecutionReport",
        execution_round: ExecutionRound,
    ) -> dict[str, Any]:
        """将 ExecutionReport 转换为 Backend API 返回的字典格式。

        Args:
            report: HiveCore ExecutionReport 实例
            execution_round: Django ExecutionRound 实例

        Returns:
            Backend API 期望的结果字典格式

        来源: /Users/prayer/yiju/backend/execution/runner.py:277-285
        """
        # 构建 deliverables 字典
        deliverables: dict[str, str | None] = {}
        if report.deliverable:
            # 从 ArtifactDeliveryResult 中提取 deliverables
            # 来源: agentscope/src/agentscope/ones/artifacts.py 中的 ArtifactDeliveryResult
            if hasattr(report.deliverable, "artifacts"):
                for req_id, artifact_path in report.deliverable.artifacts.items():
                    deliverables[req_id] = str(artifact_path) if artifact_path else None

        # 构建 rounds 数据
        rounds_data = []

        # 从 plan 和 task_status 构建 round 结果
        if report.task_status:
            round_result = {
                "round_number": 1,  # HiveCore 可能有多轮，这里简化
                "results": [],
            }

            for node_id, status in report.task_status.items():
                # 获取对应的 requirement
                requirement = report.plan.requirement_map.get(node_id)
                req_type = getattr(requirement, "type", "unknown") if requirement else "unknown"
                req_desc = getattr(requirement, "description", "") if requirement else ""

                # 计算通过率 (简化逻辑)
                pass_ratio = 1.0 if status == "completed" else 0.0

                round_result["results"].append({
                    "requirement_id": node_id,
                    "requirement_type": req_type,
                    "requirement_description": req_desc,
                    "status": status,
                    "pass_ratio": pass_ratio,
                    "qa": {
                        "criteria": [],
                        "passed": status == "completed",
                    },
                })

            rounds_data.append(round_result)

        # 构建摘要
        summary_parts = []
        if rounds_data and rounds_data[0].get("results"):
            for item in rounds_data[0]["results"]:
                req_id = item.get("requirement_id", "")
                pass_ratio = item.get("pass_ratio", 0)
                summary_parts.append(f"Requirement {req_id}: {pass_ratio * 100:.0f}% passed")
        summary = "\n".join(summary_parts) if summary_parts else report.acceptance_result.summary if report.acceptance_result else ""

        # 从 KPIRecord 提取统计数据
        # 来源: agentscope/src/agentscope/ones/kpi.py 中的 KPIRecord
        total_tokens = 0
        total_cost = 0.0
        total_llm_calls = 0

        if hasattr(report.kpi, "token_cost_snapshot"):
            snapshot = report.kpi.token_cost_snapshot
            total_tokens = getattr(snapshot, "total_tokens", 0)
            total_cost = getattr(snapshot, "total_cost_usd", 0.0)

        if hasattr(report.kpi, "total_llm_calls"):
            total_llm_calls = report.kpi.total_llm_calls

        # 构建返回结果
        return {
            "status": "completed" if report.accepted else "failed",
            "summary": summary,
            "total_tokens": total_tokens,
            "total_cost": total_cost,
            "total_llm_calls": total_llm_calls,
            "deliverables": deliverables,
            "rounds": rounds_data,
            # 额外的 HiveCore 特有字段
            "project_id": report.project_id,
            "accepted": report.accepted,
            "kpi": {
                "baseline_cost": report.kpi.baseline_cost,
                "observed_cost": report.kpi.observed_cost,
                "cost_reduction": report.kpi.cost_reduction,
                "baseline_time": report.kpi.baseline_time,
                "observed_time": report.kpi.observed_time,
                "time_reduction": report.kpi.time_reduction,
            } if hasattr(report.kpi, "baseline_cost") else {},
            # 验收结果 (如果有)
            "acceptance_result": report.acceptance_result.to_dict() if report.acceptance_result else None,
            # Agent 输出 (用于调试)
            "agent_outputs": [
                {
                    "agent_id": output.agent_id,
                    "node_id": output.node_id,
                    "content": output.content[:500] if output.content else "",  # 截断避免过大
                    "success": output.success,
                }
                for output in report.agent_outputs
            ] if report.agent_outputs else [],
        }

    @staticmethod
    def update_execution_round(
        report: "ExecutionReport",
        execution_round: ExecutionRound,
    ) -> None:
        """将 ExecutionReport 的结果更新到 ExecutionRound。

        Args:
            report: HiveCore ExecutionReport 实例
            execution_round: Django ExecutionRound 实例 (会被修改)
        """
        from decimal import Decimal

        # 更新统计信息
        if hasattr(report.kpi, "token_cost_snapshot"):
            snapshot = report.kpi.token_cost_snapshot
            execution_round.total_tokens = getattr(snapshot, "total_tokens", 0)
            execution_round.total_cost_usd = Decimal(str(getattr(snapshot, "total_cost_usd", 0.0)))

        if hasattr(report.kpi, "total_llm_calls"):
            execution_round.total_llm_calls = report.kpi.total_llm_calls

        # 更新状态
        if report.accepted:
            execution_round.complete(summary="Execution completed successfully")
        else:
            execution_round.fail(error_message="Execution failed acceptance criteria")

        # 更新 summary
        if report.acceptance_result:
            execution_round.summary = report.acceptance_result.summary or execution_round.summary

        execution_round.save()
