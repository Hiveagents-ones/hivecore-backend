# -*- coding: utf-8 -*-
"""HiveCore 适配器模块

将 Django Backend 模型转换为 HiveCore 所需的数据结构。
"""
from .intent import IntentRequestAdapter, AcceptanceCriteriaAdapter
from .memory import ProjectMemoryAdapter
from .report import ExecutionReportAdapter
from .acceptance import AcceptanceAgentAdapter
from .selection import AgentSelectionAdapter
from .taskgraph import TaskGraphAdapter

__all__ = [
    "IntentRequestAdapter",
    "AcceptanceCriteriaAdapter",
    "ProjectMemoryAdapter",
    "ExecutionReportAdapter",
    "AcceptanceAgentAdapter",
    "AgentSelectionAdapter",
    "TaskGraphAdapter",
]
