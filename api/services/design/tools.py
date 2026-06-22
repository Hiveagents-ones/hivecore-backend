# -*- coding: utf-8 -*-
"""Design prototype tool for LLM tool calling.

This module provides the design_prototype tool that LLM can use to
generate or modify UI prototypes during conversations.

Two streaming strategies:
- Tool calling (create): LLM calls render_ui_prototype with structured schema,
  output is incrementally parsed to extract elements as they complete.
- Text streaming (modify): LLM outputs JSON Lines for update/delete operations.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, AsyncGenerator, Literal

from asgiref.sync import sync_to_async

from observability.pubsub import (
    publish_design_operation,
    publish_design_completed,
    publish_design_status_change,
)

from .cache_manager import DesignCacheManager
from .context_provider import (
    EPGZContextProvider,
    HierarchicalContext,
    infer_hierarchy_from_state,
)
from .prompts import (
    DESIGN_RENDER_TOOL,
    get_create_prompt,
    get_modify_prompt,
    get_system_prompt,
)
from .state_manager import DesignStateManager

if TYPE_CHECKING:
    from api.models import Conversation, DesignSession, Project

logger = logging.getLogger(__name__)


# ============================================================
# Redis-based signal helpers for cooperative cancellation
# ============================================================

_SIGNAL_TTL = 600  # 10 minutes


def _get_redis_client():
    """Get Redis client (lazy import, returns None when unavailable)."""
    try:
        from django.conf import settings
        import redis

        redis_url = getattr(settings, "REDIS_URL", None)
        if not redis_url:
            return None
        return redis.from_url(redis_url)
    except (ImportError, Exception):
        return None


# ============================================================
# Redis element cache — dual-write during streaming
# ============================================================

_ELEM_TTL = 1800  # 30 min — outlives any design session


def _redis_put_element(session_id: str, element_id: str, element: dict) -> None:
    """Write a single element to Redis hash (best-effort)."""
    client = _get_redis_client()
    if not client:
        return
    key = f"design:elements:{session_id}"
    client.hset(key, element_id, json.dumps(element, ensure_ascii=False))
    client.expire(key, _ELEM_TTL)


def redis_get_element(session_id: str, element_id: str) -> dict | None:
    """Read a single element from Redis hash. Returns None if missing."""
    client = _get_redis_client()
    if not client:
        return None
    raw = client.hget(f"design:elements:{session_id}", element_id)
    if raw:
        return json.loads(raw)
    return None


def redis_set_element_image_url(session_id: str, element_id: str, url: str) -> None:
    """Update an element's imageUrl in the Redis cache."""
    client = _get_redis_client()
    if not client:
        return
    key = f"design:elements:{session_id}"
    raw = client.hget(key, element_id)
    if raw:
        elem = json.loads(raw)
        elem["imageUrl"] = url
        client.hset(key, element_id, json.dumps(elem, ensure_ascii=False))


def redis_get_all_image_urls(session_id: str) -> dict[str, str]:
    """Get all element_id→imageUrl mappings from Redis cache."""
    client = _get_redis_client()
    if not client:
        return {}
    raw_all = client.hgetall(f"design:elements:{session_id}")
    urls = {}
    for eid, raw in raw_all.items():
        elem = json.loads(raw)
        url = elem.get("imageUrl")
        if url:
            eid_str = eid.decode() if isinstance(eid, bytes) else eid
            urls[eid_str] = url
    return urls


def _get_session_signal(session_id: str) -> str | None:
    """Check Redis for a stop or background signal.

    Returns:
        'stop', 'background', or None.  stop takes priority.
    """
    client = _get_redis_client()
    if not client:
        return None
    try:
        if client.exists(f"design:stop:{session_id}"):
            return "stop"
        if client.exists(f"design:bg:{session_id}"):
            return "background"
    except Exception:
        pass
    return None


def _set_session_signal(session_id: str, signal: str) -> None:
    """Set a cooperative signal for the running design task.

    Args:
        session_id: Design session UUID string.
        signal: 'stop' or 'background'.
    """
    client = _get_redis_client()
    if not client:
        return
    try:
        if signal == "stop":
            client.set(f"design:stop:{session_id}", "1", ex=_SIGNAL_TTL)
            # stop supersedes background
            client.delete(f"design:bg:{session_id}")
        elif signal == "background":
            client.set(f"design:bg:{session_id}", "1", ex=_SIGNAL_TTL)
    except Exception:
        logger.warning("Failed to set session signal %s for %s", signal, session_id)


def _clear_session_signals(session_id: str) -> None:
    """Remove all cooperative signals for a session."""
    client = _get_redis_client()
    if not client:
        return
    try:
        client.delete(f"design:stop:{session_id}", f"design:bg:{session_id}")
    except Exception:
        pass


# ============================================================
# Pending modification helpers (interrupt-resume)
# ============================================================

