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
    "description": """保存从用户对话中提取的需求列表。每次对话都必须调用此工具来保存需求。

即使用户只是打招呼或闲聊，也要调用此工具，此时 requirements 数组可以为空。
如果用户描述了任何项目、功能、系统相关的内容，必须提取为需求并保存。""",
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
class ChatResponse:
    """Response from AA chat."""
    content: str
    requirements: list[ExtractedRequirement] = field(default_factory=list)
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

## 【强制规则】

1. **每次回复必须调用 save_requirements 工具**，无论对话内容如何
2. **绝对禁止**输出代码、数据库设计、API 设计等实现细节
3. **先对话，后保存**：先用文字回复用户，然后调用工具保存需求

## 对话内容要求

用简洁友好的语言（100-300字）：
- 确认理解用户的需求
- 如有不清楚的地方，提出 1-2 个关键问题
- 帮助用户澄清和完善需求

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

## 示例

### 示例1：首次对话
用户说："创建一个健身房会员系统，包含会员管理、课程预约"

调用 save_requirements 保存：
- 需求1: 创建健身房会员系统后端（交付标准：Django框架、RESTful API）
- 需求2: 实现会员管理功能（交付标准：注册登录、信息管理）
- 需求3: 实现课程预约功能（交付标准：课程列表、预约取消）

### 示例2：连续对话（已有需求）
已有需求：[会员管理功能, 课程预约功能]
用户说："再加一个支付功能，会员管理还要支持等级"

调用 save_requirements 保存（包含更新后的完整列表）：
- 需求1: 实现会员管理功能（交付标准：注册登录、信息管理、**会员等级管理**）← 更新
- 需求2: 实现课程预约功能（交付标准：课程列表、预约取消）← 保留
- 需求3: 实现支付功能（交付标准：在线支付、支付记录查询）← 新增"""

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
            memory_summary = "\n\n## 用户历史对话记忆\n\n"
            memory_summary += "以下是用户在之前对话中讨论过的内容，请参考这些信息来提供更好的服务：\n\n"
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

        # Extract requirements from parsed JSON
        if json_data:
            for req_data in json_data.get('requirements', []):
                if req_data.get('content'):
                    requirements.append(ExtractedRequirement(
                        content=req_data.get('content', ''),
                        type=req_data.get('type', 'requirement'),
                        delivery_standards=req_data.get('delivery_standards', []),
                    ))
            logger.info("Extracted %d requirements from LLM response", len(requirements))
        else:
            logger.warning("No JSON found in LLM response, requirements will be empty")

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

        logger.info(f"[tool_use] Extracted {len(requirements)} requirements from tool call")
        return ChatResponse(
            content=text_content.strip(),
            requirements=requirements,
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

                    response = client.messages.create(
                        model=self._model,
                        system=system_message,
                        messages=api_messages,
                        max_tokens=4096,
                        tools=[REQUIREMENTS_TOOL],
                        # Note: tool_choice not yet widely supported, rely on system prompt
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
            yield {'type': 'done', 'content': mock_resp.content, 'requirements': [
                {'content': r.content, 'type': r.type, 'delivery_standards': r.delivery_standards}
                for r in mock_resp.requirements
            ]}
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
                stream = client.messages.create(
                    model=self._model,
                    system=system_message,
                    messages=api_messages,
                    max_tokens=4096,
                    tools=[REQUIREMENTS_TOOL],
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

                                # Yield done event with requirements
                                yield {
                                    'type': 'done',
                                    'content': full_text.strip(),
                                    'requirements': requirements,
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
                parsed = self._parse_response(full_text)

                # Clean the content
                clean_content = full_text
                clean_content = re.sub(r'```json[\s\S]*?```', '', clean_content)
                clean_content = clean_content.strip()

                yield {
                    'type': 'done',
                    'content': clean_content,
                    'requirements': [
                        {'content': r.content, 'type': r.type, 'delivery_standards': r.delivery_standards}
                        for r in parsed.requirements
                    ],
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

                yield {
                    'type': 'done',
                    'content': clean_content,
                    'requirements': [
                        {'content': r.content, 'type': r.type, 'delivery_standards': r.delivery_standards}
                        for r in parsed.requirements
                    ],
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

        return ChatResponse(
            content=mock_content,
            requirements=requirements,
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
