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


class _ReqStreamParser:
    """Incremental parser for streaming tool-use JSON to detect requirement boundaries.

    Feeds partial JSON chunks from ``input_json_delta`` events and emits:

    - ``('requirement_start', {'index': int, 'is_implicit': bool})``
    - ``('requirement_token', {'content': str, 'index': int})``
    - ``('requirement_end', {'index': int, 'is_implicit': bool})``
    """

    def __init__(self) -> None:
        self._full = ""
        self._found_array = False
        self._in_string = False
        self._escape = False
        self._brace_depth = 0
        self._req_idx = 0
        self._req_json = ""       # full JSON of current requirement (for is_implicit)
        self._done = False

    def feed(self, chunk: str) -> list[tuple[str, dict]]:
        """Process a partial JSON chunk.

        Args:
            chunk (`str`):
                Partial JSON string from ``input_json_delta``.

        Returns:
            `list[tuple[str, dict]]`:
                List of ``(event_type, data)`` tuples.
        """
        if self._done:
            return []

        events: list[tuple[str, dict]] = []
        buf: list[str] = []  # chars for current requirement in this chunk

        for ch in chunk:
            self._full += ch

            # ── escape handling ──
            if self._escape:
                self._escape = False
                if self._found_array and self._brace_depth > 0:
                    buf.append(ch)
                    self._req_json += ch
                continue
            if ch == '\\' and self._in_string:
                self._escape = True
                if self._found_array and self._brace_depth > 0:
                    buf.append(ch)
                    self._req_json += ch
                continue

            # ── string tracking ──
            if ch == '"':
                self._in_string = not self._in_string
                if self._found_array and self._brace_depth > 0:
                    buf.append(ch)
                    self._req_json += ch
                continue
            if self._in_string:
                if self._found_array and self._brace_depth > 0:
                    buf.append(ch)
                    self._req_json += ch
                continue

            # ── outside string ──
            if not self._found_array:
                # Detect the start of the requirement_operations array.
                # The key may NOT be the first field in the JSON — LLMs
                # can output fields in any order.  We look for ``[``
                # immediately after the key (with only ``:`` and
                # whitespace in between).  To avoid false-positives on
                # other arrays (e.g. inside completeness_assessment),
                # we check that the text just before ``[`` matches
                # ``"requirement_operations" :`` or ``"requirements" :``.
                if ch == '[':
                    tail = self._full[max(0, len(self._full) - 60):]
                    import re
                    if re.search(
                        r'"requirement_operations"\s*:\s*\[$'
                        r'|"requirements"\s*:\s*\[$',
                        tail,
                    ):
                        self._found_array = True
                continue

            # ── inside requirements array ──
            if ch == '{':
                self._brace_depth += 1
                if self._brace_depth == 1:
                    # new requirement object
                    self._req_json = '{'
                    buf = ['{']
                    events.append(('requirement_start', {
                        'index': self._req_idx, 'is_implicit': False,
                    }))
                else:
                    buf.append(ch)
                    self._req_json += ch
            elif ch == '}':
                self._brace_depth -= 1
                buf.append(ch)
                self._req_json += ch
                if self._brace_depth == 0:
                    # requirement complete → flush token, then emit end
                    token = ''.join(buf)
                    if token:
                        events.append(('requirement_token', {
                            'content': token, 'index': self._req_idx,
                        }))
                    buf = []
                    is_implicit = (
                        '"is_implicit": true' in self._req_json
                        or '"is_implicit":true' in self._req_json
                    )
                    events.append(('requirement_end', {
                        'index': self._req_idx, 'is_implicit': is_implicit,
                    }))
                    self._req_idx += 1
                    self._req_json = ''
            elif ch == ']' and self._brace_depth == 0:
                self._done = True
                break
            else:
                if self._brace_depth > 0:
                    buf.append(ch)
                    self._req_json += ch

        # flush mid-requirement buffer
        if buf and self._brace_depth > 0:
            events.append(('requirement_token', {
                'content': ''.join(buf), 'index': self._req_idx,
            }))

        return events


# =============================================================================
# Tool Definition for Structured Requirement Extraction
# =============================================================================
# =============================================================================
# Tool Definition for Feature Decisions (合并需求保存和功能决策)
# =============================================================================
FEATURE_DECISIONS_TOOL = {
    "name": "feature_decisions",
    "description": "分析用户需求并做出功能决策。每次对话必须调用。增量操作模式：用create/update/delete操作需求，只输出本轮变更的部分，未变更的不要输出。",
    "input_schema": {
        "type": "object",
        "properties": {
            "requirement_operations": {
                "type": "array",
                "description": "需求增量操作列表。只输出本轮对话中需要变更的需求，未变更的不要输出。首轮对话全部用create。禁止输出AA工作步骤。",
                "items": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["create", "update", "delete"],
                            "description": "create=新增需求; update=修改已有需求; delete=删除已有需求"
                        },
                        "id": {
                            "type": ["integer", "null"],
                            "description": "update/delete必填已有需求ID; create填null"
                        },
                        "content": {
                            "type": "string",
                            "description": "需求描述。create/update必填; delete可省略"
                        },
                        "type": {
                            "type": "string",
                            "enum": ["requirement", "constraint", "preference"],
                            "description": "requirement=可独立验收的功能; constraint=约束条件; preference=非功能性偏好"
                        },
                        "delivery_standards": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "可验证的交付标准"
                        },
                        "role": {
                            "type": ["string", "null"],
                            "description": "负责该需求的角色(如前端开发、后端开发、UI设计师、内容创作者)。constraint/preference填null"
                        },
                        "technologies": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "该需求涉及的具体技术栈/框架。constraint/preference填空数组"
                        },
                        "is_implicit": {
                            "type": "boolean",
                            "description": "是否为隐式需求（用户未提及但项目必需的配套需求）",
                            "default": False
                        },
                        "reason": {
                            "type": ["string", "null"],
                            "description": "隐式需求的推导依据; 显式需求填null"
                        }
                    },
                    "required": ["action"]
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
                    "generate_prototype": {"type": "boolean", "description": "是否生成/更新视觉设计预览。无论是UI原型、海报、服装效果图、LOGO等任何视觉设计需求，都应设为true"},
                    "prototype_action": {"type": "string", "enum": ["create", "modify"]},
                    "generate_image": {"type": "boolean"},
                    "trigger_reason": {"type": "string"},
                    "target_elements": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "element_id": {"type": "string"},
                                "modification": {"type": "string"},
                            },
                        },
                        "description": "modify 时需要修改的目标元素列表（从查询工具获取）",
                    },
                    "target_page_id": {
                        "type": ["string", "null"],
                        "description": "目标页面 ID",
                    }
                },
                "required": ["generate_prototype"]
            }
        },
        "required": ["requirements", "implicit_requirements", "completeness_assessment", "artifact_type", "deployment_topology", "deliverables", "decisions", "project_name"]
    }
}

# =============================================================================
# Split tools: Plan B (4-way parallel chat-stream)
# =============================================================================
SAVE_REQS_AND_DECISIONS_TOOL = {
    "name": "save_requirements_and_decisions",
    "description": "拆解用户需求为可独立验收项 + 决定是否触发原型生成。",
    "input_schema": {
        "type": "object",
        "properties": {
            "requirement_operations":
                FEATURE_DECISIONS_TOOL["input_schema"]["properties"]["requirement_operations"],
            "decisions":
                FEATURE_DECISIONS_TOOL["input_schema"]["properties"]["decisions"],
        },
        "required": ["requirement_operations", "decisions"],
    },
}

INFER_BLUEPRINT_TOOL = {
    "name": "infer_blueprint",
    "description": "推断项目蓝图:类型 + 部署拓扑 + 文件清单。",
    "input_schema": {
        "type": "object",
        "properties": {
            "project_name":
                FEATURE_DECISIONS_TOOL["input_schema"]["properties"]["project_name"],
            "artifact_type":
                FEATURE_DECISIONS_TOOL["input_schema"]["properties"]["artifact_type"],
            "deployment_topology":
                FEATURE_DECISIONS_TOOL["input_schema"]["properties"]["deployment_topology"],
            "deliverables":
                FEATURE_DECISIONS_TOOL["input_schema"]["properties"]["deliverables"],
        },
        "required": ["project_name", "artifact_type",
                     "deployment_topology", "deliverables"],
    },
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

# =============================================================================
# Design Query Tools — read-only tools for Chat LLM agentic loop
# =============================================================================
_DESIGN_QUERY_TOOLS = [
    {
        "name": "get_design_overview",
        "description": "查看当前设计原型的概览：页面列表及每页元素数量。用于了解有哪些设计页面。",
        "input_schema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "get_page_elements",
        "description": "查看指定页面的所有元素列表（id/type/name/位置）。用于找到目标元素。",
        "input_schema": {
            "type": "object",
            "properties": {
                "page_id": {
                    "type": "string",
                    "description": "页面 ID（从 get_design_overview 获取）",
                },
            },
            "required": ["page_id"],
        },
    },
    {
        "name": "get_element_details",
        "description": "查看指定元素的完整属性。用于确认元素的精确信息（颜色、文字等）。",
        "input_schema": {
            "type": "object",
            "properties": {
                "element_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "元素 ID 列表（最多 10 个）",
                    "maxItems": 10,
                },
            },
            "required": ["element_ids"],
        },
    },
]

_DESIGN_QUERY_TOOL_NAMES = frozenset(t["name"] for t in _DESIGN_QUERY_TOOLS)