def _set_pending_modification(session_id: str, instructions: str, action: str = "modify") -> None:
    """Store a pending modification request for a running design task.

    The running task checks this after receiving a stop signal and resumes
    with the new instructions instead of terminating.

    Args:
        session_id (`str`):
            Design session UUID string.
        instructions (`str`):
            New user instructions to apply.
        action (`str`):
            Design action, typically ``"modify"``.
    """
    client = _get_redis_client()
    if not client:
        return
    try:
        payload = json.dumps({"instructions": instructions, "action": action})
        client.set(f"design:pending:{session_id}", payload, ex=_SIGNAL_TTL)
    except Exception:
        logger.warning("Failed to set pending modification for %s", session_id)


def _get_pending_modification(session_id: str) -> dict | None:
    """Atomically consume a pending modification request.

    Returns:
        ``dict`` with ``instructions`` and ``action`` keys, or ``None``.
    """
    client = _get_redis_client()
    if not client:
        return None
    try:
        raw = client.getdel(f"design:pending:{session_id}")
        if raw:
            return json.loads(raw)
    except Exception:
        pass
    return None


def _clear_pending_modification(session_id: str) -> None:
    """Remove a pending modification request."""
    client = _get_redis_client()
    if not client:
        return
    try:
        client.delete(f"design:pending:{session_id}")
    except Exception:
        pass


# Tool definition for LLM (used in chat_service feature_decisions)
DESIGN_PROTOTYPE_TOOL = {
    "name": "design_prototype",
    "description": (
        "生成或编辑 UI 原型设计。当用户需要设计界面、创建原型、"
        "或修改现有设计时调用此工具。支持创建新设计和修改现有设计。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "session_id": {
                "type": "string",
                "description": "设计会话 ID。首次生成时为空，修改时必须提供。",
            },
            "action": {
                "type": "string",
                "enum": ["create", "modify"],
                "description": "操作类型：create 创建新设计，modify 修改现有设计",
            },
            "instructions": {
                "type": "string",
                "description": (
                    "设计指令。创建时描述需要的界面，"
                    "修改时描述需要的更改，如 '把按钮改成红色'、'删除那个图片'"
                ),
            },
        },
        "required": ["action", "instructions"],
    },
}


@dataclass
class ToolResponse:
    """Response from tool execution.

    Attributes:
        content: Response content (text or structured data).
        metadata: Additional metadata about the response.
        is_streaming: Whether this is a streaming response.
        is_last: Whether this is the last chunk in a stream.
    """

    content: str
    metadata: dict[str, Any] | None = None
    is_streaming: bool = False
    is_last: bool = True


# ============================================================
# Incremental JSON parser for tool calling
# ============================================================

