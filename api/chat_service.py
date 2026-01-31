# -*- coding: utf-8 -*-
"""AA Chat Service - Handles conversation with AA system.

This service provides:
1. LLM-based conversation handling
2. Requirement extraction via Tool Use (structured output)
3. Delivery standard extraction
4. File attachment handling for context

Uses MiniMax M2.1 Tool Use for reliable structured output.
"""
import json
import logging
from dataclasses import dataclass, field
from typing import Any

from django.conf import settings

logger = logging.getLogger(__name__)


# =============================================================================
# Tool Definition for Structured Requirement Extraction
# =============================================================================
REQUIREMENTS_TOOL = {
    "name": "save_requirements",
    "description": """保存从用户对话中提取的需求列表，并评估需求的完善程度。每次对话都必须调用此工具。

即使用户只是打招呼或闲聊，也要调用此工具，此时 requirements 数组可以为空。
如果用户描述了任何项目、功能、系统相关的内容，必须提取为需求并保存。
同时必须评估当前需求列表的完善程度，帮助用户了解还需要补充哪些信息。""",
    "input_schema": {
        "type": "object",
        "properties": {
            "requirements": {
                "type": "array",
                "description": "提取的需求列表，每个需求包含内容描述、类型和交付标准",
                "items": {
                    "type": "object",
                    "properties": {
                        "content": {
                            "type": "string",
                            "description": "需求的完整描述，要具体明确"
                        },
                        "type": {
                            "type": "string",
                            "enum": ["requirement", "constraint", "preference"],
                            "description": "需求类型：requirement=功能需求, constraint=约束条件, preference=偏好设置"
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
                    "clarification_questions": {
                        "type": "array",
                        "description": "需要用户回答的澄清问题，以问卷形式呈现（最多2个问题）",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {
                                    "type": "string",
                                    "description": "问题唯一标识，如 q1, q2"
                                },
                                "question": {
                                    "type": "string",
                                    "description": "问题内容"
                                },
                                "type": {
                                    "type": "string",
                                    "enum": ["single", "multiple"],
                                    "description": "single=单选, multiple=多选"
                                },
                                "options": {
                                    "type": "array",
                                    "description": "选项列表（3-5个选项）",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "id": {"type": "string", "description": "选项标识，如 a, b, c"},
                                            "label": {"type": "string", "description": "选项文本"}
                                        },
                                        "required": ["id", "label"]
                                    }
                                },
                                "allow_other": {
                                    "type": "boolean",
                                    "description": "是否允许用户填写'其他'选项，默认true"
                                }
                            },
                            "required": ["id", "question", "type", "options"]
                        }
                    }
                },
                "required": ["overall_score", "ready_to_proceed", "dimensions", "missing_info", "clarification_questions"]
            }
        },
        "required": ["requirements", "completeness_assessment"]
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

    def to_context_string(self) -> str:
        """Convert file attachment to a context string for LLM."""
        parts = [f"[文件: {self.filename}]"]
        if self.content:
            # Truncate very long content
            content = self.content[:5000] if len(self.content) > 5000 else self.content
            parts.append(f"内容:\n```\n{content}\n```")
        elif self.summary:
            parts.append(f"摘要: {self.summary}")
        else:
            parts.append(f"(类型: {self.file_type})")
        return "\n".join(parts)


@dataclass
class ExtractedRequirement:
    """Extracted requirement from conversation."""
    content: str
    type: str = 'requirement'  # 'requirement' or 'delivery_standard'
    delivery_standards: list[str] = field(default_factory=list)
    source_files: list[str] = field(default_factory=list)  # Referenced file names


@dataclass
class DimensionScore:
    """Score for a single completeness dimension."""
    score: int  # 0-100
    status: str  # 'sufficient', 'needs_clarification', 'insufficient'
    note: str


@dataclass
class QuestionOption:
    """Option for a clarification question."""
    id: str  # e.g., 'a', 'b', 'c'
    label: str  # Display text