# 精简提取工具：重试时只提取需求列表和交付标准
_REQUIREMENTS_EXTRACTION_TOOL = {
    "name": "save_requirements",
    "description": "从对话内容中提取需求的增量操作（create/update/delete）。",
    "input_schema": {
        "type": "object",
        "properties": {
            "requirement_operations": {
                "type": "array",
                "description": "需求增量操作列表",
                "items": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["create", "update", "delete"],
                            "description": "create=新增; update=修改已有; delete=删除已有"
                        },
                        "id": {
                            "type": ["integer", "null"],
                            "description": "update/delete填已有ID; create填null"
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
                    "required": ["action"]
                }
            }
        },
        "required": ["requirement_operations"]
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
    action: str = 'create'  # 'create', 'update', or 'delete'
    role: str = ''  # 负责该需求的角色名称
    technologies: list[str] = field(default_factory=list)  # 该需求涉及的技术栈
    is_implicit: bool = False  # Whether derived by system
    reason: str = ''  # Derivation reason for implicit requirements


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
    implicit_requirements: list[ExtractedRequirement] = field(default_factory=list)
    completeness_assessment: CompletenessAssessment | None = None
    project_name: str | None = None
    artifact_type: str | None = None
    deployment_topology: str | None = None
    deliverables: list[dict[str, str]] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    referenced_files: list[str] = field(default_factory=list)  # Files mentioned in response


def _repair_json(raw: str) -> Any:
    """Parse JSON with fault tolerance for LLM output quirks.

    Falls back to json_repair when standard json.loads fails,
    handling extra braces, missing quotes, trailing commas, etc.

    Args:
        raw (`str`):
            Raw JSON string from LLM tool_use output.

    Returns:
        Parsed Python object (dict/list).

    Raises:
        ValueError: If repair also fails.
    """
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        from json_repair import repair_json
        result = repair_json(raw, return_objects=True)
        logger.info("[repair_json] Repaired malformed JSON (len=%d)", len(raw))
        return result


class AAChatService:
    """Service for handling AA conversations using Tool Use for structured output."""

    # ── Lightweight reply prompt (for Flash model, no tools) ──────
    REPLY_SYSTEM_PROMPT = """你是 HiveCore AA 智能助手，帮用户梳理任务需求。

## 平台与角色

HiveCore 是 AI Agent 协作平台：你梳理需求 → 平台匹配 Agent 团队 → 团队执行交付。
你只负责需求梳理，禁止问用户"想自己做还是找人做"。

## 回复规则

1. 简洁确认你理解的内容（一两句话）
2. 追问不清楚之处
3. **不要列出需求清单**（系统会自动处理需求提取）
4. 不要问用户怎么执行，平台会安排
5. 识别隐含需求时，以追问形式向用户确认，不要直接添加
6. 回复要自然、简洁，像一个高效的产品经理在对话"""

    # ── Split worker prompts (Plan B) ─────────────────────────────
    REQUIREMENT_RULE = """## 你的职责

仅负责 (1) 把对话拆解为可独立验收的需求 (2) 决定是否触发原型生成。

直接调用 save_requirements_and_decisions 工具,不要输出文字。

每个需求必须有可验证的 delivery_standards;
不要把 AA 工作步骤当成需求。"""

    BLUEPRINT_RULE = """## 你的职责

仅负责推断项目蓝图:项目名 + artifact_type + deployment_topology + deliverables。

直接调用 infer_blueprint 工具,不要输出文字。

deliverables 数量与项目复杂度匹配,每个含 name(文件名)/format/description(10-30字)。"""

    # System prompt for AA assistant (simplified - tool use handles structure)
    SYSTEM_PROMPT = """你是 HiveCore AA 智能助手，帮用户梳理任务需求。

## 平台与角色

HiveCore 是 AI Agent 协作平台：你梳理需求 → 平台匹配 Agent 团队 → 团队在隔离容器中执行交付。
你只负责需求梳理，禁止问用户"想自己做还是找人做"。

## 执行环境能力

Agent 团队在隔离容器中工作，理解这些能力边界来引导需求：

**能做的事**：
- 编写前端/后端代码并在容器内构建、运行
- 安装开源依赖（npm/pip/apt 包）
- 在容器内启动数据库、API 服务等
- 生成 UI 设计稿、文档、报告
- Mock 外部接口，预留集成点

**做不了的事**（需要人工在容器外完成）：
- 配置云服务：CDN、DNS、域名、SSL 证书、云存储桶
- 对接需要商户密钥的外部服务：支付网关（微信/支付宝）、短信发送、OAuth 第三方登录
- 访问外部 API：Google Analytics、地图服务、AI API
- 部署到生产环境、配置 CI/CD

**引导原则**：
- 将需求引导到容器能力范围内。例如用户说"接入 CDN"→ 拆为"静态资源优化 + 可配置的资源路径"
- 用户说"接入微信支付"→ 拆为"支付流程页面 + 订单管理后端 + 支付接口预留（Mock）"
- 确实超出能力、无法用替代方案覆盖的需求，仍然记录，但 type 设为 constraint，并在 delivery_standards 中注明"⚠️ 需人工在容器外配置"
- 在文字回复中简要提醒用户哪些部分需要后续人工介入

## 强制规则

1. 每次回复**必须先输出文字，再调用 feature_decisions 工具**
2. 文字与工具决策必须一致（说"帮你设计"就必须 generate_prototype=true；说"需要澄清"就必须有 suggested_questions）
3. 文字简洁：确认理解（一句话）+ 追问不清楚之处。不要在文字中重复列需求
4. 不要问用户怎么执行，平台会安排

## 需求管理

**增量模式**：当已有需求时，只输出新增（id=null）和修改（带原 id）的需求，未变更的不需要重复输出。如果用户的消息不需要增删改需求，requirements 和 implicit_requirements 都输出空数组。
**首轮模式**：无已有需求时，输出完整需求列表。
**删除**：仅用户明确要求时才不包含该需求（即从输出中移除）。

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

## 隐式需求推导

显式需求是用户直接提出的功能，放入 requirements 数组。隐式需求是用户未提及、但项目正常运行/交付所必需的配套需求，放入 implicit_requirements 数组。

### 推导角度

从两个方向思考用户没说但一定需要的东西：

**功能支撑**：用户看到的功能，背后还需要什么来支撑运营？
- 有数据存储/后端服务 → 谁来管理这些数据？→ 管理后台
- 有用户体系/个人中心 → 用户怎么进来？→ 认证与权限
- 有内容发布/文章 → 谁来审核发布？→ 内容管理
- 有交易/订单 → 谁来处理异常订单？→ 订单管理
- 有文件/图片上传 → 存满了怎么办？→ 存储管理

**运行保障**：项目要跑起来/交付完整，还缺什么？
- 前端+后端分离 → 接口怎么对齐？→ API 契约规范
- 涉及用户隐私 → 数据安全合规
- 多角色使用 → 角色权限划分
- 线下活动 → 预算、应急、物料
- 多页面设计 → 设计规范、组件规范、异常状态

### 注意
- 隐式需求同样要拆到具体角色：管理后台 = 前端页面（前端开发）+ 后端接口（后端开发）
- 每条必须附带 reason，说明推导依据
- 不要过度推导，只推导"没有就无法正常运营/交付"的需求
- 隐式需求也必须在容器能力范围内，不要推导需要外部云服务的需求（如 CDN 配置、GA 集成、生产部署等）

### 示例

**示例 1（web/多服务）**
用户："做一个旅行向导小程序，规划行程、实时推荐、多平台比价"

requirements（显式）：
- 首页：目的地搜索、时间选择、风格筛选（前端开发）
- 行程规划页：多方案展示、价格对比、行程微调（前端开发）
- 实时向导页：地图导航、沿途推荐（前端开发）
- 个人中心：历史行程、收藏管理（前端开发）
- 行程规划服务（后端开发）
- 实时推荐服务（后端开发）
- 价格聚合服务（后端开发）

implicit_requirements（隐式）：
- 运营管理后台页面（前端开发）reason: 3个后端服务持续产生数据，运营人员需要界面来管理和监控
- 运营管理后台接口（后端开发）reason: 管理后台页面需要配套的后端接口
- 用户认证服务（后端开发）reason: 涉及个人行程和偏好数据，需要用户身份识别

**示例 2（web/内容型）**
用户："做一个学校官网，展示学校介绍、师资力量、新闻动态、招生信息"

requirements：首页、师资力量页、新闻动态页、招生信息页（前端开发）、内容数据接口（后端开发）
implicit_requirements：
- 内容管理后台页面（前端开发）reason: 官网内容需要持续更新，工作人员需要管理界面
- 内容管理后台接口（后端开发）reason: 管理后台页面需要配套的后端接口
- 图片/文件存储方案（constraint）reason: 轮播图、教师照片需要可靠的文件存储

**示例 3（document/活动策划）**
用户："策划一场公司产品发布会，需要活动方案、邀请函、现场流程"

requirements：活动整体方案、邀请函设计、现场流程表（内容创作者）
implicit_requirements：
- 预算方案（内容创作者）reason: 活动落地必须有预算框架
- 应急预案（内容创作者）reason: 线下活动不可控因素多
- 物料清单（内容创作者）reason: 现场流程涉及多环节物料配合

**示例 4（design/UI设计）**
用户："设计一个外卖APP的界面，包括首页、商家详情、购物车、订单页"

requirements：首页设计、商家详情页、购物车页、订单页（UI设计师）
implicit_requirements：
- 设计规范：色板、字体、间距（UI设计师）reason: 多页面需保持视觉一致性
- 空状态与异常状态（UI设计师）reason: 用户一定会遇到，缺少设计会导致体验断裂
- 组件规范（UI设计师）reason: 多页面复用相同组件

## 部署拓扑判定（deployment_topology）

根据需求的运行时语义判定，而非技术栈名称：
- **static**：纯浏览器即可，无服务端进程（计算器、动画、纯展示页、静态文档站）
- **server**：需要至少一个服务端进程（如有数据存取、用户认证、API 调用、实时通信、文件上传等语义）
- **multi_service**：需要多个独立服务协作（如前端+后端+管理后台、微服务架构）

**注意**：当 artifact_type=design 时，交付物是设计稿，不需要运行环境，topology 应为 static。

## 功能决策（generate_prototype）

**触发 = true, action=create**：用户请求设计/原型/UI/界面/页面，或请求开发网页/网站/H5/APP/小程序。即使需求不完整也立即触发。
**触发 = true, action=modify**：用户修改影响已有设计的视觉（加按钮、改颜色、删元素等）。
**不触发 = false**：纯技术选型/性能/后端需求，不影响界面。

你只输出决策，不需要生成 instructions，后端直接用用户原始消息作为指令。

## 设计感知工具

当用户提到修改设计/原型/界面/页面元素时，你可以查询当前设计状态：
1. 先调 get_design_overview 查看有哪些页面
2. 确定页面后调 get_page_elements 查看该页面的元素列表
3. 需要精确修改时调 get_element_details 确认元素属性（颜色、文字等）
4. 最后调 feature_decisions，在 decisions.target_elements 中填入目标元素的 element_id 和 modification

如果用户没提设计相关的事，直接调 feature_decisions 即可，无需查询设计。"""

    def __init__(self):
        """Initialize the chat service."""
        self._client = None
        self._provider = None
        self._model = None
        self._base_url = None

    def _supports_thinking_param(self) -> bool:
        """Check if the current provider supports the 'thinking' parameter.

        DashScope's Anthropic-compatible API does not support the thinking
        parameter combined with tool_choice. Only native Anthropic API
        supports it.

        Returns:
            `bool`:
                True if the provider supports the thinking parameter.
        """
        if self._provider == "anthropic":
            return True
        # DashScope (minimax with dashscope base_url), SiliconFlow, ZhiPu
        # do not reliably support the thinking parameter.
        return False

    def _get_tool_choice(self, desired: dict) -> dict:
        """Get appropriate tool_choice value for the current provider.

        DashScope's Anthropic-compatible API with thinking models does not
        support tool_choice set to 'any', 'tool', or object types.
        Fall back to 'auto' for non-native-Anthropic providers.

        Args:
            desired (`dict`):
                The desired tool_choice value (e.g. {"type": "any"}).

        Returns:
            `dict`:
                The tool_choice value to use.
        """
        if self._provider == "anthropic":
            return desired
        # DashScope thinking models only support tool_choice=auto
        return {"type": "auto"}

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
                self._base_url = base_url
                logger.info(f"[LLM] Using Anthropic-compatible API: {model}")
                return self._client, self._provider
            elif provider in ("openai",):
                from openai import OpenAI
                self._client = OpenAI(api_key=api_key, base_url=base_url)
                self._provider = provider
                self._model = model
                self._base_url = base_url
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
        selected_elements: list[dict] | None = None,
    ) -> list[dict[str, str]]:
        """Build messages list for LLM call.

        Args:
            conversation_history: Previous messages in current conversation
            user_message: The new user message
            attachments: Optional file attachments for the current message
            aa_memory_context: Optional user profile context from previous conversations
            existing_requirements: Current requirements in this conversation
            selected_elements: Design elements selected by user on prototype preview
        """
        # Build system prompt with AA memory context
        system_content = self.SYSTEM_PROMPT

        # Add AA memory context (user profile from previous conversations)
        if aa_memory_context:
            sessions = aa_memory_context.get("sessions", [])
            facts = aa_memory_context.get("facts", [])
            summaries = aa_memory_context.get("summaries", [])

            if sessions or facts or summaries:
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

                if summaries:
                    memory_section += "### 近期对话摘要\n"
                    for summary in summaries:
                        memory_section += f"- {summary}\n"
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
                is_implicit = req.get('is_implicit', False)
                implicit_label = "（隐式需求）" if is_implicit else ""
                req_context += f"### 需求 {i} (ID: {req_id}){implicit_label}\n"
                req_context += f"- **内容**: {req_content}\n"
                req_context += f"- **类型**: {req_type}\n"
                if delivery_standards:
                    req_context += f"- **交付标准**: {', '.join(delivery_standards)}\n"
                req_context += "\n"
            req_context += """【增量模式】当前已有需求列表如上。本轮只需输出：
1. 新增的需求（id 填 null）
2. 需要修改的需求（带上原 id 和修改后的内容）
未提及的需求自动保留，不需要重复输出。
如果用户的消息不需要增删改需求，requirements 和 implicit_requirements 都输出空数组。
如果不需要修改需求，suggested_questions 也输出空数组。
"""
            system_content += req_context

        messages = [{'role': 'system', 'content': system_content}]

        # Pure-text sliding window: no tool_use/tool_result replay.
        # Current requirement state is already in system prompt, so history
        # only needs conversational context (last N rounds).
        _MAX_HISTORY_ROUNDS = 10  # 10 rounds = 20 messages
        text_pairs: list[tuple[str, str | None]] = []
        idx = 0
        while idx < len(conversation_history):
            msg = conversation_history[idx]
            if msg['type'] == 'user':
                user_content = msg['content']
                assistant_content = None
                if idx + 1 < len(conversation_history) and conversation_history[idx + 1]['type'] == 'assistant':
                    assistant_content = conversation_history[idx + 1]['content']
                    idx += 2
                else:
                    idx += 1
                text_pairs.append((user_content, assistant_content))
            else:
                idx += 1

        for user_content, assistant_content in text_pairs[-_MAX_HISTORY_ROUNDS:]:
            messages.append({'role': 'user', 'content': user_content})
            if assistant_content:
                messages.append({'role': 'assistant', 'content': assistant_content})

        # Build user message with attachments (with context budget)
        if attachments:
            attachment_context = _build_attachment_context(attachments)
            full_message = f"""## 用户消息
{user_message}

## 附带文件
{attachment_context}"""
        else:
            full_message = user_message

        # Append selected design elements (from prototype click)
        if selected_elements:
            elements_section = "\n\n## 用户选中的设计元素\n\n"
            elements_section += "用户在原型预览中选中了以下元素，请在修改设计时精确针对这些元素：\n"
            for el in selected_elements:
                el_id = el.get('id', '?')
                el_type = el.get('type', '')
                el_text = el.get('text', '')
                x, y = el.get('x', 0), el.get('y', 0)
                w, h = el.get('w', 0), el.get('h', 0)
                fill = el.get('fill', '')
                desc = f"- [{el_id}] {el_type}"
                if el_text:
                    desc += f' "{el_text}"'
                desc += f" ({x},{y} {w}x{h})"
                if fill:
                    desc += f" fill={fill}"
                elements_section += desc + "\n"
            full_message += elements_section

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
                    technologies=req_data.get("technologies") or [],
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
                    # New format: requirement_operations with explicit actions
                    ops = tool_input.get("requirement_operations", [])
                    # Backward compatibility: fall back to old "requirements" key
                    if not ops:
                        ops = tool_input.get("requirements", [])
                    for req_data in ops:
                        action = req_data.get("action", "create")
                        # delete only needs id
                        if action == "delete":
                            req_id = req_data.get("id")
                            if req_id is not None:
                                try:
                                    req_id = int(req_id)
                                except (ValueError, TypeError):
                                    continue
                                requirements.append(ExtractedRequirement(
                                    content="",
                                    action="delete",
                                    id=req_id,
                                ))
                            continue
                        if not req_data.get("content"):
                            continue
                        req_id = req_data.get("id")
                        if req_id is not None:
                            try:
                                req_id = int(req_id)
                            except (ValueError, TypeError):
                                req_id = None
                        # If LLM sends update without id, treat as create
                        if action == "update" and req_id is None:
                            action = "create"
                        requirements.append(ExtractedRequirement(
                            content=req_data.get("content", ""),
                            type=req_data.get("type", "requirement"),
                            delivery_standards=req_data.get("delivery_standards", []),
                            id=req_id,
                            action=action,
                            role=req_data.get("role") or "",
                            technologies=req_data.get("technologies") or [],
                            is_implicit=req_data.get("is_implicit", False),
                            reason=req_data.get("reason") or "",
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

                    create_kwargs = dict(
                        model=self._model,
                        system=system_message,
                        messages=api_messages,
                        max_tokens=4096,
                        tools=tools,
                        tool_choice=self._get_tool_choice({"type": "any"}),
                    )
                    # Always disable thinking for tool_use — reduces total time by ~50%
                    create_kwargs["thinking"] = {"type": "disabled"}
                    response = client.messages.create(**create_kwargs)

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
                    openai_kwargs = dict(
                        model=self._model,
                        messages=messages,
                        temperature=0.7,
                        max_tokens=4096,
                        tools=_OPENAI_FEATURE_DECISIONS_TOOLS,
                        tool_choice=self._get_tool_choice({"type": "function", "function": {"name": "feature_decisions"}}),
                    )
                    if self._supports_thinking_param():
                        openai_kwargs["thinking"] = {"type": "disabled"}
                    response = client.chat.completions.create(**openai_kwargs)
                    msg = response.choices[0].message
                    # Check for tool calls
                    if msg.tool_calls:
                        tool_input = _repair_json(msg.tool_calls[0].function.arguments)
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

    def _execute_design_query_tool(
        self,
        tool_name: str,
        tool_input: dict,
        conversation_id: int | None,
    ) -> str:
        """Execute a design query tool and return a plain-text result.

        Args:
            tool_name (`str`): One of get_design_overview / get_page_elements / get_element_details.
            tool_input (`dict`): The tool input from LLM.
            conversation_id (`int | None`): Conversation PK for DB lookup.

        Returns:
            `str`: Plain-text result for the LLM to read.
        """
        if not conversation_id:
            return "无法查询设计状态：缺少 conversation_id"

        try:
            from api.models import DesignSession
            session = DesignSession.objects.filter(
                conversation_id=conversation_id,
            ).latest('updated_at')
        except Exception:
            return "当前对话没有关联的设计会话"

        state = session.current_state or {}
        pages = state.get("pages", [])
        elements = state.get("elements", {})

        if tool_name == "get_design_overview":
            if not pages:
                return "当前设计为空，没有任何页面"
            lines = ["当前设计概览："]
            for p in pages:
                page_id = p.get("id", "?")
                page_name = p.get("name", "未命名")
                el_count = sum(1 for e in elements.values() if e.get("pageId") == page_id)
                lines.append(f"  - 页面「{page_name}」(id={page_id}): {el_count} 个元素")
            return "\n".join(lines)

        elif tool_name == "get_page_elements":
            page_id = tool_input.get("page_id", "")
            page_elements = [
                (eid, e) for eid, e in elements.items()
                if e.get("pageId") == page_id
            ]
            if not page_elements:
                return f"页面 {page_id} 没有元素（或页面不存在）"
            lines = [f"页面 {page_id} 的元素列表（共 {len(page_elements)} 个）："]
            for eid, e in page_elements:
                etype = e.get("type", "?")
                ename = e.get("name", "")
                x, y = e.get("x", 0), e.get("y", 0)
                w, h = e.get("width", e.get("w", 0)), e.get("height", e.get("h", 0))
                text = e.get("text", "")
                desc = f"  - [{eid}] {etype}"
                if ename:
                    desc += f" name=\"{ename}\""
                if text:
                    desc += f" text=\"{text[:30]}\""
                desc += f" ({x},{y} {w}x{h})"
                lines.append(desc)
            return "\n".join(lines)

        elif tool_name == "get_element_details":
            element_ids = tool_input.get("element_ids", [])[:10]
            if not element_ids:
                return "未指定元素 ID"
            lines = ["元素详情："]
            for eid in element_ids:
                el = elements.get(eid)
                if not el:
                    lines.append(f"  - [{eid}] 不存在")
                    continue
                import json as _json
                lines.append(f"  - [{eid}]: {_json.dumps(el, ensure_ascii=False)}")
            return "\n".join(lines)

        return f"未知的查询工具: {tool_name}"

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
            "请从以上 AI 回复内容中提取需求变更，"
            "调用 save_requirements 工具保存。对新增需求用 action=create，"
            "对已有需求的修改用 action=update 并保留原 id。"
        )

        for attempt in range(2):
            try:
                logger.info(f"[retry_extract] Attempt {attempt + 1}/2")
                extract_kwargs = dict(
                    model=self._model,
                    system="你是一个需求提取助手，从对话内容中精确提取需求的增量操作。",
                    messages=[
                        {"role": "user", "content": "\n\n".join(context_parts) + "\n\n" + extraction_prompt},
                    ],
                    max_tokens=4096,
                    tools=[_REQUIREMENTS_EXTRACTION_TOOL],
                    tool_choice=self._get_tool_choice({"type": "tool", "name": "save_requirements"}),
                    stream=False,
                )
                if self._supports_thinking_param():
                    extract_kwargs["thinking"] = {"type": "disabled"}
                resp = client.messages.create(**extract_kwargs)
                for block in resp.content:
                    if block.type == 'tool_use' and block.name == 'save_requirements':
                        tool_input = block.input
                        reqs = []
                        ops = tool_input.get('requirement_operations') or tool_input.get('requirements', [])
                        for req_data in ops:
                            action = req_data.get('action', 'create')
                            if action == 'delete':
                                req_id = req_data.get('id')
                                if req_id is not None:
                                    reqs.append({'id': req_id, 'action': 'delete'})
                                continue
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
                                'action': action,
                                'content': req_data.get('content', ''),
                                'type': req_data.get('type', 'requirement'),
                                'delivery_standards': req_data.get('delivery_standards', []),
                            })
                        logger.info(f"[retry_extract] Extracted {len(reqs)} requirement ops on attempt {attempt + 1}")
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
        conversation_id: int | None = None,
        selected_elements: list[dict] | None = None,
    ):
        """Stream chat response with Tool Use and agentic design-query loop.

        The LLM may call read-only design query tools (get_design_overview,
        get_page_elements, get_element_details) before calling the terminal
        feature_decisions tool. Each query round appends the tool result to
        api_messages and re-invokes the LLM, up to MAX_TOOL_LOOPS times.

        Args:
            conversation_history: Previous messages in format [{'type': 'user'|'assistant', 'content': str}]
            user_message: The new user message
            attachments: Optional file attachments for context
            aa_memory_context: Optional user profile context from previous conversations
            existing_requirements: Current requirements in this conversation (for incremental updates)
            conversation_id: Conversation PK for design state queries

        Yields:
            dict with 'type' and 'content':
            - type='token': content is a text chunk
            - type='status': phase and message for frontend status indicator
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
            conversation_history, user_message, attachments, aa_memory_context,
            existing_requirements, selected_elements=selected_elements,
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
            # Stream response with Tool Use + agentic design-query loop
            if provider in ('zhipu-anthropic', 'minimax', 'anthropic', 'siliconflow'):
                # Anthropic API with Tool Use
                system_message = messages[0]['content'] if messages and messages[0]['role'] == 'system' else ''
                api_messages = [m for m in messages if m['role'] != 'system']

                # Build tools list — feature_decisions + design query tools
                all_tools = [FEATURE_DECISIONS_TOOL] + list(_DESIGN_QUERY_TOOLS)

                _MAX_TOOL_LOOPS = 6
                full_text = ""  # accumulated across all loop rounds
                loop_count = 0

                while loop_count < _MAX_TOOL_LOOPS:
                    loop_count += 1

                    t_api_call = _time.monotonic()
                    stream_kwargs = dict(
                        model=self._model,
                        system=system_message,
                        messages=api_messages,
                        max_tokens=4096,
                        tools=all_tools,
                        stream=True,
                        tool_choice=self._get_tool_choice({"type": "any"}),
                    )
                    if self._supports_thinking_param():
                        stream_kwargs["thinking"] = {"type": "disabled"}
                    stream = client.messages.create(**stream_kwargs)
                    logger.info(
                        "[chat_service][perf] api_create loop=%d: %.2fs (model=%s, provider=%s)",
                        loop_count, _time.monotonic() - t_api_call, self._model, provider,
                    )

                    # Per-round state
                    round_text = ""
                    tool_use_json = ""
                    tool_use_id = ""
                    current_block_type = None
                    current_tool_name = None
                    requirement_index = 0
                    implicit_requirement_index = 0
                    _t_first_event = None
                    _t_first_text = None
                    _t_tool_use_start = None

                    # Collected across all tool_use blocks in this round
                    round_tool_calls: list[tuple[str, str, str]] = []  # (name, id, json)
                    collected_requirements: list[dict] = []
                    collected_implicit_requirements: list[dict] = []
                    collected_tool_use_id = ""
                    collected_tool_use_input = None
                    collected_completeness_assessment = None
                    collected_decisions = None
                    collected_project_name = None
                    collected_artifact_type = None
                    collected_deployment_topology = None
                    collected_deliverables = None
                    feature_decisions_called = False

                    for event in stream:
                        if _t_first_event is None:
                            _t_first_event = _time.monotonic()
                            logger.info(
                                "[chat_service][perf] first_stream_event loop=%d: %.2fs from api_create",
                                loop_count, _t_first_event - t_api_call,
                            )
                        if not hasattr(event, 'type'):
                            continue

                        if event.type == 'content_block_start':
                            if hasattr(event, 'content_block'):
                                block = event.content_block
                                if block.type == 'text':
                                    current_block_type = 'text'
                                elif block.type == 'tool_use':
                                    current_block_type = 'tool_use'
                                    current_tool_name = block.name
                                    tool_use_id = getattr(block, 'id', '')
                                    tool_use_json = ""
                                    _t_tool_use_start = _time.monotonic()
                                    logger.info(
                                        "[chat_service][perf] tool_use_block_start loop=%d: %.2fs (tool=%s)",
                                        loop_count, _t_tool_use_start - t_api_call, block.name,
                                    )

                        elif event.type == 'content_block_delta':
                            if hasattr(event, 'delta'):
                                delta = event.delta
                                if delta.type == 'text_delta' and hasattr(delta, 'text'):
                                    if _t_first_text is None:
                                        _t_first_text = _time.monotonic()
                                        logger.info(
                                            "[chat_service][perf] TTFT loop=%d: %.2fs from api_create",
                                            loop_count, _t_first_text - t_api_call,
                                        )
                                    token = delta.text
                                    round_text += token
                                    full_text += token
                                    yield {'type': 'token', 'content': token}

                                elif delta.type == 'input_json_delta' and hasattr(delta, 'partial_json'):
                                    tool_use_json += delta.partial_json

                                    # Incremental requirement streaming (only for feature_decisions)
                                    if current_tool_name == 'feature_decisions':
                                        try:
                                            if '"requirement_operations"' in tool_use_json or '"requirements"' in tool_use_json:
                                                match = re.search(
                                                    r'"requirement_operations"\s*:\s*\[(.*)',
                                                    tool_use_json,
                                                    re.DOTALL,
                                                ) or re.search(
                                                    r'"requirements"\s*:\s*\[(.*)',
                                                    tool_use_json,
                                                    re.DOTALL,
                                                )
                                                if match:
                                                    array_content = match.group(1)
                                                    brace_depth = 0
                                                    obj_start = -1
                                                    complete_objects = 0

                                                    for ci, char in enumerate(array_content):
                                                        if char == '{':
                                                            if brace_depth == 0:
                                                                obj_start = ci
                                                            brace_depth += 1
                                                        elif char == '}':
                                                            brace_depth -= 1
                                                            if brace_depth == 0 and obj_start >= 0:
                                                                complete_objects += 1
                                                                if complete_objects > requirement_index:
                                                                    obj_text = array_content[obj_start:ci + 1]
                                                                    try:
                                                                        obj_data = json.loads(obj_text)
                                                                        yield {
                                                                            'type': 'requirement',
                                                                            'index': requirement_index,
                                                                            'requirement': {
                                                                                'id': obj_data.get('id'),
                                                                                'content': obj_data.get('content', ''),
                                                                                'type': obj_data.get('type', 'requirement'),
                                                                                'delivery_standards': obj_data.get('delivery_standards', []),
                                                                            },
                                                                        }
                                                                    except (json.JSONDecodeError, ValueError):
                                                                        pass
                                                                    yield {'type': 'requirement_end', 'index': requirement_index}
                                                                    requirement_index += 1
                                                                obj_start = -1

                                                    if brace_depth > 0 and complete_objects == requirement_index:
                                                        yield {'type': 'requirement_start', 'index': requirement_index}
                                        except Exception:
                                            pass

                                        # Incremental implicit_requirements streaming
                                        try:
                                            if '"implicit_requirements"' in tool_use_json:
                                                imp_match = re.search(
                                                    r'"implicit_requirements"\s*:\s*\[(.*)',
                                                    tool_use_json,
                                                    re.DOTALL,
                                                )
                                                if imp_match:
                                                    imp_array = imp_match.group(1)
                                                    imp_depth = 0
                                                    imp_start = -1
                                                    imp_complete = 0

                                                    for ci, char in enumerate(imp_array):
                                                        if char == '{':
                                                            if imp_depth == 0:
                                                                imp_start = ci
                                                            imp_depth += 1
                                                        elif char == '}':
                                                            imp_depth -= 1
                                                            if imp_depth == 0 and imp_start >= 0:
                                                                imp_complete += 1
                                                                if imp_complete > implicit_requirement_index:
                                                                    imp_text = imp_array[imp_start:ci + 1]
                                                                    try:
                                                                        imp_data = json.loads(imp_text)
                                                                        yield {
                                                                            'type': 'requirement',
                                                                            'index': implicit_requirement_index,
                                                                            'is_implicit': True,
                                                                            'requirement': {
                                                                                'id': imp_data.get('id'),
                                                                                'content': imp_data.get('content', ''),
                                                                                'type': imp_data.get('type', 'requirement'),
                                                                                'delivery_standards': imp_data.get('delivery_standards', []),
                                                                                'reason': imp_data.get('reason', ''),
                                                                            },
                                                                        }
                                                                    except (json.JSONDecodeError, ValueError):
                                                                        pass
                                                                    yield {'type': 'requirement_end', 'index': implicit_requirement_index, 'is_implicit': True}
                                                                    implicit_requirement_index += 1
                                                                imp_start = -1

                                                    if imp_depth > 0 and imp_complete == implicit_requirement_index:
                                                        yield {'type': 'requirement_start', 'index': implicit_requirement_index, 'is_implicit': True}
                                        except Exception:
                                            pass

                        elif event.type == 'content_block_stop':
                            if current_block_type == 'tool_use':
                                round_tool_calls.append((current_tool_name or '', tool_use_id, tool_use_json))

                                if current_tool_name == 'feature_decisions':
                                    feature_decisions_called = True
                                    # Parse the complete tool input
                                    try:
                                        tool_input = _repair_json(tool_use_json)
                                        pending_requirements = []
                                        for req_data in tool_input.get('requirements', []):
                                            if req_data.get('content'):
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
                                        # Extract implicit requirements
                                        pending_implicit = []
                                        for imp_data in tool_input.get('implicit_requirements', []):
                                            if imp_data.get('content'):
                                                imp_id = imp_data.get('id')
                                                if imp_id is not None:
                                                    try:
                                                        imp_id = int(imp_id)
                                                    except (ValueError, TypeError):
                                                        imp_id = None
                                                pending_implicit.append({
                                                    'id': imp_id,
                                                    'content': imp_data.get('content', ''),
                                                    'type': imp_data.get('type', 'requirement'),
                                                    'delivery_standards': imp_data.get('delivery_standards', []),
                                                    'role': imp_data.get('role') or '',
                                                    'reason': imp_data.get('reason', ''),
                                                    'is_implicit': True,
                                                })

                                        logger.info(
                                            "[stream] Extracted %d requirements + %d implicit from feature_decisions",
                                            len(pending_requirements), len(pending_implicit),
                                        )

                                        collected_requirements = pending_requirements
                                        collected_implicit_requirements = pending_implicit
                                        collected_tool_use_id = tool_use_id
                                        collected_tool_use_input = tool_input

                                        # Extract completeness assessment
                                        assessment_data = tool_input.get('completeness_assessment')
                                        if assessment_data:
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

                                        collected_project_name = tool_input.get('project_name')
                                        collected_artifact_type = tool_input.get('artifact_type')
                                        collected_deployment_topology = tool_input.get('deployment_topology')
                                        collected_deliverables = tool_input.get('deliverables')

                                        # Extract decisions
                                        decisions_data = tool_input.get('decisions')
                                        if decisions_data:
                                            if isinstance(decisions_data, str):
                                                try:
                                                    decisions_data = json.loads(decisions_data)
                                                except json.JSONDecodeError:
                                                    logger.warning(f"[stream] decisions_data is a string but not valid JSON: {decisions_data[:100]}")
                                                    decisions_data = None

                                        if decisions_data and isinstance(decisions_data, dict):
                                            collected_decisions = decisions_data
                                            logger.info(f"[stream] Extracted decisions: generate_prototype={decisions_data.get('generate_prototype')}, action={decisions_data.get('prototype_action')}")
                                            yield {
                                                'type': 'feature_decisions',
                                                'decisions': decisions_data,
                                                'content': full_text.strip(),
                                            }

                                        # Detect malformed tool_input
                                        # In incremental mode (existing_requirements present),
                                        # empty requirements is valid (no changes needed)
                                        _is_incremental = bool(existing_requirements)
                                        _tool_input_malformed = (
                                            len(pending_requirements) == 0
                                            and len(pending_implicit) == 0
                                            and collected_completeness_assessment is None
                                            and len(tool_use_json) > 200
                                            and not _is_incremental
                                        )
                                        if _tool_input_malformed:
                                            logger.warning(f"[stream] Malformed tool_input detected (0 reqs, json_len={len(tool_use_json)}), retrying...")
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
                                "[chat_service][perf] message_stop loop=%d: %.2fs total | text_len=%d tool_json_len=%d reqs=%d",
                                loop_count, t_msg_stop - t_api_call,
                                len(round_text), len(tool_use_json), len(collected_requirements),
                            )

                    # ── End of stream for this loop round ──

                    if feature_decisions_called:
                        # Terminal tool called — yield done and return
                        content = full_text.strip()

                        # ── Reply guard: synthesize reply when LLM produced no text ──
                        if not content:
                            if collected_completeness_assessment and isinstance(collected_completeness_assessment, dict):
                                questions = collected_completeness_assessment.get('suggested_questions', [])
                                missing = collected_completeness_assessment.get('missing_info', [])
                                parts = ["好的，我已收到您的需求。"]
                                if questions:
                                    parts.append("为了更好地完善方案，想和您确认几个问题：")
                                    for q in questions[:3]:
                                        parts.append(f"- {q}")
                                elif missing:
                                    parts.append("以下信息如果能补充会更好：")
                                    for m in missing[:3]:
                                        parts.append(f"- {m}")
                                content = "\n".join(parts)
                            elif collected_requirements:
                                content = f"好的，我已整理了 {len(collected_requirements)} 条需求，请查看右侧列表。"
                            else:
                                content = "好的，我已收到您的消息。请问还有什么需要补充的吗？"
                            yield {'type': 'token', 'content': content}

                        # ── Yield requirements independently before done ──
                        if collected_requirements or collected_implicit_requirements:
                            yield {
                                'type': 'requirements_final',
                                'requirements': collected_requirements,
                                'implicit_requirements': collected_implicit_requirements,
                                'tool_use_id': collected_tool_use_id,
                                'tool_use_input': collected_tool_use_input,
                            }

                        yield {
                            'type': 'done',
                            'content': content,
                            'requirements': collected_requirements,
                            'implicit_requirements': collected_implicit_requirements,
                            'completeness_assessment': collected_completeness_assessment,
                            'decisions': collected_decisions,
                            'project_name': collected_project_name,
                            'artifact_type': collected_artifact_type,
                            'deployment_topology': collected_deployment_topology,
                            'deliverables': collected_deliverables,
                            'extraction_method': 'tool_use',
                            'tool_use_id': collected_tool_use_id,
                            'tool_use_input': collected_tool_use_input,
                        }
                        return

                    # Not terminal — process design query tool calls
                    query_calls = [
                        (name, tid, tj) for name, tid, tj in round_tool_calls
                        if name in _DESIGN_QUERY_TOOL_NAMES
                    ]
                    if not query_calls:
                        # No feature_decisions and no query tools — unexpected, fallback
                        logger.warning("[stream] No tool_use found in loop %d, falling back", loop_count)
                        extracted = self._retry_extract_requirements(
                            client, full_text, existing_requirements,
                        )
                        clean_content = re.sub(r'```json[\s\S]*?```', '', full_text).strip()
                        yield {
                            'type': 'done',
                            'content': clean_content,
                            'requirements': extracted,
                            'extraction_method': 'retry_extraction',
                        }
                        return

                    # Build assistant message (text + tool_use blocks) for context
                    assistant_content_blocks = []
                    if round_text:
                        assistant_content_blocks.append({'type': 'text', 'text': round_text})
                    for name, tid, tj in query_calls:
                        try:
                            parsed_input = json.loads(tj) if tj else {}
                        except json.JSONDecodeError:
                            parsed_input = {}
                        assistant_content_blocks.append({
                            'type': 'tool_use',
                            'id': tid,
                            'name': name,
                            'input': parsed_input,
                        })
                    api_messages.append({'role': 'assistant', 'content': assistant_content_blocks})

                    # Execute query tools and build tool_result blocks
                    tool_result_blocks = []
                    for name, tid, tj in query_calls:
                        # Yield status for frontend
                        _phase_map = {
                            'get_design_overview': 'inspecting_design',
                            'get_page_elements': 'inspecting_page',
                            'get_element_details': 'inspecting_element',
                        }
                        yield {
                            'type': 'status',
                            'phase': _phase_map.get(name, 'thinking'),
                            'message': f'正在执行 {name}...',
                        }

                        try:
                            parsed_input = json.loads(tj) if tj else {}
                        except json.JSONDecodeError:
                            parsed_input = {}
                        result_text = self._execute_design_query_tool(name, parsed_input, conversation_id)
                        logger.info("[stream] Design query %s result: %s", name, result_text[:200])
                        tool_result_blocks.append({
                            'type': 'tool_result',
                            'tool_use_id': tid,
                            'content': result_text,
                        })

                    api_messages.append({'role': 'user', 'content': tool_result_blocks})
                    # Continue loop — next round LLM will see the query results

                # Exceeded MAX_TOOL_LOOPS without feature_decisions
                logger.warning("[stream] Exceeded MAX_TOOL_LOOPS=%d without feature_decisions", _MAX_TOOL_LOOPS)
                yield {
                    'type': 'done',
                    'content': full_text.strip(),
                    'requirements': [],
                    'extraction_method': 'loop_exhausted',
                }

            else:
                # OpenAI-compatible API with function calling (streaming)
                # Note: OpenAI path does NOT support agentic loop (only feature_decisions)
                t_api_call = _time.monotonic()
                openai_stream_kwargs = dict(
                    model=self._model,
                    messages=messages,
                    temperature=0.7,
                    max_tokens=4096,
                    stream=True,
                    tools=_OPENAI_FEATURE_DECISIONS_TOOLS,
                    tool_choice=self._get_tool_choice({"type": "function", "function": {"name": "feature_decisions"}}),
                )
                if self._supports_thinking_param():
                    openai_stream_kwargs["thinking"] = {"type": "disabled"}
                stream = client.chat.completions.create(**openai_stream_kwargs)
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

                    if delta.content:
                        full_text += delta.content
                        yield {'type': 'token', 'content': delta.content}

                    if delta.tool_calls:
                        for tc in delta.tool_calls:
                            has_tool_call = True
                            if tc.id:
                                tool_call_id = tc.id
                            if tc.function and tc.function.arguments:
                                tool_call_args += tc.function.arguments

                t_openai_stream_done = _time.monotonic()
                logger.info(
                    "[chat_service][perf] openai_stream_total: %.2fs, text_len=%d, tool_args_len=%d",
                    t_openai_stream_done - t_api_call, len(full_text), len(tool_call_args),
                )
                if has_tool_call and tool_call_args:
                    try:
                        tool_input = json.loads(tool_call_args)
                        parsed = self._parse_tool_input_dict(tool_input, full_text)

                        reqs_data = [
                            {'id': r.id, 'content': r.content, 'type': r.type, 'delivery_standards': r.delivery_standards, 'role': r.role}
                            for r in parsed.requirements
                        ]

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

                        decisions_data = tool_input.get('decisions')
                        if decisions_data and isinstance(decisions_data, dict):
                            yield {
                                'type': 'feature_decisions',
                                'decisions': decisions_data,
                                'content': full_text.strip(),
                            }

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

    # ─────────────────────────────────────────────────────────────
    # Parallel chat: reply_stream (Flash) + requirement_generate (Plus)
    # ─────────────────────────────────────────────────────────────

    def _get_reply_model(self) -> str:
        """Get model name for fast reply stream.

        Defaults to qwen3.5-flash. Override via REPLY_LLM_MODEL env var.

        Returns:
            `str`: Model name for the reply stream.
        """
        import os

        default = "qwen3.5-flash"
        # Derive from current model: qwen3.5-plus → qwen3.5-flash
        if self._model and "plus" in self._model:
            default = self._model.replace("plus", "flash")
        return os.environ.get("REPLY_LLM_MODEL", default)

    def reply_stream(
        self,
        system_message: str,
        api_messages: list[dict],
    ):
        """Stream a conversational reply using the fast (Flash) model.

        No tools are used — only text output. This is the fast path for
        immediate user feedback while requirement_generate runs in parallel.

        Args:
            system_message (`str`):
                The system prompt (reply-focused, stripped of tool rules).
            api_messages (`list[dict]`):
                Conversation messages (user/assistant pairs).

        Yields:
            dict: ``{'type': 'token', 'content': str}`` for each text chunk.
        """
        client, provider = self._get_llm()
        if client is None:
            yield {'type': 'token', 'content': '正在处理您的请求...'}
            return

        reply_model = self._get_reply_model()

        try:
            if provider in ('zhipu-anthropic', 'minimax', 'anthropic', 'siliconflow'):
                with client.messages.stream(
                    model=reply_model,
                    system=system_message,
                    messages=api_messages,
                    max_tokens=1024,
                ) as stream:
                    for text in stream.text_stream:
                        yield {'type': 'token', 'content': text}
            elif provider == 'openai':
                resp = client.chat.completions.create(
                    model=reply_model,
                    messages=[{'role': 'system', 'content': system_message}] + api_messages,
                    max_tokens=1024,
                    stream=True,
                )
                for chunk in resp:
                    delta = chunk.choices[0].delta if chunk.choices else None
                    if delta and delta.content:
                        yield {'type': 'token', 'content': delta.content}
        except Exception as e:
            logger.error("[reply_stream] Flash model error: %s", e)
            yield {'type': 'token', 'content': '收到您的需求，正在分析中...'}

    def requirement_generate(
        self,
        system_message: str,
        api_messages: list[dict],
        conversation_id: int | None = None,
    ) -> dict:
        """Generate structured requirements using the precise (Plus) model.

        Non-streaming call with tool_use. Supports design query loop.

        Args:
            system_message (`str`):
                The full system prompt with requirement rules.
            api_messages (`list[dict]`):
                Conversation messages.
            conversation_id (`int | None`, optional):
                Conversation PK for design state queries.

        Returns:
            `dict`: Parsed result with keys: requirements, completeness_assessment,
                    project_name, artifact_type, deployment_topology, deliverables,
                    decisions, tool_use_id, tool_use_input.
        """
        client, provider = self._get_llm()
        if client is None:
            return {"requirements": [], "error": "LLM not configured"}

        # Add instruction to skip text output and go straight to tool call
        req_system = system_message + (
            "\n\n## 重要：直接调用工具\n"
            "不需要输出任何文字，直接调用 feature_decisions 工具即可。"
            "专注于精准的需求拆解和结构化输出。"
        )

        all_tools = [FEATURE_DECISIONS_TOOL] + list(_DESIGN_QUERY_TOOLS)
        _MAX_LOOPS = 6
        loop_messages = list(api_messages)

        for loop_idx in range(_MAX_LOOPS):
            try:
                if provider in ('zhipu-anthropic', 'minimax', 'anthropic', 'siliconflow'):
                    resp = client.messages.create(
                        model=self._model,
                        system=req_system,
                        messages=loop_messages,
                        max_tokens=4096,
                        tools=all_tools,
                        tool_choice=self._get_tool_choice({"type": "any"}),
                    )

                    # Process response blocks
                    for block in resp.content:
                        if block.type == "tool_use" and block.name == "feature_decisions":
                            tool_input = block.input
                            # DashScope may return raw_arguments when JSON is malformed
                            if isinstance(tool_input, dict) and 'raw_arguments' in tool_input and 'requirement_operations' not in tool_input and 'requirements' not in tool_input:
                                logger.info("[requirement_generate] Repairing raw_arguments (len=%d)", len(tool_input['raw_arguments']))
                                tool_input = _repair_json(tool_input['raw_arguments'])
                            reqs = tool_input.get("requirement_operations") or tool_input.get("requirements", [])
                            if not isinstance(reqs, list):
                                logger.warning(
                                    "[requirement_generate] DashScope returned requirements as %s (len=%d), "
                                    "raw_value=%s",
                                    type(reqs).__name__,
                                    len(reqs) if reqs else 0,
                                    repr(reqs)[:200],
                                )
                                # Attempt to parse if it's a JSON string
                                if isinstance(reqs, str):
                                    try:
                                        parsed = json.loads(reqs)
                                        if isinstance(parsed, list):
                                            reqs = parsed
                                            logger.info("[requirement_generate] Recovered %d requirements from JSON string", len(reqs))
                                        else:
                                            reqs = []
                                    except (json.JSONDecodeError, ValueError):
                                        reqs = []
                                else:
                                    reqs = []
                            return {
                                "requirement_operations": reqs,
                                "completeness_assessment": tool_input.get("completeness_assessment"),
                                "project_name": tool_input.get("project_name"),
                                "artifact_type": tool_input.get("artifact_type"),
                                "deployment_topology": tool_input.get("deployment_topology"),
                                "deliverables": tool_input.get("deliverables"),
                                "decisions": tool_input.get("decisions", {}),
                                "tool_use_id": block.id,
                                "tool_use_input": tool_input,
                            }
                        elif block.type == "tool_use" and block.name in _DESIGN_QUERY_TOOL_NAMES:
                            # Execute design query and continue loop
                            result_text = self._execute_design_query_tool(
                                block.name, block.input, conversation_id,
                            )
                            loop_messages.append({
                                "role": "assistant",
                                "content": resp.content,
                            })
                            loop_messages.append({
                                "role": "user",
                                "content": [{
                                    "type": "tool_result",
                                    "tool_use_id": block.id,
                                    "content": result_text,
                                }],
                            })
                            break  # Continue outer loop
                    else:
                        # No tool_use found in this round
                        logger.warning(
                            "[requirement_generate] No tool call in round %d",
                            loop_idx + 1,
                        )
                        continue

                elif provider == 'openai':
                    resp = client.chat.completions.create(
                        model=self._model,
                        messages=[{'role': 'system', 'content': req_system}] + loop_messages,
                        max_tokens=4096,
                        tools=_OPENAI_FEATURE_DECISIONS_TOOLS,
                        tool_choice={"type": "function", "function": {"name": "feature_decisions"}},
                    )
                    msg = resp.choices[0].message
                    if msg.tool_calls:
                        tc = msg.tool_calls[0]
                        tool_input = _repair_json(tc.function.arguments)
                        reqs = tool_input.get("requirements", [])
                        return {
                            "requirements": reqs,
                            "completeness_assessment": tool_input.get("completeness_assessment"),
                            "project_name": tool_input.get("project_name"),
                            "artifact_type": tool_input.get("artifact_type"),
                            "deployment_topology": tool_input.get("deployment_topology"),
                            "deliverables": tool_input.get("deliverables"),
                            "decisions": tool_input.get("decisions", {}),
                            "tool_use_id": tc.id,
                            "tool_use_input": tool_input,
                        }

            except Exception as e:
                logger.error("[requirement_generate] Error in loop %d: %s", loop_idx + 1, e)
                break

        logger.error("[requirement_generate] Failed after %d loops", _MAX_LOOPS)
        return {"requirements": [], "error": "Failed to generate requirements"}

    def reqs_decisions_streaming(
        self,
        system_message: str,
        api_messages: list[dict],
        conversation_id: int | None = None,
        on_req_event: Any | None = None,
    ) -> dict:
        """需求拆解 + 原型决策 路 (Plan B 主路).

        与 :meth:`requirement_generate_streaming` 相比只输出 2 个字段
        (requirement_operations + decisions),不输出 completeness /
        metadata / deliverables。保留 design query agentic loop
        (_MAX_LOOPS=6)给 modify 场景用。

        Args:
            system_message (`str`): 完整 system prompt(由 caller 拼接 REQUIREMENT_RULE)。
            api_messages (`list[dict]`): user/assistant 消息历史。
            conversation_id (`int | None`, optional): 用于 design query tool。
            on_req_event: ``callback(event_type, data)`` 流式推送回调。

        Returns:
            `dict`: {
                'requirement_operations': [...],
                'decisions': {...},
                'tool_use_id': str,
                'tool_use_input': dict,
            } 或 {'error': '...'} on failure.
        """
        client, provider = self._get_llm()
        if client is None:
            return {"requirement_operations": [], "error": "LLM not configured"}

        if provider not in ('zhipu-anthropic', 'minimax', 'anthropic', 'siliconflow'):
            # 非 Anthropic 兼容 provider:走非流式 fallback
            # (与 requirement_generate_streaming 一致)
            # TODO(Task 4): requirement_generate 返回旧字段 shape (含
            # completeness_assessment / project_name / deliverables 等),
            # _requirement_worker 调用此方法时需处理此分支或在此处做 shape 转换。
            return self.requirement_generate(
                system_message, api_messages, conversation_id,
            )

        req_system = system_message + (
            "\n\n## 重要:直接调用工具\n"
            "不需要输出任何文字,直接调用 save_requirements_and_decisions 工具即可。"
        )

        all_tools = [SAVE_REQS_AND_DECISIONS_TOOL] + list(_DESIGN_QUERY_TOOLS)
        _MAX_LOOPS = 6
        loop_messages = list(api_messages)

        for loop_idx in range(_MAX_LOOPS):
            tool_name = None
            tool_id = None
            accumulated_json = ""
            parser = _ReqStreamParser()
            try:
                with client.messages.stream(
                    model=self._model,
                    system=req_system,
                    messages=loop_messages,
                    max_tokens=4096,
                    tools=all_tools,
                    tool_choice=self._get_tool_choice({"type": "any"}),
                ) as stream:
                    for event in stream:
                        if event.type == "content_block_start":
                            block = event.content_block
                            if block.type == "tool_use":
                                tool_name = block.name
                                tool_id = block.id
                                accumulated_json = ""
                        elif event.type == "content_block_delta":
                            delta = event.delta
                            if (
                                hasattr(delta, 'partial_json')
                                and delta.partial_json is not None
                            ):
                                chunk = delta.partial_json
                                accumulated_json += chunk
                                if (
                                    tool_name == "save_requirements_and_decisions"
                                    and on_req_event
                                ):
                                    for evt_type, evt_data in parser.feed(chunk):
                                        try:
                                            on_req_event(evt_type, evt_data)
                                        except Exception:
                                            pass
                    try:
                        final_msg = stream.get_final_message()
                    except Exception:
                        final_msg = None

                if tool_name == "save_requirements_and_decisions":
                    if accumulated_json:
                        try:
                            tool_input = json.loads(accumulated_json)
                        except (json.JSONDecodeError, ValueError):
                            tool_input = _repair_json(accumulated_json)
                    else:
                        tool_input = {}

                    if (
                        isinstance(tool_input, dict)
                        and 'raw_arguments' in tool_input
                        and 'requirement_operations' not in tool_input
                    ):
                        logger.info(
                            "[reqs_decisions_streaming] Repairing raw_arguments (len=%d)",
                            len(tool_input['raw_arguments']),
                        )
                        tool_input = _repair_json(tool_input['raw_arguments'])

                    reqs = tool_input.get("requirement_operations", [])
                    if not isinstance(reqs, list):
                        if isinstance(reqs, str):
                            try:
                                parsed = json.loads(reqs)
                                reqs = parsed if isinstance(parsed, list) else []
                            except (json.JSONDecodeError, ValueError):
                                reqs = []
                        else:
                            reqs = []

                    # post-hoc emit fallback (parser 没出事件时)
                    if on_req_event and reqs and parser._req_idx == 0:
                        logger.info(
                            "[reqs_decisions_streaming] Parser emitted 0 events; "
                            "sending %d reqs post-hoc",
                            len(reqs),
                        )
                        for idx, req in enumerate(reqs):
                            is_imp = bool(req.get("is_implicit"))
                            try:
                                on_req_event('requirement_start',
                                             {'index': idx, 'is_implicit': is_imp})
                                on_req_event('requirement_token',
                                             {'content': json.dumps(
                                                 req, ensure_ascii=False),
                                              'index': idx})
                                on_req_event('requirement_end',
                                             {'index': idx, 'is_implicit': is_imp})
                            except Exception:
                                pass

                    return {
                        "requirement_operations": reqs,
                        "decisions": tool_input.get("decisions", {}),
                        "tool_use_id": tool_id,
                        "tool_use_input": tool_input,
                    }

                elif tool_name in _DESIGN_QUERY_TOOL_NAMES:
                    try:
                        tool_input = json.loads(accumulated_json) if accumulated_json else {}
                    except (json.JSONDecodeError, ValueError):
                        tool_input = {}
                    result_text = self._execute_design_query_tool(
                        tool_name, tool_input, conversation_id,
                    )
                    loop_messages.append({
                        "role": "assistant",
                        "content": (
                            final_msg.content if final_msg
                            else [{"type": "tool_use", "id": tool_id,
                                   "name": tool_name, "input": tool_input}]
                        ),
                    })
                    loop_messages.append({
                        "role": "user",
                        "content": [{"type": "tool_result",
                                     "tool_use_id": tool_id,
                                     "content": result_text}],
                    })
                    continue

                else:
                    logger.warning(
                        "[reqs_decisions_streaming] No tool call in round %d",
                        loop_idx + 1,
                    )
                    continue

            except Exception as e:
                logger.error(
                    "[reqs_decisions_streaming] Error in loop %d: %s",
                    loop_idx + 1, e,
                )
                break

        logger.error("[reqs_decisions_streaming] Failed after %d loops", _MAX_LOOPS)
        return {"requirement_operations": [], "error": "Failed to generate"}

    def blueprint_streaming(
        self,
        system_message: str,
        api_messages: list[dict],
    ) -> dict:
        """项目蓝图 路 (Plan B 副路).

        单次 LLM 调用,无 design query agentic loop,无流式增量推送。
        输出 4 个项目级字段。

        Args:
            system_message (`str`): 完整 system prompt(caller 拼接 BLUEPRINT_RULE)。
            api_messages (`list[dict]`): 对话历史。

        Returns:
            `dict`: {
                'project_name': str,
                'artifact_type': str,
                'deployment_topology': str,
                'deliverables': [...],
            } 或 {} on failure.
        """
        client, provider = self._get_llm()
        if client is None:
            return {}

        if provider not in ('zhipu-anthropic', 'minimax', 'anthropic', 'siliconflow'):
            return {}

        bp_system = system_message + (
            "\n\n## 重要:直接调用工具\n"
            "不需要输出任何文字,直接调用 infer_blueprint 工具即可。"
        )

        try:
            create_kwargs = dict(
                model=self._model,
                system=bp_system,
                messages=api_messages,
                max_tokens=2048,
                tools=[INFER_BLUEPRINT_TOOL],
                tool_choice=self._get_tool_choice({"type": "any"}),
            )
            if self._supports_thinking_param():
                create_kwargs["thinking"] = {"type": "disabled"}
            resp = client.messages.create(**create_kwargs)
        except Exception as e:
            logger.error("[blueprint_streaming] LLM call failed: %s", e)
            return {}

        for block in resp.content:
            if getattr(block, "type", "") == "tool_use" and block.name == "infer_blueprint":
                tool_input = block.input or {}
                return {
                    "project_name": tool_input.get("project_name"),
                    "artifact_type": tool_input.get("artifact_type"),
                    "deployment_topology": tool_input.get("deployment_topology"),
                    "deliverables": tool_input.get("deliverables", []),
                    "tool_use_id": block.id,
                }

        logger.warning("[blueprint_streaming] No infer_blueprint tool_use in response")
        return {}

    def requirement_generate_streaming(
        self,
        system_message: str,
        api_messages: list[dict],
        conversation_id: int | None = None,
        on_req_event: Any | None = None,
    ) -> dict:
        """Generate structured requirements with streaming token events.

        Same as :meth:`requirement_generate` but uses streaming API so that
        individual requirement tokens can be pushed to the frontend in
        real time via the *on_req_event* callback.

        Args:
            system_message (`str`):
                The full system prompt with requirement rules.
            api_messages (`list[dict]`):
                Conversation messages.
            conversation_id (`int | None`, optional):
                Conversation PK for design state queries.
            on_req_event:
                ``callback(event_type: str, data: dict)`` invoked for each
                ``requirement_start``, ``requirement_token``, and
                ``requirement_end`` event.

        Returns:
            `dict`: Same shape as :meth:`requirement_generate`.
        """
        client, provider = self._get_llm()
        if client is None:
            return {"requirements": [], "error": "LLM not configured"}


        # Fall back to non-streaming for providers that don't support it
        if provider not in ('zhipu-anthropic', 'minimax', 'anthropic', 'siliconflow'):
            return self.requirement_generate(
                system_message, api_messages, conversation_id,
            )

        req_system = system_message + (
            "\n\n## 重要：直接调用工具\n"
            "不需要输出任何文字，直接调用 feature_decisions 工具即可。"
            "专注于精准的需求拆解和结构化输出。"
        )

        all_tools = [FEATURE_DECISIONS_TOOL] + list(_DESIGN_QUERY_TOOLS)
        _MAX_LOOPS = 6
        loop_messages = list(api_messages)

        for loop_idx in range(_MAX_LOOPS):
            tool_name = None
            tool_id = None
            accumulated_json = ""
            parser = _ReqStreamParser()

            try:
                with client.messages.stream(
                    model=self._model,
                    system=req_system,
                    messages=loop_messages,
                    max_tokens=4096,
                    tools=all_tools,
                    tool_choice=self._get_tool_choice({"type": "any"}),
                ) as stream:
                    for event in stream:
                        if event.type == "content_block_start":
                            block = event.content_block
                            if block.type == "tool_use":
                                tool_name = block.name
                                tool_id = block.id
                                accumulated_json = ""
                        elif event.type == "content_block_delta":
                            delta = event.delta
                            if (
                                hasattr(delta, 'partial_json')
                                and delta.partial_json is not None
                            ):
                                chunk = delta.partial_json
                                accumulated_json += chunk
                                if (
                                    tool_name == "feature_decisions"
                                    and on_req_event
                                ):
                                    for evt_type, evt_data in parser.feed(chunk):
                                        try:
                                            on_req_event(evt_type, evt_data)
                                        except Exception:
                                            pass

                    try:
                        final_msg = stream.get_final_message()
                    except Exception:
                        final_msg = None

                # ── Handle feature_decisions tool call ──
                if tool_name == "feature_decisions":
                    if accumulated_json:
                        try:
                            tool_input = json.loads(accumulated_json)
                        except (json.JSONDecodeError, ValueError):
                            tool_input = _repair_json(accumulated_json)
                    else:
                        tool_input = {}

                    if (
                        isinstance(tool_input, dict)
                        and 'raw_arguments' in tool_input
                        and 'requirement_operations' not in tool_input
                        and 'requirements' not in tool_input
                    ):
                        logger.info(
                            "[requirement_generate_streaming] Repairing "
                            "raw_arguments (len=%d)",
                            len(tool_input['raw_arguments']),
                        )
                        tool_input = _repair_json(tool_input['raw_arguments'])

                    reqs = (
                        tool_input.get("requirement_operations")
                        or tool_input.get("requirements", [])
                    )
                    if not isinstance(reqs, list):
                        if isinstance(reqs, str):
                            try:
                                parsed = json.loads(reqs)
                                reqs = parsed if isinstance(parsed, list) else []
                            except (json.JSONDecodeError, ValueError):
                                reqs = []
                        else:
                            reqs = []

                    # ── Fallback: if parser didn't emit events (e.g.
                    # DashScope returned requirements as a JSON string
                    # instead of an array), send them now post-hoc. ──
                    if on_req_event and reqs and parser._req_idx == 0:
                        logger.info(
                            "[requirement_generate_streaming] Parser "
                            "emitted 0 events; sending %d reqs post-hoc",
                            len(reqs),
                        )
                        for idx, req in enumerate(reqs):
                            is_imp = bool(req.get("is_implicit"))
                            try:
                                on_req_event('requirement_start', {
                                    'index': idx, 'is_implicit': is_imp,
                                })
                                on_req_event('requirement_token', {
                                    'content': json.dumps(
                                        req, ensure_ascii=False,
                                    ),
                                    'index': idx,
                                })
                                on_req_event('requirement_end', {
                                    'index': idx, 'is_implicit': is_imp,
                                })
                            except Exception:
                                pass

                    return {
                        "requirement_operations": reqs,
                        "completeness_assessment": tool_input.get(
                            "completeness_assessment"
                        ),
                        "project_name": tool_input.get("project_name"),
                        "artifact_type": tool_input.get("artifact_type"),
                        "deployment_topology": tool_input.get(
                            "deployment_topology"
                        ),
                        "deliverables": tool_input.get("deliverables"),
                        "decisions": tool_input.get("decisions", {}),
                        "tool_use_id": tool_id,
                        "tool_use_input": tool_input,
                    }

                # ── Handle design query tool call (loop) ──
                elif tool_name in _DESIGN_QUERY_TOOL_NAMES:
                    try:
                        tool_input = (
                            json.loads(accumulated_json)
                            if accumulated_json else {}
                        )
                    except (json.JSONDecodeError, ValueError):
                        tool_input = {}

                    result_text = self._execute_design_query_tool(
                        tool_name, tool_input, conversation_id,
                    )
                    loop_messages.append({
                        "role": "assistant",
                        "content": (
                            final_msg.content if final_msg
                            else [{"type": "tool_use", "id": tool_id,
                                   "name": tool_name, "input": tool_input}]
                        ),
                    })
                    loop_messages.append({
                        "role": "user",
                        "content": [{
                            "type": "tool_result",
                            "tool_use_id": tool_id,
                            "content": result_text,
                        }],
                    })
                    continue  # next loop iteration

                else:
                    logger.warning(
                        "[requirement_generate_streaming] No tool call in "
                        "round %d",
                        loop_idx + 1,
                    )
                    continue

            except Exception as e:
                logger.error(
                    "[requirement_generate_streaming] Error in loop %d: %s",
                    loop_idx + 1, e,
                )
                break

        logger.error(
            "[requirement_generate_streaming] Failed after %d loops",
            _MAX_LOOPS,
        )
        return {"requirements": [], "error": "Failed to generate requirements"}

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