class IncrementalDesignParser:
    """Parse streaming tool call JSON to extract design operations incrementally.

    As the LLM streams input_json_delta chunks, this parser accumulates them
    and attempts to extract completed page/element objects by closing the
    partial JSON with matching brackets.

    Example:
        >>> parser = IncrementalDesignParser()
        >>> ops = parser.feed('{"pages":[{"id":"p1","name":"Home","elements":[')
        >>> ops = parser.feed('{"id":"e1","type":"rect","x":0,"y":0}')
        >>> # ops now contains page_start for p1 and element add for e1
        >>> final_ops = parser.finalize()
        >>> # final_ops contains page_end for p1 and done
    """

    def __init__(self) -> None:
        self._buffer = ""
        self._emitted_page_ids: set[str] = set()
        self._emitted_element_ids: set[str] = set()

    def feed(self, chunk: str) -> list[dict[str, Any]]:
        """Feed a JSON chunk and return any newly completed operations.

        Args:
            chunk: Partial JSON string from input_json_delta.

        Returns:
            list[dict]: Newly detected design operations.
        """
        self._buffer += chunk
        return self._extract_new_ops()

    def finalize(self) -> list[dict[str, Any]]:
        """Emit remaining page_end and done operations.

        Returns:
            list[dict]: Remaining operations (page_end + done).
        """
        ops = self._extract_new_ops()

        # Emit page_end for all pages that got page_start
        for page_id in self._emitted_page_ids:
            ops.append({"event": "page_end", "pageId": page_id})

        ops.append({"event": "done"})
        return ops

    def _extract_new_ops(self) -> list[dict[str, Any]]:
        """Try to parse buffer and extract new operations.

        Returns:
            list[dict]: Newly detected operations.
        """
        parsed = self._try_parse()
        if parsed is None:
            return []

        ops: list[dict[str, Any]] = []

        for page in parsed.get("pages", []):
            page_id = page.get("id")
            if not page_id:
                continue

            # Emit page_start if new
            if page_id not in self._emitted_page_ids:
                self._emitted_page_ids.add(page_id)
                ops.append({
                    "event": "page_start",
                    "page": {
                        "id": page_id,
                        "name": page.get("name", ""),
                        "width": page.get("width", 1440),
                        "height": page.get("height", 900),
                    },
                })

            # Emit new elements
            for elem in page.get("elements", []):
                if not isinstance(elem, dict):
                    continue
                elem_id = elem.get("id")
                if elem_id and elem_id not in self._emitted_element_ids:
                    self._emitted_element_ids.add(elem_id)
                    elem_data = {**elem, "pageId": page_id}
                    ops.append({
                        "event": "element",
                        "op": "add",
                        "element": elem_data,
                    })

        return ops

    def _try_parse(self) -> dict[str, Any] | None:
        """Try to parse buffer by adding closing brackets.

        Uses multiple strategies to handle partial JSON from streaming:
        1. Direct closing (works when buffer ends at a clean boundary)
        2. Strip trailing comma then close (most common mid-stream case)
        3. Truncate to last complete object boundary (fallback)

        Returns:
            dict | None: Parsed JSON or None if unparseable.
        """
        buf = self._buffer.rstrip()
        if not buf:
            return None

        # Strategy 1 & 2: Try raw buffer and comma-stripped buffer
        for candidate in [buf, buf.rstrip(',')]:
            closing = self._compute_closing(candidate)
            for suffix in [closing, '"' + closing, 'null' + closing, '0' + closing]:
                try:
                    return json.loads(candidate + suffix)
                except json.JSONDecodeError:
                    continue

        # Strategy 3: Truncate to last '}' outside strings
        # This finds the boundary of the last complete element object
        last_brace = self._find_last_close_brace(buf)
        if last_brace > 0:
            truncated = buf[:last_brace + 1].rstrip().rstrip(',')
            closing = self._compute_closing(truncated)
            try:
                return json.loads(truncated + closing)
            except json.JSONDecodeError:
                pass

        return None

    @staticmethod
    def _find_last_close_brace(buf: str) -> int:
        """Find the position of the last '}' that is outside a string.

        Args:
            buf: JSON string buffer.

        Returns:
            int: Position of last '}' outside strings, or -1 if not found.
        """
        in_string = False
        escape = False
        last_pos = -1

        for i, ch in enumerate(buf):
            if escape:
                escape = False
                continue
            if ch == '\\' and in_string:
                escape = True
                continue
            if ch == '"':
                in_string = not in_string
                continue
            if in_string:
                continue
            if ch == '}':
                last_pos = i

        return last_pos

    @staticmethod
    def _compute_closing(buf: str) -> str:
        """Compute the closing brackets needed to complete partial JSON.

        Args:
            buf: Partial JSON string.

        Returns:
            str: Closing brackets/braces string.
        """
        in_string = False
        escape = False
        stack: list[str] = []

        for ch in buf:
            if escape:
                escape = False
                continue
            if ch == '\\' and in_string:
                escape = True
                continue
            if ch == '"':
                in_string = not in_string
                continue
            if in_string:
                continue
            if ch in ('{', '['):
                stack.append(ch)
            elif ch == '}' and stack and stack[-1] == '{':
                stack.pop()
            elif ch == ']' and stack and stack[-1] == '[':
                stack.pop()

        # Build closing sequence (reverse order)
        closing = ""
        for bracket in reversed(stack):
            closing += ']' if bracket == '[' else '}'
        return closing


# ============================================================
# Streaming strategies
# ============================================================

async def _stream_design_ops_toolcall(
    system_prompt: str,
    user_prompt: str,
) -> AsyncGenerator[dict[str, Any], None]:
    """Stream design operations using LLM tool calling.

    Uses the render_ui_prototype tool with structured schema.
    Falls back to text streaming if tool calling fails.

    Args:
        system_prompt: System prompt for design generation.
        user_prompt: User prompt with instructions.

    Yields:
        dict: Design operations (page_start, element, page_end, done).
    """
    try:
        from agentscope.scripts._llm_config import get_agent_llm_config

        cfg = get_agent_llm_config()
        provider = cfg["provider"]
        api_key = cfg["api_key"]
        base_url = cfg["base_url"]
        model = cfg["model"]

        if not api_key:
            logger.warning("[design] No API key, using mock")
            for op in _mock_design_operations():
                yield op
            return

        parser = IncrementalDesignParser()

        if provider in ("zhipu-anthropic", "minimax", "anthropic", "siliconflow", "dashscope"):
            from anthropic import Anthropic

            if provider == "minimax":
                client = Anthropic(auth_token=api_key, base_url=base_url)
            else:
                client = Anthropic(api_key=api_key, base_url=base_url)

            with client.messages.stream(
                model=model,
                system=system_prompt,
                messages=[{"role": "user", "content": user_prompt}],
                max_tokens=8192,
                tools=[DESIGN_RENDER_TOOL],
                tool_choice={"type": "any"},
            ) as stream:
                for event in stream:
                    if not hasattr(event, 'type'):
                        continue
                    if event.type == 'content_block_delta':
                        delta = event.delta
                        if hasattr(delta, 'type') and delta.type == 'input_json_delta':
                            for op in parser.feed(delta.partial_json):
                                yield op

            for op in parser.finalize():
                yield op

        elif provider in ("openai",):
            from openai import OpenAI

            client = OpenAI(api_key=api_key, base_url=base_url)
            response = client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                max_tokens=8192,
                stream=True,
                tools=[{
                    "type": "function",
                    "function": {
                        "name": "render_ui_prototype",
                        "description": DESIGN_RENDER_TOOL["description"],
                        "parameters": DESIGN_RENDER_TOOL["input_schema"],
                    },
                }],
                tool_choice={
                    "type": "function",
                    "function": {"name": "render_ui_prototype"},
                },
            )
            for chunk in response:
                if chunk.choices:
                    delta = chunk.choices[0].delta
                    if hasattr(delta, 'tool_calls') and delta.tool_calls:
                        for tc in delta.tool_calls:
                            if tc.function and tc.function.arguments:
                                for op in parser.feed(tc.function.arguments):
                                    yield op

            for op in parser.finalize():
                yield op
        else:
            logger.warning(f"[design] Unknown provider '{provider}', using mock")
            for op in _mock_design_operations():
                yield op

    except Exception as e:
        logger.warning(f"[design] Tool calling failed ({e}), falling back to text streaming")
        async for op in _stream_design_ops_text(system_prompt, user_prompt):
            yield op