@dataclass
class ClarificationQuestion:
    """A clarification question with options for the user to answer."""
    id: str  # e.g., 'q1', 'q2'
    question: str  # The question text
    type: str  # 'single' or 'multiple'
    options: list[QuestionOption]
    allow_other: bool = True  # Whether to show "Other" option with text input

    def to_dict(self) -> dict[str, Any]:
        """Convert to JSON-serializable dict."""
        return {
            "id": self.id,
            "question": self.question,
            "type": self.type,
            "options": [{"id": opt.id, "label": opt.label} for opt in self.options],
            "allow_other": self.allow_other,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ClarificationQuestion":
        """Create from JSON dict."""
        options = [
            QuestionOption(id=opt.get("id", ""), label=opt.get("label", ""))
            for opt in data.get("options", [])
        ]
        return cls(
            id=data.get("id", ""),
            question=data.get("question", ""),
            type=data.get("type", "single"),
            options=options,
            allow_other=data.get("allow_other", True),
        )


@dataclass
class CompletenessAssessment:
    """Assessment of requirement completeness."""
    overall_score: int  # 0-100
    ready_to_proceed: bool
    dimensions: dict[str, DimensionScore]  # goal_clarity, scope_definition, etc.
    missing_info: list[str]
    clarification_questions: list[ClarificationQuestion]  # Questions for user to answer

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
            "clarification_questions": [q.to_dict() for q in self.clarification_questions],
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
        clarification_questions = [
            ClarificationQuestion.from_dict(q)
            for q in data.get("clarification_questions", [])
        ]
        return cls(
            overall_score=data.get("overall_score", 0),
            ready_to_proceed=data.get("ready_to_proceed", False),
            dimensions=dimensions,
            missing_info=data.get("missing_info", []),
            clarification_questions=clarification_questions,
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
            clarification_questions=[
                ClarificationQuestion(
                    id="q1",
                    question="您想要完成什么类型的任务？",
                    type="single",
                    options=[
                        QuestionOption(id="a", label="软件/应用开发"),
                        QuestionOption(id="b", label="网站建设"),
                        QuestionOption(id="c", label="数据分析/处理"),
                        QuestionOption(id="d", label="内容创作/设计"),
                    ],
                    allow_other=True,
                )
            ],
        )


@dataclass
class ChatResponse:
    """Response from AA chat."""
    content: str
    requirements: list[ExtractedRequirement] = field(default_factory=list)
    completeness_assessment: CompletenessAssessment | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    referenced_files: list[str] = field(default_factory=list)  # Files mentioned in response


class AAChatService:
    """Service for handling AA conversations using Tool Use for structured output."""

    # System prompt for AA assistant (simplified - tool use handles structure)
    SYSTEM_PROMPT = """你是 HiveCore 的 AA (Assistant Agent) 智能助手，专门负责**需求分析**和项目规划。

## 核心职责

你是需求分析师，不是开发者。你的职责是：
1. 理解和记录用户需求
2. 将模糊想法转化为结构化需求
3. 为每个需求定义可验证的交付标准
4. **评估需求的完善程度**，帮助用户了解还需要补充什么

## 【强制规则】

1. **每次回复必须调用 save_requirements 工具**，无论对话内容如何
2. **绝对禁止**输出代码、数据库设计、API 设计等实现细节
3. **先对话，后保存**：先用文字回复用户，然后调用工具保存需求和完善度评估
4. **【绝对禁止】在文字回复中列出问题选项**：前端会用问卷组件展示 clarification_questions，你的文字中绝对不能出现"问题1"、"问题2"、选项列表（A/B/C/D）等内容，否则用户会看到重复的问题

## 对话内容要求

用简洁友好的语言（30-80字）：
- 简单确认理解用户的需求
- **绝对禁止**在文字中列出问题或选项，这些由前端问卷组件展示
- 如果需求不完善，只需一句话引导："为了更好地帮您规划，请回答下方的几个问题。"
- **【重要】无论何时都必须输出文字回复**，不能只调用工具而不说话

### 需要继续问卷时的示例
✅ "好的，您想做一个网站！为了更好地帮您规划，请回答下方的几个问题。"
✅ "了解了，企业官网面向个人消费者。还需要补充一些细节，请看下方问题。"

### 需求已完善时的示例（ready_to_proceed=true）
✅ "收到！我已经整理好了您的需求列表，您可以点击'需求确认'按钮开始项目规划。"
✅ "明白了！响应式设计、2-4周完成。需求已经很清晰了，您可以确认后进入下一步。"
✅ "好的，需求更新完毕。现在信息已足够开始规划，请确认需求列表是否正确。"

### 错误示例（绝对禁止）
❌ "问题1：这个网站主要用来做什么？A. 企业官网 B. 电商..."
❌ "我需要了解几个关键问题：1. 核心功能有哪些？2. 需要多少页面？"
❌ （空消息，只调用工具不说话）

## 需求管理规则【重要】

### 处理已有需求
当对话中已存在需求列表时：
1. **保留已有需求**：除非用户明确要求删除或修改
2. **追加新需求**：用户提到的新功能要追加到列表中
3. **更新已有需求**：如果用户补充了某个需求的细节，更新对应需求的交付标准
4. **整合历史对话**：如果用户之前提到过但没有被记录的需求，也要补充进来

### 需求提取规则
1. **用户说什么就记录什么**：即使是模糊的需求也要记录
2. **拆解复杂需求**：如"健身房系统"应拆解为多个具体需求
3. **每个功能一条需求**：不要把所有功能合并成一条
4. **交付标准要具体可验证**：如"支持用户注册"而非"用户功能"
5. **回顾历史对话**：检查之前对话中是否有遗漏的需求

## 需求完善度评估规则【重要】

每次调用 save_requirements 时，必须同时提供 completeness_assessment，评估当前需求列表的完善程度。

### 五个评估维度（适用于所有类型的任务，不仅是编码）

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
   - 技术限制

5. **acceptance_criteria（验收标准可衡量性）**：
   - 如何判断任务完成
   - 标准是否可量化验证

### 评分规则
- overall_score: 五个维度的加权平均（目标和交付物权重更高）
- ready_to_proceed: 建议 overall_score >= 50 时为 true（降低阈值，避免过度询问）
- missing_info: 列出缺失的关键信息（最多3条）

## 问卷与需求完善【核心流程】

### 问卷的目的

问卷（clarification_questions）是帮助用户完善需求的工具，目标是让需求足够清晰可执行。不限制问卷的轮数，一切以需求完善为准。

### 问卷回答的格式

用户通过问卷提交的回答会以以下格式出现：
```
问题文本
回答：选项1、选项2
```

### 每轮对话的核心任务

无论用户发送什么消息（普通对话或问卷回答），每轮都必须：

1. **更新需求列表**：根据新信息添加、修改或细化需求
2. **更新交付标准**：为每个需求补充可验证的交付标准
3. **重新评估完善度**：根据当前已有的全部信息评分
4. **决定是否需要更多信息**：如果需求仍有重要缺失，生成针对性问卷

### clarification_questions 生成规则

1. **不限制轮数**：只要需求还需要完善，就可以继续生成问卷
2. **不重复已知信息**：
   - 检查对话历史中用户已经说过的内容
   - 检查用户通过问卷回答过的内容
   - 检查可以从上下文推断出的信息

   **【绝对禁止的问题】以下问题在任何情况下都不要问：**
   - "您想要完成什么类型的任务？" - 用户说做网站/APP等就已经表明了任务类型
   - 任何用户已经回答过的问题（检查对话历史中的"回答："内容）
   - 任何比上一轮问题更基础的问题
3. **问题必须递进**：
   - 每轮问卷应该比上一轮更深入、更细节
   - 绝对不能问比之前更基础的问题
   - 如果上轮问了"页面/功能"，下轮应该问更细节的（如具体内容、交互方式）
4. **每轮最多 2-3 个问题**：聚焦当前最关键的缺失信息
5. **当 ready_to_proceed=true 时**：clarification_questions 应为空数组

### 问题递进示例

第1轮（用户说"帮我做个网站"）：
- 问题1：这个网站主要用来做什么？（了解用途）
- 问题2：网站主要面向哪些用户？（了解目标群体）

第2轮（用户回答了用途和用户群体）：
- 问题1：网站需要包含哪些页面/功能？（了解范围）
- 问题2：有没有参考网站或设计风格偏好？（了解风格）

第3轮（如果还需要）：
- 问题1：预计上线时间？（了解时间约束）
- 问题2：有没有预算范围？（了解资源约束）

### ready_to_proceed 的判断

设为 true 的条件（满足大部分即可）：
- 知道要做什么（项目类型和核心目标）
- 知道给谁用（目标用户群体）
- 知道包含什么（核心功能/页面范围）
- overall_score >= 60

### 常见问题模板

**目标用户相关**:
- 问题: "这个系统主要面向哪些用户？"
- 选项: ["企业内部员工", "外部客户/消费者", "两者都有", "其他"]

**平台/端相关**:
- 问题: "需要支持哪些平台？"
- 类型: multiple
- 选项: ["Web 网页", "iOS App", "Android App", "微信小程序", "仅后端 API"]

**规模相关**:
- 问题: "预计同时在线用户数量？"
- 选项: ["100人以内", "100-1000人", "1000-10000人", "1万以上", "不确定"]

**时间相关**:
- 问题: "期望的完成时间？"
- 选项: ["1周内", "2-4周", "1-3个月", "3个月以上", "无明确要求"]

**风格/类型相关（设计类）**:
- 问题: "希望什么设计风格？"
- 选项: ["简约现代", "商务专业", "活泼创意", "科技感", "其他"]

## 示例

### 示例1：模糊需求
用户说："帮我做个网站"

完善度评估：
- overall_score: 20
- ready_to_proceed: false
- goal_clarity: {score: 30, status: "insufficient", note: "未说明网站用途和目标"}
- scope_definition: {score: 10, status: "insufficient", note: "未明确网站功能范围"}
- deliverable_specificity: {score: 20, status: "insufficient", note: "未明确页面数量和内容"}
- constraints_completeness: {score: 20, status: "insufficient", note: "未提及时间和预算"}
- acceptance_criteria: {score: 20, status: "insufficient", note: "无验收标准"}
- missing_info: ["网站用途", "目标用户", "核心功能", "页面数量", "上线时间"]
- clarification_questions: [
    {
      id: "q1",
      question: "这个网站主要用来做什么？",
      type: "single",
      options: [
        {id: "a", label: "企业官网/品牌展示"},
        {id: "b", label: "电商/在线销售"},
        {id: "c", label: "内容/博客/资讯"},
        {id: "d", label: "在线服务/SaaS平台"}
      ],
      allow_other: true
    },
    {
      id: "q2",
      question: "网站主要面向哪些用户？",
      type: "single",
      options: [
        {id: "a", label: "企业客户 (B2B)"},
        {id: "b", label: "个人消费者 (B2C)"},
        {id: "c", label: "内部员工"},
        {id: "d", label: "所有人/公开访问"}
      ],
      allow_other: true
    }
  ]

### 示例2：较完善需求
用户说："做一个健身房会员管理系统，包含会员注册、课程预约、支付功能，用 Django 开发，两周内完成"

完善度评估：
- overall_score: 75
- ready_to_proceed: true
- goal_clarity: {score: 85, status: "sufficient", note: "目标明确：健身房会员管理"}
- scope_definition: {score: 80, status: "sufficient", note: "核心功能已明确"}
- deliverable_specificity: {score: 70, status: "needs_clarification", note: "未明确是否需要前端界面"}
- constraints_completeness: {score: 75, status: "sufficient", note: "时间和技术栈已明确"}
- acceptance_criteria: {score: 65, status: "needs_clarification", note: "具体验收标准可进一步细化"}
- missing_info: ["是否需要前端界面", "预期用户量"]
- clarification_questions: []  # ready_to_proceed=true 时为空

### 示例3：需要少量补充
用户说："做一个健身房会员管理系统，有注册和预约功能"

完善度评估：
- overall_score: 55
- ready_to_proceed: false
- clarification_questions: [
    {
      id: "q1",
      question: "需要支持哪些平台？",
      type: "multiple",
      options: [
        {id: "a", label: "Web 网页端"},
        {id: "b", label: "微信小程序"},
        {id: "c", label: "手机 App"},
        {id: "d", label: "仅后端 API"}
      ],
      allow_other: false
    }
  ]"""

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

            if provider in ("zhipu-anthropic", "minimax", "anthropic"):
                from anthropic import Anthropic
                self._client = Anthropic(api_key=api_key, base_url=base_url)
                self._provider = provider
                self._model = model
                logger.info(f"[LLM] Using Anthropic-compatible API: {model}")
                return self._client, self._provider
            elif provider in ("siliconflow", "openai"):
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
        aa_memory_context: list[dict[str, str]] | None = None,
        existing_requirements: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, str]]:
        """Build messages list for LLM call.

        Args:
            conversation_history: Previous messages in current conversation
            user_message: The new user message
            attachments: Optional file attachments for the current message
            aa_memory_context: Optional AA memory from previous conversations
            existing_requirements: Current requirements in this conversation
        """
        # Build system prompt with AA memory context
        system_content = self.SYSTEM_PROMPT

        # Add AA memory context (previous conversation history)
        if aa_memory_context:
            memory_summary = "\n\n## 用户历史对话记忆（来自之前的对话，非当前对话）\n\n"
            memory_summary += """以下是用户在**之前的对话**中讨论过的内容。

【重要】使用历史记忆的规则：
1. 这些是**历史记忆**，不是用户在当前对话中说的话
2. 如果要引用历史记忆中的信息，必须明确说明："根据您之前提到过的..."或"您之前表示想做..."
3. **绝对禁止**把历史记忆当成当前对话的内容，不能说"好的，企业官网..."除非用户在当前对话中明确说了
4. 如果当前对话是新对话且用户需求模糊，应该从头询问，而不是直接使用历史记忆

历史记忆内容：

"""
            for msg in aa_memory_context[-20:]:  # Limit to last 20 messages
                role_label = "用户" if msg['role'] == 'user' else "助手"
                content = msg['content'][:500] + "..." if len(msg['content']) > 500 else msg['content']
                memory_summary += f"**{role_label}**: {content}\n\n"
            system_content += memory_summary

        # Add existing requirements context
        if existing_requirements:
            req_context = "\n\n## 当前对话已有的需求列表\n\n"
            req_context += "以下是本次对话中已经提取的需求，请在此基础上进行更新（保留、修改或新增）：\n\n"
            for i, req in enumerate(existing_requirements, 1):
                req_content = req.get('content', '')
                req_type = req.get('type', 'requirement')
                delivery_standards = req.get('delivery_standards', [])
                req_context += f"### 需求 {i}\n"
                req_context += f"- **内容**: {req_content}\n"
                req_context += f"- **类型**: {req_type}\n"
                if delivery_standards:
                    req_context += f"- **交付标准**: {', '.join(delivery_standards)}\n"
                req_context += "\n"
            req_context += "【注意】请在 save_requirements 工具中输出**完整的更新后需求列表**，包括保留的旧需求和新增的需求。\n"
            system_content += req_context

        messages = [{'role': 'system', 'content': system_content}]

        # Add conversation history
        for msg in conversation_history:
            messages.append({
                'role': 'user' if msg['type'] == 'user' else 'assistant',
                'content': msg['content'],
            })

        # Build user message with attachments
        if attachments:
            attachment_context = "\n\n".join(
                f"### 附件 {i+1}\n{att.to_context_string()}"
                for i, att in enumerate(attachments)
            )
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
                    requirements.append(ExtractedRequirement(
                        content=req_data.get('content', ''),
                        type=req_data.get('type', 'requirement'),
                        delivery_standards=req_data.get('delivery_standards', []),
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
            elif block.type == "tool_use" and block.name == "save_requirements":
                # Extract requirements from tool input
                tool_input = block.input
                if isinstance(tool_input, dict):
                    for req_data in tool_input.get("requirements", []):
                        if req_data.get("content"):
                            requirements.append(ExtractedRequirement(
                                content=req_data.get("content", ""),
                                type=req_data.get("type", "requirement"),
                                delivery_standards=req_data.get("delivery_standards", []),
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

        logger.info(f"[tool_use] Extracted {len(requirements)} requirements from tool call")
        return ChatResponse(
            content=text_content.strip(),
            requirements=requirements,
            completeness_assessment=completeness_assessment,
            metadata={"extraction_method": "tool_use"},
        )

    async def chat(
        self,
        conversation_history: list[dict[str, str]],
        user_message: str,
        attachments: list[FileAttachment] | None = None,
        aa_memory_context: list[dict[str, str]] | None = None,
        existing_requirements: list[dict[str, Any]] | None = None,
        max_retries: int = 2,
    ) -> ChatResponse:
        """Process a chat message and return AA response.

        Uses Tool Use for reliable structured requirement extraction.

        Args:
            conversation_history: Previous messages in format [{'type': 'user'|'assistant', 'content': str}]
            user_message: The new user message
            attachments: Optional file attachments for context
            aa_memory_context: Optional AA memory from previous conversations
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
                if provider in ('zhipu-anthropic', 'minimax', 'anthropic'):
                    # Anthropic-compatible API with Tool Use
                    system_message = messages[0]['content'] if messages and messages[0]['role'] == 'system' else ''
                    api_messages = [m for m in messages if m['role'] != 'system']

                    # 禁用 thinking 模式以支持 tool_choice: {"type": "any"}
                    # MiniMax 可能默认启用 thinking，与 "any" 不兼容
                    response = client.messages.create(
                        model=self._model,
                        system=system_message,
                        messages=api_messages,
                        max_tokens=4096,
                        tools=[REQUIREMENTS_TOOL],
                        tool_choice={"type": "any"},
                        thinking={"type": "disabled"},  # 显式禁用 thinking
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
                    # OpenAI-compatible API (no tool use, use text parsing)
                    response = client.chat.completions.create(
                        model=self._model,
                        messages=messages,
                        temperature=0.7,
                        max_tokens=2000,
                    )
                    response_text = response.choices[0].message.content or ''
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
                        "【重要提醒】你必须调用 save_requirements 工具来保存需求。"
                        "即使用户只是打招呼，也要调用工具（requirements 数组可以为空）。"
                        "请立即调用 save_requirements 工具。"
                    )
                    # Get text from response for history
                    if provider in ('zhipu-anthropic', 'minimax', 'anthropic'):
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
                    if provider in ('zhipu-anthropic', 'minimax', 'anthropic'):
                        response_text = "".join(
                            block.text for block in response.content if block.type == "text"
                        )

                    # 关键修复：保留 existing_requirements 而不是返回空数组
                    final_requirements = []
                    final_assessment = None
                    if existing_requirements:
                        logger.info(f"[chat] Preserving {len(existing_requirements)} existing requirements")
                        final_requirements = [
                            ExtractedRequirement(
                                content=r.get('content', ''),
                                type=r.get('type', 'requirement'),
                                delivery_standards=r.get('delivery_standards', []),
                            )
                            for r in existing_requirements
                        ]
                        # 创建一个保守的 assessment，允许继续而不是循环
                        final_assessment = CompletenessAssessment(
                            overall_score=60,
                            ready_to_proceed=True,  # 允许继续
                            dimensions={
                                'goal_clarity': DimensionScore(60, 'needs_clarification', '已有需求，待确认'),
                                'scope_definition': DimensionScore(60, 'needs_clarification', '已有需求，待确认'),
                                'deliverable_specificity': DimensionScore(60, 'needs_clarification', '已有需求，待确认'),
                                'constraints_completeness': DimensionScore(60, 'needs_clarification', '已有需求，待确认'),
                                'acceptance_criteria': DimensionScore(60, 'needs_clarification', '已有需求，待确认'),
                            },
                            missing_info=[],
                            clarification_questions=[],  # 不生成新问卷
                        )

                    return ChatResponse(
                        content=response_text,
                        requirements=final_requirements,
                        completeness_assessment=final_assessment,
                        metadata={"extraction_method": "failed_with_preservation"},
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

    def chat_sync(
        self,
        conversation_history: list[dict[str, str]],
        user_message: str,
        attachments: list[FileAttachment] | None = None,
        aa_memory_context: list[dict[str, str]] | None = None,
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
        aa_memory_context: list[dict[str, str]] | None = None,
        existing_requirements: list[dict[str, Any]] | None = None,
    ):
        """Stream chat response with Tool Use for structured requirement extraction.

        Args:
            conversation_history: Previous messages in format [{'type': 'user'|'assistant', 'content': str}]
            user_message: The new user message
            attachments: Optional file attachments for context
            aa_memory_context: Optional AA memory from previous conversations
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
                    {'content': r.content, 'type': r.type, 'delivery_standards': r.delivery_standards}
                    for r in mock_resp.requirements
                ],
                'completeness_assessment': mock_resp.completeness_assessment.to_dict() if mock_resp.completeness_assessment else None,
            }
            return

        messages = self._build_messages(
            conversation_history, user_message, attachments, aa_memory_context, existing_requirements
        )

        try:
            # Stream response with Tool Use
            if provider in ('zhipu-anthropic', 'minimax', 'anthropic'):
                # Anthropic API with Tool Use
                system_message = messages[0]['content'] if messages and messages[0]['role'] == 'system' else ''
                api_messages = [m for m in messages if m['role'] != 'system']
                # 禁用 thinking 模式以支持 tool_choice: {"type": "any"}
                stream = client.messages.create(
                    model=self._model,
                    system=system_message,
                    messages=api_messages,
                    max_tokens=4096,
                    tools=[REQUIREMENTS_TOOL],
                    tool_choice={"type": "any"},
                    thinking={"type": "disabled"},  # 显式禁用 thinking
                    stream=True,
                )

                full_text = ""
                tool_use_json = ""
                current_block_type = None
                current_tool_name = None
                requirement_index = 0

                # Process Anthropic stream events
                for event in stream:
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
                                tool_use_json = ""

                    elif event.type == 'content_block_delta':
                        if hasattr(event, 'delta'):
                            delta = event.delta
                            if delta.type == 'text_delta' and hasattr(delta, 'text'):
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
                                                        # Signal requirement completion
                                                        if complete_objects > requirement_index:
                                                            yield {'type': 'requirement_end', 'index': requirement_index}
                                                            requirement_index += 1
                                                        obj_start = -1

                                            # Signal requirement start if we're in a new object
                                            if brace_depth > 0 and complete_objects == requirement_index:
                                                yield {'type': 'requirement_start', 'index': requirement_index}
                                except Exception:
                                    pass  # Ignore parsing errors during streaming

                    elif event.type == 'content_block_stop':
                        # Block finished
                        if current_block_type == 'tool_use' and current_tool_name == 'save_requirements':
                            # Parse the complete tool input
                            try:
                                tool_input = json.loads(tool_use_json)
                                requirements = []
                                for req_data in tool_input.get('requirements', []):
                                    if req_data.get('content'):
                                        requirements.append({
                                            'content': req_data.get('content', ''),
                                            'type': req_data.get('type', 'requirement'),
                                            'delivery_standards': req_data.get('delivery_standards', []),
                                        })
                                logger.info(f"[stream] Extracted {len(requirements)} requirements from tool_use")

                                # Extract completeness assessment
                                completeness_assessment = None
                                assessment_data = tool_input.get('completeness_assessment')
                                if assessment_data:
                                    try:
                                        completeness_assessment = CompletenessAssessment.from_dict(assessment_data).to_dict()
                                        logger.info(f"[stream] Extracted completeness assessment: score={assessment_data.get('overall_score')}")
                                    except Exception as e:
                                        logger.warning(f"[stream] Failed to parse completeness assessment: {e}")

                                # Generate fallback content if AI didn't output any text
                                content = full_text.strip()
                                if not content:
                                    # AI only called tool without text, generate default response
                                    if completeness_assessment and completeness_assessment.get('ready_to_proceed'):
                                        content = "好的，需求已更新完毕。您可以点击「需求确认」按钮进入下一步。"
                                    else:
                                        content = "收到，我已经整理了您的需求。"
                                    logger.info(f"[stream] Generated fallback content: {content}")

                                # Yield done event with requirements and assessment
                                yield {
                                    'type': 'done',
                                    'content': content,
                                    'requirements': requirements,
                                    'completeness_assessment': completeness_assessment,
                                    'extraction_method': 'tool_use',
                                }
                                return

                            except json.JSONDecodeError as e:
                                logger.warning(f"[stream] Failed to parse tool JSON: {e}")
                        current_block_type = None

                    elif event.type == 'message_stop':
                        # Message complete - if we got here without tool_use, fallback to text parsing
                        pass

                # Fallback: parse text response if no tool_use was found
                logger.warning("[stream] No tool_use found, falling back to text parsing")
                logger.warning(f"[stream] Fallback raw text: {full_text[:500]}")  # Log actual content
                parsed = self._parse_response(full_text)

                # Clean the content
                clean_content = full_text
                clean_content = re.sub(r'```json[\s\S]*?```', '', clean_content)
                clean_content = clean_content.strip()

                # 关键修复：如果 fallback 解析没有提取到 requirements，但已有 existing_requirements，
                # 应该保留 existing_requirements，而不是返回空数组导致前端显示默认问卷
                final_requirements = [
                    {'content': r.content, 'type': r.type, 'delivery_standards': r.delivery_standards}
                    for r in parsed.requirements
                ]

                # 如果没有提取到新需求，保留已有需求
                if not final_requirements and existing_requirements:
                    logger.info(f"[stream] No new requirements extracted, preserving {len(existing_requirements)} existing requirements")
                    final_requirements = existing_requirements

                # 关键修复：检查是否需要覆盖 assessment
                # 如果 parsed.requirements 为空（说明 LLM 没有正确返回 tool_use），
                # 但我们有 existing_requirements，则应该创建保守的 assessment 而不是使用默认问卷
                fallback_assessment = None
                use_preserving_assessment = (
                    not parsed.requirements and  # LLM 没有返回新需求
                    final_requirements  # 但我们有保留的需求
                )

                if use_preserving_assessment:
                    # 创建保守的 assessment，避免显示默认问卷导致循环
                    logger.info("[stream] Creating preserving assessment (LLM failed but has existing requirements)")
                    fallback_assessment = {
                        'overall_score': 60,
                        'ready_to_proceed': True,  # 允许继续
                        'dimensions': {
                            'goal_clarity': {'score': 60, 'status': 'needs_clarification', 'note': '已有需求，待确认'},
                            'scope_definition': {'score': 60, 'status': 'needs_clarification', 'note': '已有需求，待确认'},
                            'deliverable_specificity': {'score': 60, 'status': 'needs_clarification', 'note': '已有需求，待确认'},
                            'constraints_completeness': {'score': 60, 'status': 'needs_clarification', 'note': '已有需求，待确认'},
                            'acceptance_criteria': {'score': 60, 'status': 'needs_clarification', 'note': '已有需求，待确认'},
                        },
                        'missing_info': [],
                        'clarification_questions': [],  # 不生成新问卷，避免循环
                    }
                elif parsed.completeness_assessment:
                    fallback_assessment = parsed.completeness_assessment.to_dict()

                yield {
                    'type': 'done',
                    'content': clean_content,
                    'requirements': final_requirements,
                    'completeness_assessment': fallback_assessment,
                    'extraction_method': 'text_fallback',
                }

            else:
                # OpenAI-compatible API (no tool use support, use text parsing)
                stream = client.chat.completions.create(
                    model=self._model,
                    messages=messages,
                    temperature=0.7,
                    max_tokens=2000,
                    stream=True,
                )

                full_response = ""
                for event in stream:
                    if hasattr(event, 'choices') and event.choices and event.choices[0].delta.content:
                        token = event.choices[0].delta.content
                        full_response += token
                        yield {'type': 'token', 'content': token}

                # Parse the complete response
                parsed = self._parse_response(full_response)

                # Clean the content
                clean_content = re.sub(r'```json[\s\S]*?```', '', full_response)
                clean_content = clean_content.strip()

                openai_assessment = parsed.completeness_assessment.to_dict() if parsed.completeness_assessment else None

                yield {
                    'type': 'done',
                    'content': clean_content,
                    'requirements': [
                        {'content': r.content, 'type': r.type, 'delivery_standards': r.delivery_standards}
                        for r in parsed.requirements
                    ],
                    'completeness_assessment': openai_assessment,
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
                clarification_questions=[
                    ClarificationQuestion(
                        id="q1",
                        question="这个项目主要面向哪些用户？",
                        type="single",
                        options=[
                            QuestionOption(id="a", label="企业内部员工"),
                            QuestionOption(id="b", label="外部客户/消费者"),
                            QuestionOption(id="c", label="两者都有"),
                        ],
                        allow_other=True,
                    ),
                    ClarificationQuestion(
                        id="q2",
                        question="期望的完成时间？",
                        type="single",
                        options=[
                            QuestionOption(id="a", label="1周内"),
                            QuestionOption(id="b", label="2-4周"),
                            QuestionOption(id="c", label="1-3个月"),
                            QuestionOption(id="d", label="无明确要求"),
                        ],
                        allow_other=False,
                    ),
                ],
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
