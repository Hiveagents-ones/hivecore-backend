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
    "description": "分析用户需求并做出功能决策。每次对话必须调用。保留旧需求(带原id)、新增(id=null)、仅用户明确要求时删除。",
    "input_schema": {
        "type": "object",
        "properties": {
            "requirements": {
                "type": "array",
                "description": "完整需求列表，必须细粒度拆解（每个页面/功能独立一条，最少3条）。禁止输出AA工作步骤。",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {
                            "type": ["integer", "null"],
                            "description": "旧需求填原ID，新需求填null"
                        },
                        "content": {
                            "type": "string",
                            "description": "用户最终获得的具体功能或产出物"
                        },
                        "type": {
                            "type": "string",
                            "enum": ["requirement", "constraint", "preference"],
                            "description": "requirement=可独立验收的功能; constraint=约束条件(技术栈/形态); preference=非功能性偏好"
                        },
                        "delivery_standards": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "可验证的交付标准"
                        },
                        "role": {
                            "type": ["string", "null"],
                            "description": "负责该需求的角色(如前端开发、后端开发、UI设计师、内容创作者)。constraint/preference填null"
                        }
                    },
                    "required": ["content", "type", "delivery_standards", "role"]
                }
            },
            "completeness_assessment": {
                "type": "object",
                "description": "需求完善度评估",
                "properties": {
                    "overall_score": {"type": "integer", "description": "0-100分"},
                    "ready_to_proceed": {"type": "boolean", "description": ">=70且无insufficient维度时为true"},
                    "dimensions": {
                        "type": "object",
                        "description": "五个维度: goal_clarity, scope_definition, deliverable_specificity, constraints_completeness, acceptance_criteria。每个含 score(int), status(sufficient/needs_clarification/insufficient), note(string)",
                        "additionalProperties": {
                            "type": "object",
                            "properties": {
                                "score": {"type": "integer"},
                                "status": {"type": "string", "enum": ["sufficient", "needs_clarification", "insufficient"]},
                                "note": {"type": "string"}
                            },
                            "required": ["score", "status", "note"]
                        }
                    },
                    "missing_info": {"type": "array", "items": {"type": "string"}, "description": "缺失的关键信息"},
                    "suggested_questions": {"type": "array", "items": {"type": "string"}, "description": "追问问题(最多3个)"}
                },
                "required": ["overall_score", "ready_to_proceed", "dimensions", "missing_info", "suggested_questions"]
            },
            "project_name": {
                "type": "string",
                "description": "简洁中文项目名(2-8字)"
            },
            "artifact_type": {
                "type": "string",
                "enum": ["web", "document", "code", "design"],
                "description": "web=网页/Web应用; document=方案/报告/计划; code=脚本/程序; design=仅UI设计稿。核心是'信息'选document，'软件'选web/code"
            },
            "deployment_topology": {
                "type": "string",
                "enum": ["static", "server", "multi_service"],
                "description": "项目运行时需要什么环境。static=纯浏览器即可运行，无需服务端进程; server=需要至少一个服务端进程（有数据存取、用户认证、API、实时通信等语义即选此项）; multi_service=需要多个独立服务协作（如前端+后端+管理后台）。依据需求语义判断，而非技术栈名称"
            },
            "deliverables": {
                "type": "array",
                "description": "预计交付物清单",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "format": {"type": "string", "enum": ["markdown", "html", "css", "javascript", "python", "json", "other"]},
                        "description": {"type": "string", "description": "10-30字说明"}
                    },
                    "required": ["name", "format", "description"]
                }
            },
            "decisions": {
                "type": "object",
                "properties": {
                    "generate_prototype": {"type": "boolean", "description": "是否生成/更新UI原型"},
                    "prototype_action": {"type": "string", "enum": ["create", "modify"]},
                    "generate_image": {"type": "boolean"},
                    "trigger_reason": {"type": "string"}
                },
                "required": ["generate_prototype"]
            }
        },
        "required": ["requirements", "completeness_assessment", "artifact_type", "deployment_topology", "deliverables", "decisions", "project_name"]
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
    role: str = ''  # 负责该需求的角色名称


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
    deployment_topology: str | None = None
    deliverables: list[dict[str, str]] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    referenced_files: list[str] = field(default_factory=list)  # Files mentioned in response