async def _stream_design_ops_text(
    system_prompt: str,
    user_prompt: str,
    llm_client: Any = None,
) -> AsyncGenerator[dict[str, Any], None]:
    """Stream design operations via text-based JSON Lines.

    Used for modify operations and as fallback when tool calling fails.

    Args:
        system_prompt: System prompt for design generation.
        user_prompt: User prompt with instructions.
        llm_client: Optional LLM client instance.

    Yields:
        dict: Design operations parsed from JSON Lines.

    Dual-mode lexer:
        - JSON line mode (default): each line is a JSON op (page_start /
          element / page_end / done). Used for SVG prototype pages.
        - HTML raw mode: opened by a ```html [pageId] fence line, closed by a
          lone ``` line. Every line in between is streamed verbatim as a
          page_content append op — HTML is NOT JSON-escaped, so quotes /
          newlines never break parsing (root-cause fix for dropped chunks).
    """
    buffer = ""
    html_mode = False
    html_page_id: str | None = None
    last_page_id: str | None = None
    html_seen_content = False

    async for chunk in _stream_llm_text(
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        llm_client=llm_client,
    ):
        buffer += chunk

        while "\n" in buffer:
            raw_line, buffer = buffer.split("\n", 1)

            if html_mode:
                # A lone ``` closes the raw HTML block.
                if raw_line.strip() == "```":
                    html_mode = False
                    html_page_id = None
                    continue
                # First line of the block, or a NEW <!doctype> mid-block (=a
                # second document), resets the page so two full documents never
                # get concatenated (which would break <script> blocks).
                is_doc_start = "<!doctype" in raw_line.lower()
                op_kind = "replace" if (not html_seen_content or is_doc_start) else "append"
                html_seen_content = True
                yield {
                    "event": "page_content",
                    "pageId": html_page_id,
                    "op": op_kind,
                    "html": raw_line + "\n",
                }
                continue

            line = raw_line.strip()
            if not line:
                continue

            # ```html [pageId] opens a raw HTML block.
            if line.startswith("```html"):
                html_mode = True
                html_seen_content = False
                parts = line[len("```"):].split()
                html_page_id = parts[1] if len(parts) > 1 else last_page_id
                continue

            # Tolerate stray markdown fences in JSON mode.
            if line.startswith("```"):
                continue

            try:
                op = json.loads(line)
                if op.get("event") == "page_start":
                    last_page_id = (op.get("page") or {}).get("id") or last_page_id
                # Log first few ops for debugging format issues
                if op.get("event") == "element" and not op.get("op"):
                    logger.warning(
                        "[design_ops] element op missing 'op' field, keys=%s",
                        list(op.keys()),
                    )
                yield op
            except json.JSONDecodeError:
                continue

    # Process remaining buffer (JSON mode only)
    if not html_mode and buffer.strip() and not buffer.strip().startswith("```"):
        try:
            op = json.loads(buffer.strip())
            yield op
        except json.JSONDecodeError:
            pass


