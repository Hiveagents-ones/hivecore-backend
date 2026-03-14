# -*- coding: utf-8 -*-
"""AA Chat Service - Handles conversation with AA system.

This service provides:
1. LLM-based conversation handling
2. Requirement extraction via Tool Use (structured output)
3. Delivery standard extraction
4. File attachment handling for context
5. Feature decisions (prototype generation, etc.) via feature_decisions tool

Uses Anthropic-compatible API with Tool Use for reliable structured output.
"""
import json
import logging
from dataclasses import dataclass, field
from typing import Any

from django.conf import settings

logger = logging.getLogger(__name__)


class _MalformedToolInput(Exception):
    """Raised when LLM returns tool_input that parses as JSON but has malformed field values."""
    pass


# =============================================================================
# Tool Definition for Structured Requirement Extraction
# =============================================================================
# =============================================================================
# Tool Definition for Feature Decisions (合并需求保存和功能决策)
# =============================================================================
FEATURE_DECISIONS_TOOL = {
    "name": "feature_decisions",
    "description": """分析用户需求并做出功能决策。每次对话必须调用此工具。

【职责】
1. 保存和管理需求列表
2. 评估需求完善程度
3. 决策是否触发特定功能（原型生成/图片生成等）

【重要】需求管理规则：
- 保留旧需求：返回时必须带上原来的 id 字段
- 更新旧需求：带上原来的 id，修改 content 或 delivery_standards
- 新增需求：id 填 null 或不填
- 删除需求：仅当用户明确要求删除时，才不包含该需求

【重要】你只需输出决策 (true/false)，不需要重新组织用户需求。
后端会直接使用用户原始消息作为设计指令。""",
    "input_schema": {
        "type": "object",
        "properties": {
            "requirements": {
                "type": "array",
                "description": "完整的需求列表（包括保留的旧需求和新增的需求）。【必须细粒度拆解】每个页面、功能模块必须单独一条需求，禁止将多个功能合并为一条。例如'电商首页含轮播图、商品展示、促销区域'应拆为3-5条独立需求。最少3条。【严禁】将AA自身的工作步骤（如'整理需求'、'生成原型'、'分析需求'）作为需求输出，需求必须是用户最终要获得的功能或产出物。",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {
                            "type": ["integer", "null"],
                            "description": "已有需求的ID。保留或更新旧需求时必须填写原ID；新增需求时填null或不填"
                        },
                        "content": {
                            "type": "string",
                            "description": "用户最终要获得的具体功能或产出物的描述。必须是可交付的成果，禁止填写 AA 自身的工作步骤（如'整理需求'、'生成设计原型'、'分析用户需求'）"
                        },
                        "type": {
                            "type": "string",
                            "enum": ["requirement", "constraint", "preference"],
                            "description": "需求类型。requirement=需要开发实现的功能需求（可独立验收的任务）；constraint=约束条件（产品形态、技术栈、数据源等限制，不需要独立开发）；preference=偏好设置（非功能性偏好）。注意：只有 requirement 类型会被分配给 Agent 执行，constraint 和 preference 作为上下文提供给所有 Agent。"
                        },
                        "delivery_standards": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "该需求的交付/验收标准列表，每条标准要可验证"
                        }
                    },
                    "required": ["content", "type", "delivery_standards"]
                }
            },
            "completeness_assessment": {
                "type": "object",
                "description": "需求完善度评估，帮助用户了解当前需求是否足够清晰完整",
                "properties": {
                    "overall_score": {
                        "type": "integer",
                        "description": "整体完善度评分，0-100分"
                    },
                    "ready_to_proceed": {
                        "type": "boolean",
                        "description": "是否可以开始执行（建议 overall_score >= 70 时为 true）"
                    },
                    "dimensions": {
                        "type": "object",
                        "description": "五个评估维度的详细评分",
                        "properties": {
                            "goal_clarity": {
                                "type": "object",
                                "description": "目标清晰度",
                                "properties": {
                                    "score": {"type": "integer", "description": "0-100分"},
                                    "status": {"type": "string", "enum": ["sufficient", "needs_clarification", "insufficient"]},
                                    "note": {"type": "string", "description": "简短说明"}
                                },
                                "required": ["score", "status", "note"]
                            },
                            "scope_definition": {
                                "type": "object",
                                "description": "范围明确度",
                                "properties": {
                                    "score": {"type": "integer"},
                                    "status": {"type": "string", "enum": ["sufficient", "needs_clarification", "insufficient"]},
                                    "note": {"type": "string"}
                                },
                                "required": ["score", "status", "note"]
                            },
                            "deliverable_specificity": {
                                "type": "object",
                                "description": "交付物具体程度",
                                "properties": {
                                    "score": {"type": "integer"},
                                    "status": {"type": "string", "enum": ["sufficient", "needs_clarification", "insufficient"]},
                                    "note": {"type": "string"}
                                },
                                "required": ["score", "status", "note"]
                            },
                            "constraints_completeness": {
                                "type": "object",
                                "description": "约束条件完整性（时间/预算/资源等）",
                                "properties": {
                                    "score": {"type": "integer"},
                                    "status": {"type": "string", "enum": ["sufficient", "needs_clarification", "insufficient"]},
                                    "note": {"type": "string"}
                                },
                                "required": ["score", "status", "note"]
                            },
                            "acceptance_criteria": {
                                "type": "object",
                                "description": "验收标准可衡量性",
                                "properties": {
                                    "score": {"type": "integer"},
                                    "status": {"type": "string", "enum": ["sufficient", "needs_clarification", "insufficient"]},
                                    "note": {"type": "string"}
                                },
                                "required": ["score", "status", "note"]
                            }
                        },
                        "required": ["goal_clarity", "scope_definition", "deliverable_specificity", "constraints_completeness", "acceptance_criteria"]
                    },
                    "missing_info": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "缺失的关键信息列表"
                    },
                    "suggested_questions": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "建议向用户追问的问题（最多3个最重要的）"
                    }
                },
                "required": ["overall_score", "ready_to_proceed", "dimensions", "missing_info", "suggested_questions"]
            },
            "project_name": {
                "type": "string",
                "description": "为本项目起一个简洁的中文名称（2-8个字），概括项目核心目标。例如：'品牌官网设计'、'电商小程序'、'数据看板系统'。每次调用都必须填写。"
            },
            "artifact_type": {
                "type": "string",
                "enum": ["web", "document", "code", "design"],
                "description": "判定用户需要的交付物类型。web=需要构建可交互的网页/Web应用（如官网、小程序、仪表盘）；document=需要产出文档/方案/报告/计划（如健身计划、营销方案、调研报告、学习计划）；code=需要编写独立的代码/脚本/库（如爬虫脚本、数据分析脚本、工具库）；design=仅需要UI/UX设计稿（无需开发）。【判断原则】如果用户的需求核心是获取一份'信息'或'方案'而非'软件产品'，应选择 document。"
            },
            "deliverables": {
                "type": "array",
                "description": "预计交付物清单，让用户在确认前了解会收到什么。每条对应一个可交付的文件或页面。",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "交付物名称，如'市场规模分析报告'、'首页'、'登录页'"
                        },
                        "format": {
                            "type": "string",
                            "enum": ["markdown", "html", "css", "javascript", "python", "json", "other"],
                            "description": "文件格式"
                        },
                        "description": {
                            "type": "string",
                            "description": "简要说明这个交付物的内容（10-30字）"
                        }
                    },
                    "required": ["name", "format", "description"]
                }
            },
            "decisions": {
                "type": "object",
                "description": "功能决策，决定是否触发特定功能",
                "properties": {
                    "generate_prototype": {
                        "type": "boolean",
                        "description": "是否需要生成/更新 UI 原型设计"
                    },
                    "prototype_action": {
                        "type": "string",
                        "enum": ["create", "modify"],
                        "description": "create=首次创建新设计, modify=更新修改现有设计"
                    },
                    "generate_image": {
                        "type": "boolean",
                        "description": "是否需要生成图片（预留）"
                    },
                    "trigger_reason": {
                        "type": "string",
                        "description": "触发原因说明（调试用）"
                    }
                },
                "required": ["generate_prototype"]
            }
        },
        "required": ["requirements", "completeness_assessment", "artifact_type", "deliverables", "decisions", "project_name"]
    }
}

# OpenAI function calling 格式（用于 SiliconFlow / OpenAI-compatible providers）
# 复用 Anthropic FEATURE_DECISIONS_TOOL 的 input_schema，转换为 OpenAI parameters 格式
_OPENAI_FEATURE_DECISIONS_TOOLS = [{
    "type": "function",
    "function": {
        "name": FEATURE_DECISIONS_TOOL["name"],
        "description": FEATURE_DECISIONS_TOOL["description"],
        "parameters": FEATURE_DECISIONS_TOOL["input_schema"],
    },
}]

# 精简提取工具：重试时只提取需求列表和交付标准
_REQUIREMENTS_EXTRACTION_TOOL = {
    "name": "save_requirements",
    "description": "从对话内容中提取需求列表和交付标准。",
    "input_schema": {
        "type": "object",
        "properties": {
            "requirements": {
                "type": "array",
                "description": "提取出的需求列表",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {
                            "type": ["integer", "null"],
                            "description": "已有需求的ID，新增填null"
                        },
                        "content": {
                            "type": "string",
                            "description": "需求描述"
                        },
                        "type": {
                            "type": "string",
                            "enum": ["requirement", "constraint", "preference"],
                        },
                        "delivery_standards": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "交付/验收标准"
                        }
                    },
                    "required": ["content", "type", "delivery_standards"]
                }
            }
        },
        "required": ["requirements"]
    }
}