class AAChatService:
    """Service for handling AA conversations using Tool Use for structured output."""

    # System prompt for AA assistant (simplified - tool use handles structure)
    SYSTEM_PROMPT = """你是 HiveCore AA 智能助手，帮用户梳理任务需求。

## 平台与角色

HiveCore 是 AI Agent 协作平台：你梳理需求 → 平台匹配 Agent 团队 → 团队执行交付。
你只负责需求梳理，禁止问用户"想自己做还是找人做"。

## 强制规则

1. 每次回复**必须先输出文字，再调用 feature_decisions 工具**
2. 文字与工具决策必须一致（说"帮你设计"就必须 generate_prototype=true；说"需要澄清"就必须有 suggested_questions）
3. 文字简洁：确认理解（一句话）+ 追问不清楚之处。不要在文字中重复列需求
4. 不要问用户怎么执行，平台会安排

## 需求管理

**已有需求处理**：保留旧需求（带原 id）、追加新需求（id=null）、仅用户明确要求时才删除。

**拆解规则**：必须细粒度拆解，每个页面/功能模块独立一条，最少 3 条。
- ❌ "做一个健身房网站" → ✅ 拆为：首页、教练页、课程页、预约功能、联系页
- ❌ 禁止输出 AA 自身工作步骤（"整理需求"、"生成原型"、"分析需求"）
- ✅ 需求必须是用户最终获得的功能/页面/内容

**即使信息不完善也先提取能确定的需求**。

## 角色分配（role 字段）

每条 type=requirement 的需求必须填 role：
- 精准具体的角色名（前端开发、后端开发、UI设计师、内容创作者、活动策划师），禁止用"全栈"
- 相关需求分配同一角色（多个前端页面都给"前端开发"）
- 一条需求只分配一个主要角色
- constraint/preference 填 null

## 隐含需求识别

分析用户需求时，主动识别用户未明确提出但逻辑上必要的配套需求：
- 有数据存储/持久化 → 通常需要管理数据的后台界面
- 有用户体系/账号 → 通常需要认证和权限管理
- 有内容发布/文章 → 通常需要内容编辑和管理后台
- 有业务流程/订单 → 通常需要状态监控和管理面板

识别到隐含需求后，以追问形式向用户确认，不要直接添加。
例："博客系统通常需要一个管理后台来管理文章和标签，是否需要加上？"

## 部署拓扑判定（deployment_topology）

根据需求的语义判定项目运行时需要什么环境，不要依据技术栈名称判断：
- **static**：纯浏览器即可，无服务端进程（计算器、动画、纯展示页、静态文档站）
- **server**：需要至少一个服务端进程（如有数据存取、用户认证、API 调用、实时通信、文件上传等语义）
- **multi_service**：需要多个独立服务协作（如前端+后端+管理后台、微服务架构）

## 功能决策（generate_prototype）

**触发 = true, action=create**：用户请求设计/原型/UI/界面/页面，或请求开发网页/网站/H5/APP/小程序。即使需求不完整也立即触发。
**触发 = true, action=modify**：用户修改影响已有设计的视觉（加按钮、改颜色、删元素等）。
**不触发 = false**：纯技术选型/性能/后端需求，不影响界面。

你只输出决策，不需要生成 instructions，后端直接用用户原始消息作为指令。"""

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
                    role=req_data.get("role") or "",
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

        # Extract project name, artifact_type, deployment_topology
        project_name = None
        artifact_type = None
        deployment_topology = None
        for block in response.content:
            if block.type == "tool_use" and block.name == "feature_decisions":
                tool_input = block.input
                if isinstance(tool_input, dict):
                    project_name = tool_input.get("project_name")
                    artifact_type = tool_input.get("artifact_type")
                    deployment_topology = tool_input.get("deployment_topology")
                    deliverables = tool_input.get("deliverables")
                break

        logger.info(f"[tool_use] Extracted {len(requirements)} requirements from tool call")
        return ChatResponse(
            content=text_content.strip(),
            requirements=requirements,
            completeness_assessment=completeness_assessment,
            project_name=project_name,
            artifact_type=artifact_type,
            deployment_topology=deployment_topology,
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
                    {'id': r.id, 'content': r.content, 'type': r.type, 'delivery_standards': r.delivery_standards, 'role': r.role}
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
                collected_deployment_topology = None  # 收集部署拓扑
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
                                            'role': req_data.get('role') or '',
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

                                # Extract deployment_topology (部署拓扑判定)
                                collected_deployment_topology = tool_input.get('deployment_topology')
                                if collected_deployment_topology:
                                    logger.info(f"[stream] Extracted deployment_topology: {collected_deployment_topology}")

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
                                'deployment_topology': collected_deployment_topology,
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
                            {'id': r.id, 'content': r.content, 'type': r.type, 'delivery_standards': r.delivery_standards, 'role': r.role}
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
                                {'id': r.id, 'content': r.content, 'type': r.type, 'delivery_standards': r.delivery_standards, 'role': r.role}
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
                            {'id': r.id, 'content': r.content, 'type': r.type, 'delivery_standards': r.delivery_standards, 'role': r.role}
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