async def _stream_llm_text(
    system_prompt: str,
    user_prompt: str,
    llm_client: Any = None,
) -> AsyncGenerator[str, None]:
    """Stream raw text from LLM (for JSON Lines parsing).

    Args:
        system_prompt: System prompt.
        user_prompt: User prompt.
        llm_client: Optional LLM client.

    Yields:
        str: Text chunks from LLM.
    """
    if llm_client is None:
        try:
            from agentscope.scripts._llm_config import get_agent_llm_config

            cfg = get_agent_llm_config()
            provider = cfg["provider"]
            api_key = cfg["api_key"]
            base_url = cfg["base_url"]
            model = cfg["model"]

            if not api_key:
                logger.warning("[design] No API key, using mock")
                for line in _mock_design_response():
                    yield line
                return

            if provider in ("zhipu-anthropic", "minimax", "anthropic", "siliconflow", "dashscope"):
                from anthropic import Anthropic

                if provider == "minimax":
                    client = Anthropic(auth_token=api_key, base_url=base_url)
                else:
                    client = Anthropic(api_key=api_key, base_url=base_url)
                with client.messages.stream(
                    model=model,
                    system=system_prompt,
                    messages=[{"role": "user", "content": user_prompt}],
                    max_tokens=32768,
                ) as stream:
                    for text in stream.text_stream:
                        yield text
            elif provider in ("openai",):
                from openai import OpenAI

                client = OpenAI(api_key=api_key, base_url=base_url)
                response = client.chat.completions.create(
                    model=model,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    max_tokens=32768,
                    stream=True,
                )
                for chunk in response:
                    if chunk.choices and chunk.choices[0].delta.content:
                        yield chunk.choices[0].delta.content
            else:
                logger.warning(f"[design] Unknown provider '{provider}', using mock")
                for line in _mock_design_response():
                    yield line

        except ImportError as e:
            logger.warning(f"[design] Package not available ({e}), using mock")
            for line in _mock_design_response():
                yield line
        except Exception as e:
            logger.warning(f"[design] Failed to stream from LLM: {e}")
            for line in _mock_design_response():
                yield line
    else:
        async for chunk in llm_client.stream(system_prompt, user_prompt):
            yield chunk


# ============================================================
# Main tool entry point
# ============================================================

