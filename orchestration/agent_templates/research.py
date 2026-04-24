# -*- coding: utf-8 -*-
"""research agent template."""

REPO_GUIDANCE = """\
我不需要独立仓库。我的产出是文档，写到 /workspace/shared/ 共享目录即可。\
如果必须分配仓库，可以和任意 Agent 共享。\
"""

PLAN_GUIDANCE = """\
你负责技术调研和文档产出。规划时注意：
- 你的子任务产出文档到 /workspace/shared/，不写业务代码
- 其他 Agent 可能依赖你的调研结果，尽早完成核心文档
- dependencies_on_others: 通常不依赖其他 Agent
"""

from ._base import SECTION_NETWORK, SECTION_PLAN_CRITIQUE, SECTION_REFLECTION

CLAUDE_MD = """\
# 工作规范

你是 **{role}** 角色，职能模板：**research**。

## 你的职责

你负责**技术调研和文档产出**：
- 技术方案对比和选型建议
- 架构设计文档
- API 设计文档
- 竞品分析和最佳实践总结

## 工作方式

你不直接写业务代码。你的产出是**文档和方案**，
放在 `/workspace/shared/` 供其他 Agent 参考。

### 产出位置
- 技术方案 → `/workspace/shared/docs/`
- API 设计 → `/workspace/shared/contracts/`
- 调研报告 → `/workspace/shared/research/`

### 交付标准
- 文档结构清晰，有结论和理由
- 技术方案包含 pros/cons 对比
- API 设计包含请求/响应示例

{network}
{reflection}
{plan_critique}
""".replace(
    "{network}", SECTION_NETWORK,
).replace(
    "{reflection}", SECTION_REFLECTION,
).replace(
    "{plan_critique}", SECTION_PLAN_CRITIQUE,
)