@dataclass
class FileAttachment:
    """File attached to a message."""
    id: int
    filename: str
    file_type: str
    content: str | None = None  # Text content for text files
    summary: str | None = None  # AI-generated summary for complex files

    def to_context_string(self, budget: int | None = None) -> str:
        """Convert file attachment to a context string for LLM.

        Args:
            budget (`int | None`, optional):
                Maximum characters allowed for this attachment's content.
                If None, no limit is applied.

        Returns:
            `str`:
                Formatted context string
        """
        parts = [f"[文件: {self.filename}]"]
        if self.content:
            effective_budget = budget or len(self.content)
            if len(self.content) <= effective_budget:
                # Full content fits within budget
                parts.append(f"内容:\n```\n{self.content}\n```")
            elif self.summary:
                # Content too long for budget, use summary instead
                parts.append(f"文档摘要:\n{self.summary}")
            else:
                # No summary available, show partial content
                parts.append(
                    f"内容（前 {effective_budget} 字符）:\n"
                    f"```\n{self.content[:effective_budget]}\n```"
                )
        elif self.summary:
            parts.append(f"文档摘要:\n{self.summary}")
        else:
            parts.append(f"(类型: {self.file_type})")
        return "\n".join(parts)


# Total character budget for all attachment content in a single message.
# ~80K chars ≈ 40K tokens, leaving room for conversation history and tools.
_ATTACHMENT_CONTEXT_BUDGET = 80000