async def design_prototype_tool(
    action: Literal["create", "modify"],
    instructions: str,
    conversation_id: str,
    project_id: str,
    tenant_id: str,
    session_id: str | None = None,
    llm_client: Any = None,
) -> AsyncGenerator[ToolResponse, None]:
    """Execute the design_prototype tool.

    This tool:
    1. Gets or creates a DesignSession
    2. Constructs the LLM prompt
    3. Streams design operations (tool calling for create, text for modify)
    4. Applies operations to StateManager, pushes SSE
    5. Saves final state, generates EPGZ

    Args:
        action: "create" or "modify".
        instructions: User's design instructions.
        conversation_id: The conversation UUID.
        project_id: The project ID.
        tenant_id: The tenant UUID.
        session_id: Optional existing design session ID.
        llm_client: LLM client for streaming calls.

    Yields:
        ToolResponse: Streaming responses with design operations.
    """
    from api.models import Conversation, DesignSession, Project

    # Get or create design session
    if session_id:
        try:
            session = await sync_to_async(DesignSession.objects.get)(id=session_id)
        except DesignSession.DoesNotExist:
            yield ToolResponse(
                content=f"错误：找不到设计会话 {session_id}",
                is_last=True,
            )
            return
    else:
        # Create new session
        conversation = await sync_to_async(Conversation.objects.get)(id=conversation_id)
        project = await sync_to_async(Project.objects.get)(id=project_id)

        # Check if conversation already has a design session
        existing_session = await sync_to_async(
            lambda: getattr(conversation, "design_session", None)
        )()

        if existing_session:
            session = existing_session
        else:
            session = await sync_to_async(DesignSession.objects.create)(
                conversation=conversation,
                project=project,
                tenant_id=tenant_id,
                current_state={"pages": [], "elements": {}},
                status="active",
                is_streaming=True,
            )

    # Mark session as streaming
    session.is_streaming = True
    await sync_to_async(session.save)(update_fields=["is_streaming", "updated_at"])

    # Yield session ID immediately so frontend can connect Design SSE early
    yield ToolResponse(
        content="design_session_ready",
        metadata={
            "session_id": str(session.id),
            "action": action,
        },
        is_streaming=True,
        is_last=False,
    )

    # Initialize state manager
    state_manager = DesignStateManager(session)

    # Build prompt & choose streaming strategy
    # Use text streaming (JSON Lines) for all providers since SiliconFlow
    # doesn't support incremental tool call streaming. The enhanced prompts
    # still enforce completeness.
    system_prompt = get_system_prompt(use_tool_calling=False)
    current_instructions = instructions
    current_action = action

    if current_action == "modify":
        hierarchical_context = _get_hierarchical_context(
            session=session,
            state_manager=state_manager,
        )
        user_prompt = get_modify_prompt(
            state_manager.get_state(),
            current_instructions,
            hierarchical_context=hierarchical_context,
        )
    else:
        user_prompt = get_create_prompt(current_instructions, use_tool_calling=False)

    op_stream = _stream_design_ops_text(system_prompt, user_prompt, llm_client)

    try:
        session_id_str = str(session.id)
        _MAX_RESUME_ROUNDS = 10

        for round_num in range(1, _MAX_RESUME_ROUNDS + 1):
            # Cooperative cancellation state (reset each round)
            is_background = False
            is_stopped = False
            op_count = 0

            if round_num > 1:
                # Resumed round: rebuild prompt from current state + new instructions
                logger.info(
                    "[design] Resume round %d for session %s with new instructions",
                    round_num, session_id_str,
                )
                session.status = "generating"
                session.is_streaming = True
                await sync_to_async(session.save)(
                    update_fields=["status", "is_streaming", "updated_at"]
                )
                publish_design_status_change(
                    design_session_id=session_id_str,
                    tenant_id=tenant_id,
                    new_status="generating",
                    version=session.version,
                    project_id=str(project_id),
                )

                hierarchical_context = _get_hierarchical_context(
                    session=session,
                    state_manager=state_manager,
                )
                user_prompt = get_modify_prompt(
                    state_manager.get_state(),
                    current_instructions,
                    hierarchical_context=hierarchical_context,
                )
                op_stream = _stream_design_ops_text(system_prompt, user_prompt, llm_client)

            # Unified operation consumer loop
            _t_first_op = None
            _t_loop_start = time.time()
            async for op in op_stream:
                if _t_first_op is None:
                    _t_first_op = time.time()
                    logger.info(
                        "[design_task][perf] TTFE: %.2fs (session=%s, action=%s)",
                        _t_first_op - _t_loop_start, session_id_str, current_action,
                    )
                result = state_manager.apply_operation(op)

                if not result.success:
                    logger.warning(f"Failed to apply operation: {result.error}")
                    continue

                # Publish extra ops first (e.g. page height expansion)
                if result.extra_ops and not is_background:
                    for extra_op in result.extra_ops:
                        session.version += 1
                        try:
                            publish_design_operation(
                                design_session_id=session_id_str,
                                tenant_id=tenant_id,
                                operation=extra_op,
                                version=session.version,
                                project_id=str(project_id),
                            )
                        except Exception as pub_err:
                            logger.warning(f"Failed to publish extra op: {pub_err}")

                # Write element to Redis immediately so image gen tasks
                # and page refreshes can access it without waiting for
                # the final DB save.
                if op.get("event") == "element" and op.get("op") == "add":
                    elem = op.get("element", {})
                    if elem.get("id"):
                        try:
                            _redis_put_element(session_id_str, elem["id"], elem)
                        except Exception:
                            pass  # best-effort; DB save is the final authority

                # Dispatch async image generation for image elements
                if (
                    op.get("event") == "element"
                    and op.get("op") == "add"
                    and current_action == "create"
                ):
                    elem = op.get("element", {})
                    if elem.get("type") == "image" and elem.get("id"):
                        try:
                            from api.tasks.image_gen_tasks import (
                                generate_design_image,
                                get_previous_prompts,
                            )

                            generate_design_image.delay(
                                session_id=session_id_str,
                                element_id=elem["id"],
                                placeholder=elem.get("placeholder", ""),
                                project_desc=instructions,
                                previous_prompts=get_previous_prompts(
                                    session_id_str,
                                ),
                                project_id=str(project_id),
                                tenant_id=tenant_id,
                                width=elem.get("w"),
                                height=elem.get("h"),
                            )
                            logger.info(
                                "[design] Dispatched image gen for %s",
                                elem["id"],
                            )
                        except Exception as img_err:
                            logger.warning(
                                "[design] Failed to dispatch image gen: %s",
                                img_err,
                            )

                # Increment in-memory version for each operation
                session.version += 1
                op_count += 1

                # Push SSE event — skip publish when in background mode (reduce Centrifugo load)
                if not is_background:
                    try:
                        publish_design_operation(
                            design_session_id=session_id_str,
                            tenant_id=tenant_id,
                            operation=op,
                            version=session.version,
                            project_id=str(project_id),
                        )
                    except Exception as pub_err:
                        logger.warning(f"Failed to publish design operation: {pub_err}")

                    # Yield streaming response
                    yield ToolResponse(
                        content=json.dumps(op, ensure_ascii=False),
                        is_streaming=True,
                        is_last=False,
                    )

                # Check if done
                if op.get("event") == "done":
                    break

                # Check cooperative signals every 5 operations
                if op_count % 5 == 0:
                    signal = _get_session_signal(session_id_str)
                    if signal == "stop":
                        logger.info("[design] Stop signal received for session %s", session_id_str)
                        is_stopped = True
                        break
                    elif signal == "background" and not is_background:
                        logger.info("[design] Background signal received for session %s", session_id_str)
                        is_background = True
                        session.status = "background"
                        await sync_to_async(session.save)(update_fields=["status", "updated_at"])
                        publish_design_status_change(
                            design_session_id=session_id_str,
                            tenant_id=tenant_id,
                            new_status="background",
                            version=session.version,
                            project_id=str(project_id),
                        )

            # Merge any imageUrls that image gen tasks wrote to Redis
            # while we were streaming (they couldn't write to DB directly).
            try:
                cached_urls = redis_get_all_image_urls(session_id_str)
                if cached_urls:
                    state = state_manager.get_state()
                    elements = state.get("elements", {})
                    merged = 0
                    for eid, url in cached_urls.items():
                        if eid in elements and not elements[eid].get("imageUrl"):
                            elements[eid]["imageUrl"] = url
                            merged += 1
                    if merged:
                        logger.info("[design] Merged %d image URLs from Redis into state", merged)
            except Exception:
                logger.debug("[design] Failed to merge Redis image URLs", exc_info=True)

            # Save intermediate/final state
            await sync_to_async(state_manager.save)()

            # Clear cooperative signals
            _clear_session_signals(session_id_str)

            if is_stopped:
                # Check for pending modification before terminating
                pending = _get_pending_modification(session_id_str)
                if pending:
                    current_instructions = pending["instructions"]
                    current_action = pending.get("action", "modify")
                    logger.info(
                        "[design] Pending modification found for session %s, resuming",
                        session_id_str,
                    )
                    continue  # Next round of the for loop

                # No pending: normal stop
                session.is_streaming = False
                session.status = "stopped"
                await sync_to_async(session.save)(
                    update_fields=["is_streaming", "status", "updated_at"]
                )
                publish_design_status_change(
                    design_session_id=session_id_str,
                    tenant_id=tenant_id,
                    new_status="stopped",
                    version=session.version,
                    project_id=str(project_id),
                )
                state = state_manager.get_state()
                yield ToolResponse(
                    content=f"设计已停止（部分完成），共 {len(state.get('pages', []))} 个页面，{len(state.get('elements', {}))} 个元素。",
                    metadata={
                        "session_id": session_id_str,
                        "version": session.version,
                        "epgz_url": None,
                    },
                    is_streaming=True,
                    is_last=True,
                )
                break
            else:
                # Completed: also check for pending modification
                pending = _get_pending_modification(session_id_str)
                if pending:
                    current_instructions = pending["instructions"]
                    current_action = pending.get("action", "modify")
                    logger.info(
                        "[design] Pending modification found after completion for session %s, resuming",
                        session_id_str,
                    )
                    continue  # Next round

                # No pending: normal completion
                session.is_streaming = False
                session.status = "completed"
                await sync_to_async(session.save)(
                    update_fields=["is_streaming", "status", "updated_at"]
                )

                state = state_manager.get_state()

                # Yield final response FIRST (before EPGZ generation/upload)
                yield ToolResponse(
                    content=f"设计已完成，共 {len(state.get('pages', []))} 个页面，{len(state.get('elements', {}))} 个元素。",
                    metadata={
                        "session_id": session_id_str,
                        "version": session.version,
                        "epgz_url": None,
                    },
                    is_streaming=True,
                    is_last=True,
                )

                # Generate EPGZ file, upload to S3, and cache locally
                epgz_url, epgz_cache_path, epgz_size, epgz_s3_key = await _generate_upload_and_cache_epgz(
                    session=session,
                    state_manager=state_manager,
                    tenant_id=tenant_id,
                    project_id=str(project_id),
                )

                # Update session with URLs/paths/size
                update_fields = ["updated_at"]
                if epgz_s3_key:
                    session.epgz_s3_key = epgz_s3_key
                    update_fields.append("epgz_s3_key")
                if epgz_url:
                    session.epgz_url = epgz_url
                    update_fields.append("epgz_url")
                if epgz_cache_path:
                    session.pen_file_path = epgz_cache_path
                    update_fields.append("pen_file_path")
                if epgz_size:
                    session.epgz_size = epgz_size
                    update_fields.append("epgz_size")

                if len(update_fields) > 1:
                    await sync_to_async(session.save)(update_fields=update_fields)

                # Publish completion event via Redis
                publish_design_completed(
                    design_session_id=session_id_str,
                    tenant_id=tenant_id,
                    version=session.version,
                    epgz_url=epgz_url or "",
                    page_count=len(state.get("pages", [])),
                    element_count=len(state.get("elements", {})),
                    project_id=str(project_id),
                )
                logger.info(
                    "[design] epgz uploaded session=%s url=%s size=%d",
                    session_id_str,
                    (epgz_url or "")[:80],
                    epgz_size or 0,
                )
                break

    except Exception as e:
        logger.exception("Error in design_prototype_tool")

        session.is_streaming = False
        await sync_to_async(session.save)(update_fields=["is_streaming", "updated_at"])
        _clear_session_signals(str(session.id))

        yield ToolResponse(
            content=f"设计生成过程中出错: {str(e)}",
            is_last=True,
        )


# ============================================================
# Mock responses for testing
# ============================================================

def _mock_design_response() -> list[str]:
    """Generate mock text response for testing.

    Returns:
        list[str]: Mock JSON Lines.
    """
    return [
        '{"event":"page_start","page":{"id":"p1","name":"示例页面","width":1440,"height":900}}\n',
        '{"event":"element","op":"add","element":{"id":"e1","type":"rect","pageId":"p1","x":100,"y":100,"w":200,"h":100,"fill":"#FFFFFF","stroke":"#E0E0E0","strokeWidth":1,"cornerRadius":8}}\n',
        '{"event":"element","op":"add","element":{"id":"e2","type":"text","pageId":"p1","x":120,"y":130,"text":"示例文本","fontSize":16,"fill":"#333333"}}\n',
        '{"event":"page_end","pageId":"p1"}\n',
        '{"event":"done"}\n',
    ]


def _mock_design_operations() -> list[dict[str, Any]]:
    """Generate mock design operations for testing.

    Returns:
        list[dict]: Mock operations.
    """
    return [
        {"event": "page_start", "page": {"id": "p1", "name": "示例页面", "width": 1440, "height": 900}},
        {"event": "element", "op": "add", "element": {"id": "e1", "type": "rect", "pageId": "p1", "x": 100, "y": 100, "w": 200, "h": 100, "fill": "#FFFFFF", "stroke": "#E0E0E0", "strokeWidth": 1, "cornerRadius": 8}},
        {"event": "element", "op": "add", "element": {"id": "e2", "type": "text", "pageId": "p1", "x": 120, "y": 130, "text": "示例文本", "fontSize": 16, "fill": "#333333"}},
        {"event": "page_end", "pageId": "p1"},
        {"event": "done"},
    ]