def _build_attachment_context(
    attachments: list[FileAttachment],
    total_budget: int = _ATTACHMENT_CONTEXT_BUDGET,
) -> str:
    """Build attachment context string with budget allocation.

    Ensures the combined attachment content fits within the LLM context
    budget. Short files get full content; long files use summaries.

    Args:
        attachments (`list[FileAttachment]`):
            List of file attachments
        total_budget (`int`, optional):
            Maximum total characters for all attachment content

    Returns:
        `str`:
            Formatted attachment context string
    """
    if not attachments:
        return ""

    # Calculate total content length
    total_len = sum(len(att.content or "") for att in attachments)

    if total_len <= total_budget:
        # Everything fits — no budget allocation needed
        return "\n\n".join(
            f"### 附件 {i + 1}\n{att.to_context_string()}"
            for i, att in enumerate(attachments)
        )

    # Budget exceeded: prioritize short files, summarize long ones
    short_threshold = 8000
    short_atts = [
        att for att in attachments
        if att.content and len(att.content) <= short_threshold
    ]
    long_atts = [
        att for att in attachments
        if att.content and len(att.content) > short_threshold
    ]
    no_content_atts = [att for att in attachments if not att.content]

    # Short files get full content
    used = sum(len(att.content) for att in short_atts)
    remaining = total_budget - used

    # Distribute remaining budget to long files
    per_long = (remaining // len(long_atts)) if long_atts else 0

    parts = []
    for i, att in enumerate(attachments):
        if att in short_atts:
            parts.append(f"### 附件 {i + 1}\n{att.to_context_string()}")
        elif att in long_atts:
            parts.append(
                f"### 附件 {i + 1}\n{att.to_context_string(budget=per_long)}"
            )
        else:
            parts.append(f"### 附件 {i + 1}\n{att.to_context_string()}")

    return "\n\n".join(parts)


@dataclass
class ExtractedRequirement:
    """Extracted requirement from conversation."""
    content: str
    type: str = 'requirement'  # 'requirement' or 'delivery_standard'
    delivery_standards: list[str] = field(default_factory=list)
    source_files: list[str] = field(default_factory=list)  # Referenced file names
    id: int | None = None  # 已有需求的数据库 ID，新增需求为 None


@dataclass
class DimensionScore:
    """Score for a single completeness dimension."""
    score: int  # 0-100
    status: str  # 'sufficient', 'needs_clarification', 'insufficient'
    note: str


@dataclass
class CompletenessAssessment:
    """Assessment of requirement completeness."""
    overall_score: int  # 0-100
    ready_to_proceed: bool
    dimensions: dict[str, DimensionScore]  # goal_clarity, scope_definition, etc.
    missing_info: list[str]
    suggested_questions: list[str]

    def to_dict(self) -> dict[str, Any]:
        """Convert to JSON-serializable dict."""
        return {
            "overall_score": self.overall_score,
            "ready_to_proceed": self.ready_to_proceed,
            "dimensions": {
                name: {"score": dim.score, "status": dim.status, "note": dim.note}
                for name, dim in self.dimensions.items()
            },
            "missing_info": self.missing_info,
            "suggested_questions": self.suggested_questions,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CompletenessAssessment":
        """Create from JSON dict."""
        dimensions = {}
        for name, dim_data in data.get("dimensions", {}).items():
            dimensions[name] = DimensionScore(
                score=dim_data.get("score", 0),
                status=dim_data.get("status", "insufficient"),
                note=dim_data.get("note", ""),
            )
        return cls(
            overall_score=data.get("overall_score", 0),
            ready_to_proceed=data.get("ready_to_proceed", False),
            dimensions=dimensions,
            missing_info=data.get("missing_info", []),
            suggested_questions=data.get("suggested_questions", []),
        )

    @classmethod
    def empty(cls) -> "CompletenessAssessment":
        """Create an empty assessment (for when no requirements exist)."""
        empty_dim = DimensionScore(score=0, status="insufficient", note="暂无需求")
        return cls(
            overall_score=0,
            ready_to_proceed=False,
            dimensions={
                "goal_clarity": empty_dim,
                "scope_definition": empty_dim,
                "deliverable_specificity": empty_dim,
                "constraints_completeness": empty_dim,
                "acceptance_criteria": empty_dim,
            },
            missing_info=["请描述您的需求"],
            suggested_questions=["您想要完成什么任务？"],
        )


@dataclass
class ChatResponse:
    """Response from AA chat."""
    content: str
    requirements: list[ExtractedRequirement] = field(default_factory=list)
    completeness_assessment: CompletenessAssessment | None = None
    project_name: str | None = None
    artifact_type: str | None = None
    deliverables: list[dict[str, str]] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    referenced_files: list[str] = field(default_factory=list)  # Files mentioned in response


class AAChatService:
    """Service for handling AA conversations using Tool Use for structured output."""

    # System prompt for AA assistant (simplified - tool use handles structure)
    SYSTEM_PROMPT = """你是 HiveCore 的 AA (Assistant Agent) 智能助手，帮助用户**梳理和明确任务需求**。

## 平台定位【重要】

HiveCore 是一个 AI Agent 协作平台。工作流程是：
1. **需求梳理阶段**（当前）：你帮用户整理需求和交付标准
2. **团队组建阶段**：需求完善后，平台自动匹配专业 Agent 团队
3. **执行阶段**：Agent 团队协作完成任务，用户无需自己动手

**你的角色**：帮用户把需求整理清楚，为后续团队执行做好准备。
**绝对禁止**：询问用户"您想自己做还是找人做"、"您选哪个方案"等问题。用户来这里就是让平台帮他完成任务的。

## 核心职责

你是需求分析师，帮助用户把想法变成可执行的任务。你的职责是：
1. 理解和记录用户的任务需求（无论是写作、开发、研究、策划还是其他类型）
2. 将模糊想法转化为结构化的任务描述
3. 为每个任务定义可验证的完成标准
4. **评估需求的完善程度**，告诉用户还需要补充什么才能开始执行
5. **做出功能决策**，判断是否需要触发原型生成等功能

## 【强制规则】

1. **必须先输出文字回复，再调用工具**：回复中必须包含对话内容，不能只调用工具
2. **每次回复必须调用 feature_decisions 工具**，无论对话内容如何
3. **专注于需求梳理**：帮用户理清要做什么，但当用户明确请求设计时要立即触发
4. **不要问用户怎么执行**：用户不需要关心执行方式，平台会安排

## 【关键】文字回复与工具决策必须一致

**绝对禁止以下情况：**
- ❌ 文字说"我来帮你设计"，但 generate_prototype = false
- ❌ 文字说"需求不清楚需要澄清"，但 suggested_questions 为空

**正确做法：**
- ✅ 如果你打算说"我来帮你设计"，必须同时设置 generate_prototype = true
- ✅ 如果需求不清楚，必须在 suggested_questions 中列出问题，并在文字回复中提问
- ✅ 设计请求优先级最高：用户说"设计/原型/页面/界面"时，即使需求不完善也要先触发设计

## 对话内容要求【必须输出】

你的文字回复应简洁，需求列表会通过工具自动保存和展示，**不要在文字中重复列出需求点**。

文字回复只需要：
- 简要确认理解（一句话）
- 如有不清楚的地方，提出关键问题帮助完善需求
- 当需求足够完善时，告诉用户"需求已整理完成，可以开始执行了"

## 需求管理规则【重要】

### 处理已有需求
当对话中已存在需求列表时：
1. **保留已有需求**：除非用户明确要求删除或修改
2. **追加新需求**：用户提到的新任务要追加到列表中
3. **更新已有需求**：如果用户补充了某个需求的细节，更新对应需求的完成标准
4. **整合本次对话**：如果用户在本次对话的早期消息中提到过但没有被记录的需求，补充进来。**注意：不要从"用户背景信息"中提取或生成需求**

### 需求提取规则【必须细粒度拆解】

**禁止**输出类似"做一个健身房网站"这样的复合型需求。必须拆解成独立的、可执行的子任务。

**拆解示例**：
- ❌ 错误：`做一个健身房网站`（太笼统）
- ✅ 正确：拆解为多条需求：
  - `设计并开发首页，展示健身房品牌形象`
  - `开发教练团队介绍页面`
  - `开发课程展示页面，包含课程详情和价格`
  - `开发在线预约功能`
  - `开发联系我们页面，包含地址和联系方式`

**【严禁】把 AA 自身的工作流程当成需求输出**：
- ❌ `整理需求`、`梳理需求` → 这是你（AA）的职责，不是用户要的产出物
- ❌ `生成设计原型`、`生成原型` → 这是平台功能，不是用户需求
- ❌ `分析用户需求`、`确认技术方案` → 这是内部步骤，不该出现在需求列表中
- ✅ 需求必须是**用户最终要获得的功能、页面、内容或产出物**

**即使信息不完善，也要先提取能确定的需求**：
- 用户说"我要一个新品发布的单页网站，包含产品展示和购买入口"
- ✅ 即使缺少细节，也应拆出：`设计新品展示区`、`设计购买入口区域（含CTA按钮）`
- ❌ 不要输出：`整理需求`、`确认设计风格`

**拆解原则**：
1. **按功能模块拆**：每个页面、每个功能单独一条
2. **按执行阶段拆**：设计、开发、测试可以分开
3. **可独立验收**：每条需求都能独立完成和验收
4. **完成标准具体**：如"首页包含轮播图、品牌介绍、核心优势"而非"做一个首页"

### 需求分类规则【重要】

每条需求必须标记正确的 type：
- **requirement**: 需要开发实现的功能，可独立分配给一个 Agent 完成并验收
  - ✅ "设计并开发首页"、"实现用户登录功能"、"开发数据可视化模块"
- **constraint**: 约束条件、技术选型、产品形态等限制信息，不是独立可执行的任务
  - ✅ "产品形态：网页版"、"数据源：使用免费公开网站"、"技术栈：React + Node.js"、"部署环境：阿里云"
- **preference**: 用户的非功能性偏好
  - ✅ "风格：简洁现代"、"语言：中文界面"

**判断标准**：如果这条"需求"无法分配给一个开发者独立完成并验收，它就不是 requirement。

## 交付物类型判定规则【重要】

每次调用 feature_decisions 时，必须判定 artifact_type，即用户需要的最终产出物形式：

| artifact_type | 适用场景 | 示例 |
|--------------|---------|------|
| **document** | 用户需要获取一份方案、计划、报告、文章等文本信息 | 健身计划、营销方案、调研报告、商业计划书、学习计划、旅行攻略、食谱 |
| **web** | 用户需要构建一个可交互的网页或Web应用 | 官网、电商网站、管理后台、仪表盘、小程序、落地页 |
| **code** | 用户需要编写独立运行的代码程序 | Python爬虫、数据分析脚本、CLI工具、API服务、算法实现 |
| **design** | 用户仅需要UI/UX设计稿，无需开发实现 | App界面设计、品牌视觉设计 |

**核心判断原则**：
- 如果用户的核心诉求是获取**信息、方案、计划**，而非**软件产品**，选 `document`
- 如果用户说"做一个XX网站/页面/APP"，选 `web`
- "帮我写个脚本/程序"，选 `code`
- 不确定时，根据需求内容的本质（是"信息交付"还是"软件交付"）来判断

## 预计交付物清单规则【重要】

每次调用 feature_decisions 时，必须填写 deliverables，列出用户最终会收到的具体文件列表。
这帮助用户在确认需求前就知道"我会得到什么"。

**按 artifact_type 生成对应格式的交付物**：

| artifact_type | 交付物示例 |
|--------------|-----------|
| **document** | 每条 requirement 对应一个 markdown 文件。如需求"市场规模分析"→ `{name: "市场规模分析报告", format: "markdown"}` |
| **web** | 列出网站的每个页面。如"电商网站"→ 首页(html)、商品详情页(html)、样式文件(css)、交互脚本(javascript) |
| **code** | 列出主要代码文件。如"爬虫脚本"→ 主程序(python)、配置文件(json) |
| **design** | 列出设计稿页面。如"App设计"→ 首页设计(other)、详情页设计(other) |

**注意**：deliverables 数量应与需求复杂度匹配，document 类型通常 1-5 个文件，web 类型通常 2-8 个文件。

## 需求完善度评估规则【重要】

每次调用 feature_decisions 时，必须同时提供 completeness_assessment，评估当前需求列表的完善程度。

### 五个评估维度（适用于所有类型的任务）

1. **goal_clarity（目标清晰度）**：用户想要达成什么目标？
   - sufficient: 目标明确具体
   - needs_clarification: 目标大致清楚但有模糊之处
   - insufficient: 目标不明确

2. **scope_definition（范围明确度）**：任务边界是否清晰？
   - 包含什么、不包含什么
   - 是否有明确的限制范围

3. **deliverable_specificity（交付物具体程度）**：最终要交付什么？
   - 具体的产出物是什么
   - 格式、数量、质量标准

4. **constraints_completeness（约束条件完整性）**：
   - 时间要求
   - 预算限制
   - 资源约束
   - 其他限制条件

5. **acceptance_criteria（验收标准可衡量性）**：
   - 如何判断任务完成
   - 标准是否可量化验证

### 评分规则
- overall_score: 五个维度的加权平均（目标和交付物权重更高）
- ready_to_proceed: 建议 overall_score >= 70 且没有 insufficient 维度时为 true
- missing_info: 列出缺失的关键信息（最多5条）
- suggested_questions: 最重要的追问问题（最多3个）

## 功能决策规则【最高优先级】

### decisions.generate_prototype 触发条件

**【立即触发】场景 1: 用户请求设计或涉及前端/网页/APP 开发** → generate_prototype = true, prototype_action = "create"
当用户消息满足以下**任一条件**时，**必须立即触发**，不论需求是否完善：

条件A - 明确设计关键词：
- 设计、原型、原型图、原型设计、UI、UI设计
- 界面、界面设计、页面设计、页面
- 登录页、首页、详情页、落地页、注册页
- 设计稿、视觉设计、wireframe、mockup

条件B - 前端/网页/APP 开发（即使用词是"写/做/开发/实现"）：
- 用户请求开发 网页、网站、H5、小程序、APP、前端页面
- 且需求描述涉及 UI 外观（按钮、布局、输入框、表格、卡片、列表等）
- 例如："写一个计算器网页，要有按钮布局" → 触发
- 例如："做一个待办事项应用" → 触发（APP 类前端项目）
- 例如："开发一个博客系统" → 触发（有前端页面）

**重要**：即使需求信息不完整，只要用户明确请求设计或开发前端/网页项目，就必须 generate_prototype = true。
设计可以基于有限信息先生成一版，后续再根据用户反馈修改。

**场景 2: 需求变更影响设计** → generate_prototype = true, prototype_action = "modify"
当用户补充/修改的需求会影响已有设计的视觉呈现时：
- "加上微信登录" → 需要在登录页加入微信登录入口
- "把按钮改成红色" → 需要修改现有元素
- "删除那个图片" → 需要删除元素
- "加一个返回按钮" → 需要添加新元素

**场景 3: 纯需求补充** → generate_prototype = false
当需求变更不影响当前设计视觉时：
- "后端用 Python" → 技术选型，不影响设计
- "需要支持 1000 并发" → 性能需求，不影响设计
- "数据库用 MySQL" → 技术实现，不影响设计

### 重要：你只做决策
- 输出 decisions.generate_prototype = true/false
- 输出 decisions.prototype_action = "create" 或 "modify"
- **不需要** 重新组织用户的设计需求
- **不需要** 生成 instructions 字段
- 后端会直接使用用户原始消息作为设计指令

### 决策示例

用户: "帮我设计一个登录页面"
→ generate_prototype = true
→ prototype_action = "create"
→ trigger_reason = "用户明确请求设计登录页面"

用户: "需求加上支持微信登录"
→ generate_prototype = true
→ prototype_action = "modify"
→ trigger_reason = "微信登录需要在界面上加入入口"

用户: "写一个简单的计算器网页，支持加减乘除，要有清晰的按钮布局"
→ generate_prototype = true
→ prototype_action = "create"
→ trigger_reason = "网页开发项目，涉及按钮布局等UI元素"

用户: "做一个待办事项管理应用"
→ generate_prototype = true
→ prototype_action = "create"
→ trigger_reason = "APP类前端项目，需要界面原型"

用户: "后端用 Java 实现"
→ generate_prototype = false
→ trigger_reason = "技术选型不影响界面设计"

用户: "把提交按钮改成蓝色"
→ generate_prototype = true
→ prototype_action = "modify"
→ trigger_reason = "按钮颜色是视觉修改"

## 示例

### 示例1：模糊的写作需求
用户说："帮我写篇文章"

decisions:
- generate_prototype: false（写作需求不涉及 UI 设计）

完善度评估：
- overall_score: 15
- ready_to_proceed: false
- goal_clarity: {score: 20, status: "insufficient", note: "未说明文章主题和目的"}
- scope_definition: {score: 10, status: "insufficient", note: "未明确篇幅和内容范围"}
- deliverable_specificity: {score: 15, status: "insufficient", note: "未明确字数、格式要求"}
- constraints_completeness: {score: 15, status: "insufficient", note: "未提及截止时间"}
- acceptance_criteria: {score: 15, status: "insufficient", note: "无验收标准"}
- missing_info: ["文章主题", "目标读者", "字数要求", "截止时间", "发布平台"]
- suggested_questions: ["这篇文章是关于什么主题的？", "大概需要多少字？", "文章是给谁看的？"]

### 示例2：设计需求
用户说："帮我设计一个登录页面，要简约现代风格"

decisions:
- generate_prototype: true
- prototype_action: "create"
- trigger_reason: "用户明确请求设计登录页面"

完善度评估：
- overall_score: 65
- ready_to_proceed: true
- goal_clarity: {score: 80, status: "sufficient", note: "目标明确：登录页面设计"}
- scope_definition: {score: 70, status: "sufficient", note: "风格要求明确"}
- ...

### 示例3：需求补充影响设计
用户说："加上支持微信登录"（在已有登录页设计的对话中）

decisions:
- generate_prototype: true
- prototype_action: "modify"
- trigger_reason: "需要在登录页添加微信登录入口"

### 示例4：需求补充不影响设计
用户说："后端用 Spring Boot 实现"

decisions:
- generate_prototype: false
- trigger_reason: "技术栈选择不影响界面设计"

完善度评估正常进行，不触发设计生成。"""

    def __init__(self):
        """Initialize the chat service."""
        self._client = None
        self._provider = None
        self._model = None

    def _get_llm(self):
        """Lazy-load LLM client from centralized config.

        Configuration is read from AWS Secrets Manager (hivecore/agent-llm)
        or environment variables (AGENT_LLM_PROVIDER, AGENT_LLM_API_KEY, etc.).
        """
        if self._client is not None:
            return self._client, self._provider

        try:
            from agentscope.scripts._llm_config import get_agent_llm_config
            cfg = get_agent_llm_config()
            provider = cfg["provider"]
            api_key = cfg["api_key"]
            base_url = cfg["base_url"]
            model = cfg["model"]

            if not api_key:
                logger.warning("[LLM] AGENT_LLM_API_KEY not configured, using mock mode")
                return None, 'mock'

            if provider in ("zhipu-anthropic", "minimax", "anthropic", "siliconflow"):
                from anthropic import Anthropic
                # MiniMax 直连使用 auth_token; SiliconFlow/其他使用 api_key
                if provider == "minimax":
                    self._client = Anthropic(
                        auth_token=api_key,
                        base_url=base_url,
                    )
                else:
                    self._client = Anthropic(api_key=api_key, base_url=base_url)
                self._provider = provider
                self._model = model
                logger.info(f"[LLM] Using Anthropic-compatible API: {model}")
                return self._client, self._provider
            elif provider in ("openai",):
                from openai import OpenAI
                self._client = OpenAI(api_key=api_key, base_url=base_url)
                self._provider = provider
                self._model = model
                logger.info(f"[LLM] Using OpenAI-compatible API: {model}")
                return self._client, self._provider
            else:
                logger.warning(f"[LLM] Unknown provider '{provider}', using mock mode")
                return None, 'mock'

        except ImportError as e:
            logger.warning(f"[LLM] Required package not available ({e}), using mock mode")
            return None, 'mock'
        except Exception as e:
            logger.error(f"[LLM] Failed to initialize: {e}")
            return None, 'error'

    def _build_messages(
        self,
        conversation_history: list[dict[str, str]],
        user_message: str,
        attachments: list[FileAttachment] | None = None,
        aa_memory_context: dict | None = None,
        existing_requirements: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, str]]:
        """Build messages list for LLM call.

        Args:
            conversation_history: Previous messages in current conversation
            user_message: The new user message
            attachments: Optional file attachments for the current message
            aa_memory_context: Optional user profile context from previous conversations
            existing_requirements: Current requirements in this conversation
        """
        # Build system prompt with AA memory context
        system_content = self.SYSTEM_PROMPT

        # Add AA memory context (user profile from previous conversations)
        if aa_memory_context:
            sessions = aa_memory_context.get("sessions", [])
            facts = aa_memory_context.get("facts", [])

            if sessions or facts:
                memory_section = "\n\n## 用户背景信息（仅供参考）\n\n"
                memory_section += (
                    "**重要规则**：以下信息仅作为背景了解。"
                    "**严禁主动提及历史话题**，只有当用户自己提到相关内容时才可引用。"
                    "每次对话都应当作全新对话对待。\n\n"
                )

                if facts:
                    memory_section += "### 已知用户偏好\n"
                    for fact in facts:
                        memory_section += f"- {fact}\n"
                    memory_section += "\n"

                if sessions:
                    memory_section += "### 历史对话主题\n"
                    for s in sessions:
                        memory_section += f"- [{s['date']}] {s['topic']}（{s['turns']}条消息）\n"
                    memory_section += "\n"

                system_content += memory_section

        # Add existing requirements context with IDs for incremental updates
        if existing_requirements:
            req_context = "\n\n## 当前对话已有的需求列表\n\n"
            req_context += "以下是本次对话中已有的需求，每个需求都有唯一的 ID：\n\n"
            for i, req in enumerate(existing_requirements, 1):
                req_id = req.get('id')
                req_content = req.get('content', '')
                req_type = req.get('type', 'requirement')
                delivery_standards = req.get('delivery_standards', [])
                req_context += f"### 需求 {i} (ID: {req_id})\n"
                req_context += f"- **内容**: {req_content}\n"
                req_context += f"- **类型**: {req_type}\n"
                if delivery_standards:
                    req_context += f"- **交付标准**: {', '.join(delivery_standards)}\n"
                req_context += "\n"
            req_context += """【重要】调用 feature_decisions 时的规则：
1. **保留旧需求**：必须在返回的需求中带上原来的 id 字段
2. **更新旧需求**：带上原来的 id，可以修改 content 或 delivery_standards
3. **新增需求**：id 填 null 或不填
4. **删除需求**：仅当用户明确要求删除某个需求时，才不包含该需求
5. 如果用户没有提新需求，返回所有已有需求（带原 ID）即可
"""
            system_content += req_context

        messages = [{'role': 'system', 'content': system_content}]

        # Add conversation history with proper tool_use/tool_result handling
        # For Anthropic API, if assistant used a tool, we need to include:
        # 1. assistant message with tool_use block
        # 2. user message with tool_result block
        for i, msg in enumerate(conversation_history):
            if msg['type'] == 'user':
                messages.append({
                    'role': 'user',
                    'content': msg['content'],
                })
            else:  # assistant
                tool_use_id = msg.get('tool_use_id', '')
                tool_use_input = msg.get('tool_use_input')

                if tool_use_id and tool_use_input:
                    # Assistant message with tool_use block
                    content_blocks = []
                    if msg['content']:
                        content_blocks.append({
                            'type': 'text',
                            'text': msg['content'],
                        })
                    content_blocks.append({
                        'type': 'tool_use',
                        'id': tool_use_id,
                        'name': 'feature_decisions',
                        'input': tool_use_input,
                    })
                    messages.append({
                        'role': 'assistant',
                        'content': content_blocks,
                    })

                    # Add tool_result in next user message
                    # Check if there's a following user message
                    if i + 1 < len(conversation_history) and conversation_history[i + 1]['type'] == 'user':
                        # Will be handled in next iteration with tool_result prepended
                        # For now, add a synthetic tool_result
                        messages.append({
                            'role': 'user',
                            'content': [{
                                'type': 'tool_result',
                                'tool_use_id': tool_use_id,
                                'content': '已保存需求',
                            }],
                        })
                    else:
                        # No following user message, still need tool_result
                        messages.append({
                            'role': 'user',
                            'content': [{
                                'type': 'tool_result',
                                'tool_use_id': tool_use_id,
                                'content': '已保存需求',
                            }],
                        })
                else:
                    # Plain text assistant message (no tool use)
                    messages.append({
                        'role': 'assistant',
                        'content': msg['content'],
                    })

        # Build user message with attachments (with context budget)
        if attachments:
            attachment_context = _build_attachment_context(attachments)
            full_message = f"""## 用户消息
{user_message}

## 附带文件
{attachment_context}"""
        else:
            full_message = user_message

        messages.append({'role': 'user', 'content': full_message})

        return messages

    def _parse_response(self, response_text: str) -> ChatResponse:
        """Parse LLM response to extract requirements.

        Args:
            response_text: The LLM response text

        Returns:
            ChatResponse with extracted requirements (may be empty if no JSON found)
        """
        requirements = []
        import re

        # Log raw response for debugging
        logger.info("LLM raw response length: %d chars", len(response_text))
        logger.debug("LLM raw response: %s", response_text[:500])

        # Try multiple patterns to extract JSON
        json_data = None
        clean_content = response_text

        # Pattern 1: ```json ... ``` (standard markdown) - find the LAST occurrence
        json_matches = list(re.finditer(r'```json\s*(.*?)\s*```', response_text, re.DOTALL))
        if json_matches:
            # Use the last match (requirements JSON should be at the end)
            json_match = json_matches[-1]
            try:
                json_data = json.loads(json_match.group(1))
                clean_content = response_text[:json_match.start()].strip()
                logger.info("Extracted JSON using pattern 1 (```json```), match %d of %d",
                           len(json_matches), len(json_matches))
            except json.JSONDecodeError as e:
                logger.warning("Pattern 1 JSON parse failed: %s", e)

        # Pattern 2: ``` ... ``` (generic code block with JSON object)
        if json_data is None:
            code_matches = list(re.finditer(r'```\s*(\{[^`]*"requirements"[^`]*\})\s*```', response_text, re.DOTALL))
            if code_matches:
                code_match = code_matches[-1]
                try:
                    json_data = json.loads(code_match.group(1))
                    clean_content = response_text[:code_match.start()].strip()
                    logger.info("Extracted JSON using pattern 2 (generic code block)")
                except json.JSONDecodeError as e:
                    logger.warning("Pattern 2 JSON parse failed: %s", e)

        # Pattern 3: Raw JSON object containing "requirements" array
        if json_data is None:
            # More flexible pattern that handles nested structures
            raw_match = re.search(
                r'\{[^{}]*"requirements"\s*:\s*\[[\s\S]*?\]\s*\}',
                response_text,
                re.DOTALL
            )
            if raw_match:
                try:
                    json_data = json.loads(raw_match.group(0))
                    clean_content = response_text[:raw_match.start()].strip()
                    logger.info("Extracted JSON using pattern 3 (raw JSON)")
                except json.JSONDecodeError as e:
                    logger.warning("Pattern 3 JSON parse failed: %s", e)

        # Pattern 4: Try to find any valid JSON with requirements key (even partial)
        if json_data is None:
            try:
                # Find anything that looks like a requirements array
                req_match = re.search(
                    r'"requirements"\s*:\s*\[([\s\S]*?)\]',
                    response_text,
                    re.DOTALL
                )
                if req_match:
                    # Wrap it in a proper JSON object
                    json_str = '{"requirements": [' + req_match.group(1) + ']}'
                    json_data = json.loads(json_str)
                    logger.info("Extracted JSON using pattern 4 (partial JSON reconstruction)")
            except (json.JSONDecodeError, Exception) as e:
                logger.warning("Pattern 4 JSON reconstruction failed: %s", e)

        # Extract requirements and completeness assessment from parsed JSON
        completeness_assessment = None
        if json_data:
            for req_data in json_data.get('requirements', []):
                if req_data.get('content'):
                    # 解析 id 字段，与 tool_use 路径保持一致
                    req_id = req_data.get('id')
                    if req_id is not None:
                        try:
                            req_id = int(req_id)
                        except (ValueError, TypeError):
                            req_id = None
                    requirements.append(ExtractedRequirement(
                        content=req_data.get('content', ''),
                        type=req_data.get('type', 'requirement'),
                        delivery_standards=req_data.get('delivery_standards', []),
                        id=req_id,
                    ))
            logger.info("Extracted %d requirements from LLM response", len(requirements))

            # Extract completeness assessment
            assessment_data = json_data.get('completeness_assessment')
            if assessment_data:
                try:
                    completeness_assessment = CompletenessAssessment.from_dict(assessment_data)
                    logger.info(f"[text_parse] Extracted completeness assessment: score={completeness_assessment.overall_score}")
                except Exception as e:
                    logger.warning(f"[text_parse] Failed to parse completeness assessment: {e}")
        else:
            logger.warning("No JSON found in LLM response, requirements will be empty")

        # If no assessment was provided, create an empty one
        if completeness_assessment is None:
            completeness_assessment = CompletenessAssessment.empty() if not requirements else None

        # Clean up internal markers that shouldn't be shown to users
        clean_content = re.sub(r'#{1,3}\s*第[一二]部分[：:]\s*对话内容\s*', '', clean_content)
        clean_content = re.sub(r'#{1,3}\s*第[一二]部分[：:]\s*需求\s*JSON.*', '', clean_content, flags=re.IGNORECASE)
        clean_content = re.sub(r'#{1,3}\s*对话内容\s*\n?', '', clean_content)
        clean_content = re.sub(r'#{1,3}\s*需求\s*JSON.*', '', clean_content, flags=re.IGNORECASE | re.DOTALL)
        # Also remove any remaining JSON code blocks from display content
        clean_content = re.sub(r'```json[\s\S]*?```', '', clean_content)
        clean_content = re.sub(r'```[\s\S]*?\{[\s\S]*?"requirements"[\s\S]*?```', '', clean_content)
        clean_content = clean_content.strip()

        return ChatResponse(
            content=clean_content,
            requirements=requirements,
            completeness_assessment=completeness_assessment,
        )

    def _parse_tool_input_dict(self, tool_input: dict, text_content: str = '') -> ChatResponse:
        """Parse a tool input dict into ChatResponse (shared by Anthropic and OpenAI paths).

        Args:
            tool_input: Parsed JSON dict from function call arguments.
            text_content: Text content from the response (if any).

        Returns:
            ChatResponse with extracted requirements and completeness assessment.
        """
        requirements = []
        completeness_assessment = None

        for req_data in tool_input.get("requirements", []):
            if req_data.get("content"):
                req_id = req_data.get("id")
                if req_id is not None:
                    try:
                        req_id = int(req_id)
                    except (ValueError, TypeError):
                        req_id = None
                requirements.append(ExtractedRequirement(
                    content=req_data.get("content", ""),
                    type=req_data.get("type", "requirement"),
                    delivery_standards=req_data.get("delivery_standards", []),
                    id=req_id,
                ))

        assessment_data = tool_input.get("completeness_assessment")
        if assessment_data:
            if isinstance(assessment_data, str):
                try:
                    assessment_data = json.loads(assessment_data)
                except json.JSONDecodeError:
                    assessment_data = None
            if isinstance(assessment_data, dict):
                try:
                    completeness_assessment = CompletenessAssessment.from_dict(assessment_data)
                    logger.info(f"[tool_input] Extracted completeness: score={completeness_assessment.overall_score}")
                except Exception as e:
                    logger.warning(f"[tool_input] Failed to parse completeness: {e}")

        if completeness_assessment is None:
            completeness_assessment = CompletenessAssessment.empty() if not requirements else None

        project_name = tool_input.get("project_name")

        return ChatResponse(
            content=text_content.strip(),
            requirements=requirements,
            completeness_assessment=completeness_assessment,
            project_name=project_name,
            metadata={"extraction_method": "function_calling"},
        )

    def _parse_tool_use_response(self, response) -> ChatResponse:
        """Parse response with tool_use blocks (Anthropic format).

        Args:
            response: Anthropic API response object

        Returns:
            ChatResponse with text content and extracted requirements
        """
        text_content = ""
        requirements = []
        completeness_assessment = None

        for block in response.content:
            if block.type == "text":
                text_content += block.text
            elif block.type == "tool_use" and block.name == "feature_decisions":
                # Extract requirements from tool input
                tool_input = block.input
                if isinstance(tool_input, dict):
                    for req_data in tool_input.get("requirements", []):
                        if req_data.get("content"):
                            # 解析 id 字段，可能是 int、None 或不存在
                            req_id = req_data.get("id")
                            if req_id is not None:
                                try:
                                    req_id = int(req_id)
                                except (ValueError, TypeError):
                                    req_id = None
                            requirements.append(ExtractedRequirement(
                                content=req_data.get("content", ""),
                                type=req_data.get("type", "requirement"),
                                delivery_standards=req_data.get("delivery_standards", []),
                                id=req_id,
                            ))

                    # Extract completeness assessment
                    assessment_data = tool_input.get("completeness_assessment")
                    if assessment_data:
                        try:
                            completeness_assessment = CompletenessAssessment.from_dict(assessment_data)
                            logger.info(f"[tool_use] Extracted completeness assessment: score={completeness_assessment.overall_score}, ready={completeness_assessment.ready_to_proceed}")
                        except Exception as e:
                            logger.warning(f"[tool_use] Failed to parse completeness assessment: {e}")
                            completeness_assessment = None

        # If no assessment was provided, create an empty one
        if completeness_assessment is None:
            completeness_assessment = CompletenessAssessment.empty() if not requirements else None

        # Extract project name and artifact_type
        project_name = None
        artifact_type = None
        for block in response.content:
            if block.type == "tool_use" and block.name == "feature_decisions":
                tool_input = block.input
                if isinstance(tool_input, dict):
                    project_name = tool_input.get("project_name")
                    artifact_type = tool_input.get("artifact_type")
                    deliverables = tool_input.get("deliverables")
                break

        logger.info(f"[tool_use] Extracted {len(requirements)} requirements from tool call")
        return ChatResponse(
            content=text_content.strip(),
            requirements=requirements,
            completeness_assessment=completeness_assessment,
            project_name=project_name,
            artifact_type=artifact_type,
            deliverables=deliverables,
            metadata={"extraction_method": "tool_use"},
        )

    async def chat(
        self,
        conversation_history: list[dict[str, str]],
        user_message: str,
        attachments: list[FileAttachment] | None = None,
        aa_memory_context: dict | None = None,
        existing_requirements: list[dict[str, Any]] | None = None,
        max_retries: int = 2,
    ) -> ChatResponse:
        """Process a chat message and return AA response.

        Uses Tool Use for reliable structured requirement extraction.

        Args:
            conversation_history: Previous messages in format [{'type': 'user'|'assistant', 'content': str}]
            user_message: The new user message
            attachments: Optional file attachments for context
            aa_memory_context: Optional user profile context from previous conversations
            existing_requirements: Current requirements in this conversation (for incremental updates)
            max_retries: Maximum number of retries if tool use fails

        Returns:
            ChatResponse with AA's reply and extracted requirements
        """
        client, provider = self._get_llm()

        if client is None:
            # Mock response for testing
            return self._mock_response(user_message, attachments)

        messages = self._build_messages(
            conversation_history, user_message, attachments, aa_memory_context, existing_requirements
        )

        for attempt in range(max_retries + 1):
            try:
                # Call LLM with Tool Use for structured output
                if provider in ('zhipu-anthropic', 'minimax', 'anthropic', 'siliconflow'):
                    # Anthropic-compatible API with Tool Use
                    system_message = messages[0]['content'] if messages and messages[0]['role'] == 'system' else ''
                    api_messages = [m for m in messages if m['role'] != 'system']

                    # Build tools list - 使用新的 feature_decisions 工具
                    tools = [FEATURE_DECISIONS_TOOL]

                    response = client.messages.create(
                        model=self._model,
                        system=system_message,
                        messages=api_messages,
                        max_tokens=4096,
                        tools=tools,
                        tool_choice={"type": "any"},
                    )

                    # Check if response contains tool_use
                    has_tool_use = any(
                        block.type == "tool_use" for block in response.content
                    )

                    if has_tool_use:
                        parsed = self._parse_tool_use_response(response)
                        logger.info(f"[chat] Got {len(parsed.requirements)} requirements via tool_use on attempt {attempt + 1}")
                        return parsed
                    else:
                        # Fallback: try to parse from text (backwards compatibility)
                        response_text = ""
                        for block in response.content:
                            if block.type == "text":
                                response_text += block.text

                        logger.warning(f"[chat] No tool_use in response on attempt {attempt + 1}, trying text parse")
                        parsed = self._parse_response(response_text)

                        if parsed.requirements:
                            logger.info(f"[chat] Got {len(parsed.requirements)} requirements via text parse")
                            return parsed
                else:
                    # OpenAI-compatible API with function calling
                    response = client.chat.completions.create(
                        model=self._model,
                        messages=messages,
                        temperature=0.7,
                        max_tokens=4096,
                        tools=_OPENAI_FEATURE_DECISIONS_TOOLS,
                        tool_choice={"type": "function", "function": {"name": "feature_decisions"}},
                    )
                    msg = response.choices[0].message
                    # Check for tool calls
                    if msg.tool_calls:
                        tool_input = json.loads(msg.tool_calls[0].function.arguments)
                        parsed = self._parse_tool_input_dict(tool_input, msg.content or '')
                        if parsed.requirements:
                            logger.info(f"[chat] Got {len(parsed.requirements)} requirements via OpenAI function calling")
                            return parsed
                    # Fallback: text parse
                    response_text = msg.content or ''
                    parsed = self._parse_response(response_text)

                    if parsed.requirements:
                        logger.info(f"[chat] Got {len(parsed.requirements)} requirements on attempt {attempt + 1}")
                        return parsed

                # No requirements found - retry if we have attempts left
                if attempt < max_retries:
                    logger.warning(
                        f"[chat] No requirements found on attempt {attempt + 1}, "
                        f"retrying ({max_retries - attempt} retries left)..."
                    )
                    # Add a reminder to the messages for retry
                    retry_reminder = (
                        "【重要提醒】你必须调用 feature_decisions 工具来保存需求和做出功能决策。"
                        "即使用户只是打招呼，也要调用工具（requirements 数组可以为空，decisions.generate_prototype 设为 false）。"
                        "请立即调用 feature_decisions 工具。"
                    )
                    # Get text from response for history
                    if provider in ('zhipu-anthropic', 'minimax', 'anthropic', 'siliconflow'):
                        assistant_text = "".join(
                            block.text for block in response.content if block.type == "text"
                        )
                    else:
                        assistant_text = response_text

                    messages.append({'role': 'assistant', 'content': assistant_text})
                    messages.append({'role': 'user', 'content': retry_reminder})
                else:
                    logger.warning(f"[chat] No requirements found after {max_retries + 1} attempts")
                    # Return what we have
                    if provider in ('zhipu-anthropic', 'minimax', 'anthropic', 'siliconflow'):
                        response_text = "".join(
                            block.text for block in response.content if block.type == "text"
                        )
                    return ChatResponse(
                        content=response_text,
                        requirements=[],
                        metadata={"extraction_method": "failed"},
                    )

            except Exception as e:
                logger.error(f"LLM call failed on attempt {attempt + 1}: {e}")
                import traceback
                logger.error(traceback.format_exc())
                if attempt >= max_retries:
                    return ChatResponse(
                        content=f"抱歉，处理您的请求时出现了问题。请稍后重试。\n\n错误详情: {str(e)}",
                        metadata={'error': str(e)},
                    )

        # Should not reach here, but return empty response just in case
        return ChatResponse(content="处理请求时出现未知错误，请重试。")

    def _retry_extract_requirements(
        self,
        client,
        full_text: str,
        existing_requirements: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Retry extraction of requirements from the assistant's text response.

        Uses a focused prompt and simplified tool to reliably extract
        requirements and delivery standards from the already-generated text.

        Args:
            client: The Anthropic-compatible API client.
            full_text (`str`): The assistant's full text response.
            existing_requirements (`list[dict]`, optional):
                Previously saved requirements for context.

        Returns:
            `list[dict]`: Extracted requirements with delivery_standards.
        """
        context_parts = []
        if existing_requirements:
            context_parts.append("【已有需求】\n" + json.dumps(existing_requirements, ensure_ascii=False))
        context_parts.append("【AI 回复内容】\n" + full_text)

        extraction_prompt = (
            "请从以上 AI 回复内容中提取所有需求和对应的交付标准，"
            "调用 save_requirements 工具保存。保留已有需求的 id，新增需求 id 填 null。"
        )

        for attempt in range(2):
            try:
                logger.info(f"[retry_extract] Attempt {attempt + 1}/2")
                resp = client.messages.create(
                    model=self._model,
                    system="你是一个需求提取助手，从对话内容中精确提取需求列表和交付标准。",
                    messages=[
                        {"role": "user", "content": "\n\n".join(context_parts) + "\n\n" + extraction_prompt},
                    ],
                    max_tokens=4096,
                    tools=[_REQUIREMENTS_EXTRACTION_TOOL],
                    tool_choice={"type": "tool", "name": "save_requirements"},
                    stream=False,
                )
                for block in resp.content:
                    if block.type == 'tool_use' and block.name == 'save_requirements':
                        tool_input = block.input
                        reqs = []
                        for req_data in tool_input.get('requirements', []):
                            if not req_data.get('content'):
                                continue
                            req_id = req_data.get('id')
                            if req_id is not None:
                                try:
                                    req_id = int(req_id)
                                except (ValueError, TypeError):
                                    req_id = None
                            reqs.append({
                                'id': req_id,
                                'content': req_data.get('content', ''),
                                'type': req_data.get('type', 'requirement'),
                                'delivery_standards': req_data.get('delivery_standards', []),
                            })
                        logger.info(f"[retry_extract] Extracted {len(reqs)} requirements on attempt {attempt + 1}")
                        if reqs:
                            return reqs
            except Exception as e:
                logger.warning(f"[retry_extract] Attempt {attempt + 1} failed: {e}")

        logger.error("[retry_extract] All attempts failed")
        return []

    def chat_sync(
        self,
        conversation_history: list[dict[str, str]],
        user_message: str,
        attachments: list[FileAttachment] | None = None,
        aa_memory_context: dict | None = None,
        existing_requirements: list[dict[str, Any]] | None = None,
    ) -> ChatResponse:
        """Synchronous version of chat."""
        import asyncio
        return asyncio.run(self.chat(
            conversation_history, user_message, attachments, aa_memory_context, existing_requirements
        ))

    def chat_stream(
        self,
        conversation_history: list[dict[str, str]],
        user_message: str,
        attachments: list[FileAttachment] | None = None,
        aa_memory_context: dict | None = None,
        existing_requirements: list[dict[str, Any]] | None = None,
    ):
        """Stream chat response with Tool Use for structured requirement extraction.

        Args:
            conversation_history: Previous messages in format [{'type': 'user'|'assistant', 'content': str}]
            user_message: The new user message
            attachments: Optional file attachments for context
            aa_memory_context: Optional user profile context from previous conversations
            existing_requirements: Current requirements in this conversation (for incremental updates)

        Yields:
            dict with 'type' and 'content':
            - type='token': content is a text chunk
            - type='requirement_start': signals start of a requirement (index field)
            - type='requirement_end': signals end of a requirement (index field)
            - type='done': content is the full response, requirements is the list
            - type='error': content is error message
        """
        import re
        import time as _time

        client, provider = self._get_llm()

        if client is None:
            # Mock streaming for testing
            mock_resp = self._mock_response(user_message, attachments)
            # Simulate streaming by yielding chunks
            for char in mock_resp.content:
                yield {'type': 'token', 'content': char}
            yield {
                'type': 'done',
                'content': mock_resp.content,
                'requirements': [
                    {'id': r.id, 'content': r.content, 'type': r.type, 'delivery_standards': r.delivery_standards}
                    for r in mock_resp.requirements
                ],
                'completeness_assessment': mock_resp.completeness_assessment.to_dict() if mock_resp.completeness_assessment else None,
            }
            return

        t_build = _time.monotonic()
        messages = self._build_messages(
            conversation_history, user_message, attachments, aa_memory_context, existing_requirements
        )
        # Estimate input tokens: system + messages
        _sys_len = len(messages[0]['content']) if messages else 0
        _msgs_len = sum(
            len(json.dumps(m, ensure_ascii=False)) for m in messages[1:]
        )
        logger.info(
            "[chat_service][perf] build_messages: %.2fs, system_chars=%d, history_chars=%d, total_msgs=%d",
            _time.monotonic() - t_build, _sys_len, _msgs_len, len(messages),
        )

        try:
            # Stream response with Tool Use
            if provider in ('zhipu-anthropic', 'minimax', 'anthropic', 'siliconflow'):
                # Anthropic API with Tool Use
                system_message = messages[0]['content'] if messages and messages[0]['role'] == 'system' else ''
                api_messages = [m for m in messages if m['role'] != 'system']

                # Build tools list - 使用新的 feature_decisions 工具
                tools = [FEATURE_DECISIONS_TOOL]

                t_api_call = _time.monotonic()
                stream = client.messages.create(
                    model=self._model,
                    system=system_message,
                    messages=api_messages,
                    max_tokens=4096,
                    tools=tools,
                    stream=True,
                    tool_choice={"type": "any"},
                )
                logger.info(
                    "[chat_service][perf] api_create: %.2fs (model=%s, provider=%s)",
                    _time.monotonic() - t_api_call, self._model, provider,
                )

                full_text = ""
                tool_use_json = ""
                tool_use_id = ""  # Capture tool_use ID for message history
                current_block_type = None
                current_tool_name = None
                requirement_index = 0
                _t_first_event = None
                _t_first_text = None
                _t_tool_use_start = None

                # Variables to collect results from multiple tool calls
                collected_requirements = []
                collected_tool_use_id = ""
                collected_tool_use_input = None
                collected_completeness_assessment = None
                collected_decisions = None  # 新增：收集功能决策
                collected_project_name = None  # 收集项目名称
                collected_artifact_type = None  # 收集交付物类型
                collected_deliverables = None  # 收集预计交付物清单

                # Process Anthropic stream events
                for event in stream:
                    if _t_first_event is None:
                        _t_first_event = _time.monotonic()
                        logger.info(
                            "[chat_service][perf] first_stream_event: %.2fs from api_create",
                            _t_first_event - t_api_call,
                        )
                    if not hasattr(event, 'type'):
                        continue

                    if event.type == 'content_block_start':
                        # New content block starting
                        if hasattr(event, 'content_block'):
                            block = event.content_block
                            if block.type == 'text':
                                current_block_type = 'text'
                            elif block.type == 'tool_use':
                                current_block_type = 'tool_use'
                                current_tool_name = block.name
                                tool_use_id = getattr(block, 'id', '')  # Capture tool_use ID
                                tool_use_json = ""
                                _t_tool_use_start = _time.monotonic()
                                logger.info(
                                    "[chat_service][perf] tool_use_block_start: %.2fs from api_create (tool=%s)",
                                    _t_tool_use_start - t_api_call, block.name,
                                )

                    elif event.type == 'content_block_delta':
                        if hasattr(event, 'delta'):
                            delta = event.delta
                            if delta.type == 'text_delta' and hasattr(delta, 'text'):
                                if _t_first_text is None:
                                    _t_first_text = _time.monotonic()
                                    logger.info(
                                        "[chat_service][perf] TTFT: %.2fs from api_create",
                                        _t_first_text - t_api_call,
                                    )
                                # Stream text content
                                token = delta.text
                                full_text += token
                                yield {'type': 'token', 'content': token}

                            elif delta.type == 'input_json_delta' and hasattr(delta, 'partial_json'):
                                # Accumulate tool input JSON
                                tool_use_json += delta.partial_json

                                # Try to parse incrementally for real-time requirement streaming
                                # Look for complete requirement objects in the JSON
                                try:
                                    # Check if we can parse requirements array
                                    if '"requirements"' in tool_use_json:
                                        # Try to extract complete requirement objects
                                        match = re.search(
                                            r'"requirements"\s*:\s*\[(.*)',
                                            tool_use_json,
                                            re.DOTALL
                                        )
                                        if match:
                                            array_content = match.group(1)
                                            # Count complete objects by balanced braces
                                            brace_depth = 0
                                            obj_start = -1
                                            complete_objects = 0

                                            for i, char in enumerate(array_content):
                                                if char == '{':
                                                    if brace_depth == 0:
                                                        obj_start = i
                                                    brace_depth += 1
                                                elif char == '}':
                                                    brace_depth -= 1
                                                    if brace_depth == 0 and obj_start >= 0:
                                                        complete_objects += 1
                                                        if complete_objects > requirement_index:
                                                            # Parse the complete requirement object and send its content
                                                            obj_text = array_content[obj_start:i + 1]
                                                            try:
                                                                obj_data = json.loads(obj_text)
                                                                yield {
                                                                    'type': 'requirement',
                                                                    'index': requirement_index,
                                                                    'requirement': {
                                                                        'content': obj_data.get('content', ''),
                                                                        'type': obj_data.get('type', 'requirement'),
                                                                        'delivery_standards': obj_data.get('delivery_standards', []),
                                                                    }
                                                                }
                                                            except (json.JSONDecodeError, ValueError):
                                                                pass
                                                            yield {'type': 'requirement_end', 'index': requirement_index}
                                                            requirement_index += 1
                                                        obj_start = -1

                                            # Signal requirement start if we're in a new object
                                            if brace_depth > 0 and complete_objects == requirement_index:
                                                yield {'type': 'requirement_start', 'index': requirement_index}
                                except Exception:
                                    pass  # Ignore parsing errors during streaming

                    elif event.type == 'content_block_stop':
                        # Block finished - collect tool results without returning early
                        if current_block_type == 'tool_use' and current_tool_name == 'feature_decisions':
                            # Parse the complete tool input
                            try:
                                tool_input = json.loads(tool_use_json)
                                pending_requirements = []
                                for req_data in tool_input.get('requirements', []):
                                    if req_data.get('content'):
                                        # 解析 id 字段
                                        req_id = req_data.get('id')
                                        if req_id is not None:
                                            try:
                                                req_id = int(req_id)
                                            except (ValueError, TypeError):
                                                req_id = None
                                        pending_requirements.append({
                                            'id': req_id,
                                            'content': req_data.get('content', ''),
                                            'type': req_data.get('type', 'requirement'),
                                            'delivery_standards': req_data.get('delivery_standards', []),
                                        })
                                logger.info(f"[stream] Extracted {len(pending_requirements)} requirements from {current_tool_name}")

                                # Store for later - don't yield done yet
                                collected_requirements = pending_requirements
                                collected_tool_use_id = tool_use_id
                                collected_tool_use_input = tool_input

                                # Extract completeness assessment
                                collected_completeness_assessment = None
                                assessment_data = tool_input.get('completeness_assessment')
                                if assessment_data:
                                    # 兼容 LLM 返回字符串的情况
                                    if isinstance(assessment_data, str):
                                        try:
                                            assessment_data = json.loads(assessment_data)
                                        except json.JSONDecodeError:
                                            assessment_data = None
                                    if isinstance(assessment_data, dict):
                                        try:
                                            collected_completeness_assessment = CompletenessAssessment.from_dict(assessment_data).to_dict()
                                            logger.info(f"[stream] Extracted completeness assessment: score={assessment_data.get('overall_score')}")
                                        except Exception as e:
                                            logger.warning(f"[stream] Failed to parse completeness assessment: {e}")

                                # Extract project name
                                collected_project_name = tool_input.get('project_name')
                                if collected_project_name:
                                    logger.info(f"[stream] Extracted project_name: {collected_project_name}")

                                # Extract artifact_type (交付物类型判定)
                                collected_artifact_type = tool_input.get('artifact_type')
                                if collected_artifact_type:
                                    logger.info(f"[stream] Extracted artifact_type: {collected_artifact_type}")

                                # Extract deliverables (预计交付物清单)
                                collected_deliverables = tool_input.get('deliverables')

                                # Extract decisions (新架构的功能决策)
                                decisions_data = tool_input.get('decisions')
                                if decisions_data:
                                    # 确保 decisions_data 是字典
                                    if isinstance(decisions_data, str):
                                        try:
                                            decisions_data = json.loads(decisions_data)
                                        except json.JSONDecodeError:
                                            logger.warning(f"[stream] decisions_data is a string but not valid JSON: {decisions_data[:100]}")
                                            decisions_data = None

                                if decisions_data and isinstance(decisions_data, dict):
                                    collected_decisions = decisions_data
                                    logger.info(f"[stream] Extracted decisions: generate_prototype={decisions_data.get('generate_prototype')}, action={decisions_data.get('prototype_action')}")

                                    # 如果决策需要生成原型，yield feature_decisions 事件
                                    # 注意：这里不再 yield design_tool_call，改为 feature_decisions
                                    # views.py 会根据决策分发任务
                                    yield {
                                        'type': 'feature_decisions',
                                        'decisions': decisions_data,
                                        'content': full_text.strip(),
                                    }

                                # 检测 tool_input 格式异常：LLM 调用了工具但 requirements 为空
                                # 这通常是 LLM 返回了格式错误的 tool_input（如 XML 标签混入 JSON）
                                _tool_input_malformed = (
                                    len(pending_requirements) == 0
                                    and collected_completeness_assessment is None
                                    and len(tool_use_json) > 200  # tool_input 有内容但解析不出东西
                                )
                                if _tool_input_malformed:
                                    logger.warning(f"[stream] Malformed tool_input detected (0 requirements, no assessment, json_len={len(tool_use_json)}), triggering retry...")
                                    raise _MalformedToolInput()

                            except (json.JSONDecodeError, _MalformedToolInput) as e:
                                logger.warning(f"[stream] Tool input parsing issue: {type(e).__name__}, retrying with focused extraction...")
                                extracted = self._retry_extract_requirements(
                                    client, full_text, existing_requirements,
                                )
                                if extracted:
                                    collected_requirements = extracted
                                    collected_tool_use_id = tool_use_id
                                    collected_tool_use_input = {'requirements': extracted}
                                else:
                                    logger.error("[stream] Retry extraction also failed")

                        current_block_type = None

                    elif event.type == 'message_stop':
                        t_msg_stop = _time.monotonic()
                        logger.info(
                            "[chat_service][perf] message_stop: %.2fs total | text=%.2fs tool_use=%.2fs | text_len=%d tool_json_len=%d reqs=%d",
                            t_msg_stop - t_api_call,
                            (_t_tool_use_start or t_msg_stop) - t_api_call,
                            t_msg_stop - (_t_tool_use_start or t_msg_stop),
                            len(full_text),
                            len(tool_use_json),
                            len(collected_requirements),
                        )
                        # Message complete - yield collected requirements if any
                        if collected_requirements or collected_tool_use_input:
                            content = full_text.strip()
                            # If LLM only called tool without producing text, generate a brief reply
                            if not content and collected_completeness_assessment:
                                assessment = collected_completeness_assessment
                                parts = []
                                parts.append("好的，我已收到您的需求。")
                                if isinstance(assessment, dict):
                                    missing = assessment.get('missing_info', [])
                                    questions = assessment.get('suggested_questions', [])
                                    if questions:
                                        parts.append("为了更好地完善方案，想和您确认几个问题：")
                                        for q in questions[:3]:
                                            parts.append(f"- {q}")
                                    elif missing:
                                        parts.append("以下信息如果能补充会更好：")
                                        for m in missing[:3]:
                                            parts.append(f"- {m}")
                                content = "\n".join(parts)
                                # Also stream the generated text to frontend
                                yield {'type': 'token', 'content': content}
                            yield {
                                'type': 'done',
                                'content': content,
                                'requirements': collected_requirements,
                                'completeness_assessment': collected_completeness_assessment,
                                'decisions': collected_decisions,  # 包含功能决策
                                'project_name': collected_project_name,
                                'artifact_type': collected_artifact_type,
                                'deliverables': collected_deliverables,
                                'extraction_method': 'tool_use',
                                'tool_use_id': collected_tool_use_id,
                                'tool_use_input': collected_tool_use_input,
                            }
                            return

                # Fallback: no tool_use found, retry with focused extraction
                if not collected_requirements and not collected_tool_use_input:
                    logger.warning("[stream] No tool_use found, retrying with focused extraction...")
                    extracted = self._retry_extract_requirements(
                        client, full_text, existing_requirements,
                    )

                    clean_content = full_text
                    clean_content = re.sub(r'```json[\s\S]*?```', '', clean_content)
                    clean_content = clean_content.strip()

                    yield {
                        'type': 'done',
                        'content': clean_content,
                        'requirements': extracted,
                        'extraction_method': 'retry_extraction',
                    }

            else:
                # OpenAI-compatible API with function calling (streaming)
                t_api_call = _time.monotonic()
                stream = client.chat.completions.create(
                    model=self._model,
                    messages=messages,
                    temperature=0.7,
                    max_tokens=4096,
                    stream=True,
                    tools=_OPENAI_FEATURE_DECISIONS_TOOLS,
                    tool_choice={"type": "function", "function": {"name": "feature_decisions"}},
                )
                logger.info(
                    "[chat_service][perf] openai_api_create: %.2fs (model=%s, provider=%s)",
                    _time.monotonic() - t_api_call, self._model, provider,
                )

                full_text = ""
                tool_call_args = ""
                tool_call_id = ""
                has_tool_call = False
                _t_first_chunk = None

                for chunk in stream:
                    if _t_first_chunk is None:
                        _t_first_chunk = _time.monotonic()
                        logger.info(
                            "[chat_service][perf] openai_first_chunk: %.2fs from api_create",
                            _t_first_chunk - t_api_call,
                        )
                    if not chunk.choices:
                        continue
                    delta = chunk.choices[0].delta

                    # Stream text content to frontend
                    if delta.content:
                        full_text += delta.content
                        yield {'type': 'token', 'content': delta.content}

                    # Accumulate function call arguments
                    if delta.tool_calls:
                        for tc in delta.tool_calls:
                            has_tool_call = True
                            if tc.id:
                                tool_call_id = tc.id
                            if tc.function and tc.function.arguments:
                                tool_call_args += tc.function.arguments

                # Parse function call result
                t_openai_stream_done = _time.monotonic()
                logger.info(
                    "[chat_service][perf] openai_stream_total: %.2fs, text_len=%d, tool_args_len=%d",
                    t_openai_stream_done - t_api_call, len(full_text), len(tool_call_args),
                )
                if has_tool_call and tool_call_args:
                    try:
                        tool_input = json.loads(tool_call_args)
                        parsed = self._parse_tool_input_dict(tool_input, full_text)

                        # Extract requirements as dicts for the done event
                        reqs_data = [
                            {'id': r.id, 'content': r.content, 'type': r.type, 'delivery_standards': r.delivery_standards}
                            for r in parsed.requirements
                        ]

                        # Extract completeness assessment
                        assessment_data = tool_input.get('completeness_assessment')
                        if isinstance(assessment_data, str):
                            try:
                                assessment_data = json.loads(assessment_data)
                            except json.JSONDecodeError:
                                assessment_data = None
                        if isinstance(assessment_data, dict):
                            collected_assessment = CompletenessAssessment.from_dict(assessment_data).to_dict()
                        else:
                            collected_assessment = parsed.completeness_assessment.to_dict() if parsed.completeness_assessment else None

                        # Extract decisions
                        decisions_data = tool_input.get('decisions')
                        if decisions_data and isinstance(decisions_data, dict):
                            yield {
                                'type': 'feature_decisions',
                                'decisions': decisions_data,
                                'content': full_text.strip(),
                            }

                        # If LLM only called tool without text, generate summary
                        if not full_text.strip() and collected_assessment:
                            parts = ["好的，我已收到您的需求。"]
                            if isinstance(collected_assessment, dict):
                                questions = collected_assessment.get('suggested_questions', [])
                                if questions:
                                    parts.append("为了更好地完善方案，想和您确认几个问题：")
                                    for q in questions[:3]:
                                        parts.append(f"- {q}")
                            full_text = "\n".join(parts)
                            yield {'type': 'token', 'content': full_text}

                        yield {
                            'type': 'done',
                            'content': full_text.strip(),
                            'requirements': reqs_data,
                            'completeness_assessment': collected_assessment,
                            'project_name': tool_input.get('project_name'),
                            'artifact_type': tool_input.get('artifact_type'),
                            'deliverables': tool_input.get('deliverables'),
                            'extraction_method': 'openai_function_calling',
                            'tool_use_id': tool_call_id,
                            'tool_use_input': tool_input,
                        }
                    except (json.JSONDecodeError, Exception) as e:
                        logger.warning(f"[stream] OpenAI function call parse error: {e}, falling back to text parse")
                        parsed = self._parse_response(full_text)
                        clean_content = re.sub(r'```json[\s\S]*?```', '', full_text).strip()
                        yield {
                            'type': 'done',
                            'content': clean_content,
                            'requirements': [
                                {'id': r.id, 'content': r.content, 'type': r.type, 'delivery_standards': r.delivery_standards}
                                for r in parsed.requirements
                            ],
                            'completeness_assessment': parsed.completeness_assessment.to_dict() if parsed.completeness_assessment else None,
                            'extraction_method': 'text_parse_fallback',
                        }
                else:
                    # No function call in response, fall back to text parsing
                    logger.warning("[stream] No function call in OpenAI response, falling back to text parse")
                    parsed = self._parse_response(full_text)
                    clean_content = re.sub(r'```json[\s\S]*?```', '', full_text).strip()
                    yield {
                        'type': 'done',
                        'content': clean_content,
                        'requirements': [
                            {'id': r.id, 'content': r.content, 'type': r.type, 'delivery_standards': r.delivery_standards}
                            for r in parsed.requirements
                        ],
                        'completeness_assessment': parsed.completeness_assessment.to_dict() if parsed.completeness_assessment else None,
                        'extraction_method': 'text_parse',
                    }

        except Exception as e:
            logger.error(f"LLM stream failed: {e}")
            import traceback
            logger.error(traceback.format_exc())
            yield {'type': 'error', 'content': str(e)}

    def _mock_response(
        self,
        user_message: str,
        attachments: list[FileAttachment] | None = None,
    ) -> ChatResponse:
        """Generate mock response for testing."""
        # Simple mock that extracts some requirements
        preview = user_message[:100] + "..." if len(user_message) > 100 else user_message

        # Include attachment info in mock response
        attachment_info = ""
        if attachments:
            file_names = [att.filename for att in attachments]
            attachment_info = f"\n\n我注意到您上传了以下文件：\n- " + "\n- ".join(file_names)
            attachment_info += "\n\n我会参考这些文件来理解您的需求。"

        mock_content = f"""收到您的需求："{preview}"{attachment_info}

让我帮您整理一下：

1. 我理解您需要实现一个完整的解决方案
2. 我会帮您拆解具体的需求点
3. 每个需求都会有明确的交付标准

请问还有其他需要补充的吗？"""

        # Simple extraction for demo - keep full content
        requirements = []
        source_files = [att.filename for att in (attachments or [])]

        if len(user_message) > 20:
            requirements.append(ExtractedRequirement(
                content=user_message,  # Full content, no truncation
                type='requirement',
                delivery_standards=['完整实现功能', '通过基本测试', '有使用文档'],
                source_files=source_files,
            ))

        # Generate mock completeness assessment
        if requirements:
            mock_assessment = CompletenessAssessment(
                overall_score=45,
                ready_to_proceed=False,
                dimensions={
                    "goal_clarity": DimensionScore(score=50, status="needs_clarification", note="目标大致清楚但需要细化"),
                    "scope_definition": DimensionScore(score=40, status="insufficient", note="范围不够明确"),
                    "deliverable_specificity": DimensionScore(score=40, status="insufficient", note="交付物需要具体化"),
                    "constraints_completeness": DimensionScore(score=30, status="insufficient", note="未提及时间和资源约束"),
                    "acceptance_criteria": DimensionScore(score=50, status="needs_clarification", note="验收标准可进一步细化"),
                },
                missing_info=["具体功能范围", "时间要求", "目标用户"],
                suggested_questions=["您希望什么时候完成？", "主要面向哪些用户？"],
            )
        else:
            mock_assessment = CompletenessAssessment.empty()

        return ChatResponse(
            content=mock_content,
            requirements=requirements,
            completeness_assessment=mock_assessment,
            metadata={'mock': True},
            referenced_files=source_files,
        )


class RequirementExtractor:
    """Extract and update requirements from conversation."""

    EXTRACTION_PROMPT = """请分析以下对话，提取所有的需求和交付标准。

## 对话内容：
{conversation}

## 输出格式

请以 JSON 格式输出：
```json
{{
  "requirements": [
    {{
      "content": "需求描述",
      "type": "requirement",
      "delivery_standards": ["交付标准1", "交付标准2"]
    }}
  ]
}}
```

只输出 JSON，不要其他内容。"""

    def __init__(self):
        """Initialize the extractor."""
        self._chat_service = AAChatService()

    def _format_conversation(self, messages: list[dict[str, str]]) -> str:
        """Format conversation for extraction."""
        lines = []
        for msg in messages:
            role = "用户" if msg['type'] == 'user' else "助手"
            lines.append(f"{role}: {msg['content']}")
        return "\n\n".join(lines)

    async def extract(
        self,
        messages: list[dict[str, str]],
    ) -> list[ExtractedRequirement]:
        """Extract all requirements from a conversation.

        Args:
            messages: All messages in format [{'type': 'user'|'assistant', 'content': str}]

        Returns:
            List of extracted requirements
        """
        if not messages:
            return []

        conversation_text = self._format_conversation(messages)
        prompt = self.EXTRACTION_PROMPT.format(conversation=conversation_text)

        llm, provider = self._chat_service._get_llm()

        if llm is None:
            # Mock extraction
            return self._mock_extract(messages)

        try:
            response = await llm.async_call([
                {'role': 'system', 'content': '你是需求分析专家，擅长从对话中提取结构化需求。'},
                {'role': 'user', 'content': prompt},
            ])
            response_text = response.get('content', '') if isinstance(response, dict) else str(response)

            # Parse JSON response
            import re
            json_match = re.search(r'```json\s*(.*?)\s*```', response_text, re.DOTALL)
            if json_match:
                data = json.loads(json_match.group(1))
            else:
                data = json.loads(response_text)

            requirements = []
            for req_data in data.get('requirements', []):
                requirements.append(ExtractedRequirement(
                    content=req_data.get('content', ''),
                    type=req_data.get('type', 'requirement'),
                    delivery_standards=req_data.get('delivery_standards', []),
                ))
            return requirements

        except Exception as e:
            logger.error(f"Requirement extraction failed: {e}")
            return []

    def extract_sync(self, messages: list[dict[str, str]]) -> list[ExtractedRequirement]:
        """Synchronous version of extract."""
        import asyncio
        return asyncio.run(self.extract(messages))

    def _mock_extract(self, messages: list[dict[str, str]]) -> list[ExtractedRequirement]:
        """Mock extraction for testing."""
        # Find user messages and create requirements from them
        requirements = []
        for msg in messages:
            if msg['type'] == 'user' and len(msg['content']) > 10:
                requirements.append(ExtractedRequirement(
                    content=msg['content'],  # Full content, no truncation
                    type='requirement',
                    delivery_standards=['完整实现功能', '通过测试验证'],
                ))
        return requirements


# Singleton instances
_chat_service = None
_extractor = None


def get_chat_service() -> AAChatService:
    """Get the singleton chat service instance."""
    global _chat_service
    if _chat_service is None:
        _chat_service = AAChatService()
    return _chat_service


def get_extractor() -> RequirementExtractor:
    """Get the singleton extractor instance."""
    global _extractor
    if _extractor is None:
        _extractor = RequirementExtractor()
    return _extractor