# ============================================================
# Helper functions
# ============================================================

async def _generate_upload_and_cache_epgz(
    session: Any,
    state_manager: DesignStateManager,
    tenant_id: str,
    project_id: str,
) -> tuple[str | None, str | None, int, str]:
    """Generate EPGZ file, upload to S3, and cache locally.

    Args:
        session: DesignSession instance.
        state_manager: DesignStateManager with current state.
        tenant_id: Tenant UUID.
        project_id: Project ID.

    Returns:
        tuple[str | None, str | None, int, str]:
            (S3 presigned URL, local cache path, size in bytes, S3 key).
    """
    epgz_url = None
    cache_path = None
    epgz_size = 0
    s3_key = ""

    try:
        from .pencil_generator import PencilGenerator

        generator = PencilGenerator()
        epgz_bytes = generator.generate_epgz(state_manager.get_state())
        epgz_size = len(epgz_bytes)

        # Upload to S3
        try:
            from api.services.s3_upload import upload_bytes_to_s3

            s3_key = f"designs/{session.project_id}/{session.id}.epgz"
            epgz_url = await sync_to_async(upload_bytes_to_s3)(
                epgz_bytes,
                s3_key,
                content_type="application/gzip",
            )
        except Exception as e:
            logger.warning(f"Failed to upload EPGZ to S3: {e}")

        # Cache locally for hierarchical context
        try:
            cache_manager = DesignCacheManager()
            saved_path = cache_manager.save_pen_file(
                tenant_id=tenant_id,
                project_id=project_id,
                session_id=str(session.id),
                content=epgz_bytes,
            )
            cache_path = str(saved_path)
            logger.info(f"Cached EPGZ locally at: {cache_path}")
        except Exception as e:
            logger.warning(f"Failed to cache EPGZ locally: {e}")

        return epgz_url, cache_path, epgz_size, s3_key

    except Exception as e:
        logger.warning(f"Failed to generate EPGZ: {e}")
        return None, None, 0, ""


def _get_hierarchical_context(
    session: Any,
    state_manager: DesignStateManager,
) -> HierarchicalContext | None:
    """Get hierarchical context for modify operations.

    Args:
        session: DesignSession instance.
        state_manager: DesignStateManager with current state.

    Returns:
        HierarchicalContext | None: Hierarchical context or None.
    """
    epgz_cache_path = getattr(session, 'pen_file_path', None)
    if epgz_cache_path:
        try:
            provider = EPGZContextProvider()
            context = provider.get_hierarchical_context(epgz_cache_path)
            if context.screens:
                logger.debug(
                    f"Got hierarchical context from EPGZ cache: "
                    f"{len(context.screens)} screens"
                )
                return context
        except Exception as e:
            logger.warning(f"Failed to parse EPGZ cache: {e}")

    try:
        state = state_manager.get_state()
        if state.get("elements"):
            context = infer_hierarchy_from_state(state)
            if context.screens:
                logger.debug(
                    f"Inferred hierarchical context: {len(context.screens)} screens"
                )
                return context
    except Exception as e:
        logger.warning(f"Failed to infer hierarchy: {e}")

    return None


def get_design_tool_definition() -> dict:
    """Get the tool definition for design_prototype.

    Returns:
        dict: Tool definition for LLM.
    """
    return DESIGN_PROTOTYPE_TOOL
