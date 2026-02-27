# -*- coding: utf-8 -*-
"""Design prototype tool for LLM tool calling.

This module provides the design_prototype tool that LLM can use to
generate or modify UI prototypes during conversations.

Example tool call from LLM:
{
    "name": "design_prototype",
    "input": {
        "action": "create",
        "instructions": "设计一个登录页面，包含用户名密码输入框和登录按钮"
    }
}
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, AsyncGenerator, Literal

from asgiref.sync import sync_to_async

from observability.pubsub import publish_design_operation, publish_design_completed

from .cache_manager import DesignCacheManager
from .context_provider import (
    EPGZContextProvider,
    HierarchicalContext,
    infer_hierarchy_from_state,
)
from .prompts import get_create_prompt, get_modify_prompt, get_system_prompt
from .state_manager import DesignStateManager

if TYPE_CHECKING:
    from api.models import Conversation, DesignSession, Project

logger = logging.getLogger(__name__)


# Tool definition for LLM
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
    2. Constructs the LLM prompt (with current state for modify)
    3. Streams LLM output, parsing JSON Lines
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

    # Build prompt
    system_prompt = get_system_prompt()
    if action == "modify":
        # Get hierarchical context for better element placement
        hierarchical_context = _get_hierarchical_context(
            session=session,
            state_manager=state_manager,
        )
        user_prompt = get_modify_prompt(
            state_manager.get_state(),
            instructions,
            hierarchical_context=hierarchical_context,
        )
    else:
        user_prompt = get_create_prompt(instructions)

    try:
        # Buffer for accumulating partial JSON lines
        buffer = ""

        # Stream LLM response
        async for chunk in _stream_llm_design(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            llm_client=llm_client,
        ):
            # Accumulate chunk in buffer
            buffer += chunk

            # Process complete lines (split by newline)
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                line = line.strip()

                # Skip empty lines and markdown code block markers
                if not line or line.startswith("```"):
                    continue

                try:
                    op = json.loads(line)
                except json.JSONDecodeError:
                    # Not a valid JSON line, skip silently
                    continue

                # Apply operation
                result = state_manager.apply_operation(op)

                if not result.success:
                    logger.warning(f"Failed to apply operation: {result.error}")
                    continue

                # Increment in-memory version for each operation
                session.version += 1

                # Push SSE event (non-blocking: don't let Redis failure stall LLM stream)
                try:
                    publish_design_operation(
                        design_session_id=str(session.id),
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

        # Process any remaining content in buffer
        if buffer.strip() and not buffer.strip().startswith("```"):
            try:
                op = json.loads(buffer.strip())
                result = state_manager.apply_operation(op)
                if result.success:
                    session.version += 1
                    try:
                        publish_design_operation(
                            design_session_id=str(session.id),
                            tenant_id=tenant_id,
                            operation=op,
                            version=session.version,
                            project_id=str(project_id),
                        )
                    except Exception as pub_err:
                        logger.warning(f"Failed to publish design operation: {pub_err}")
                    yield ToolResponse(
                        content=json.dumps(op, ensure_ascii=False),
                        is_streaming=True,
                        is_last=False,
                    )
            except json.JSONDecodeError:
                pass  # Ignore incomplete JSON at end

        # Save final state
        await sync_to_async(state_manager.save)()

        # Mark session as completed
        session.is_streaming = False
        session.status = "completed"
        await sync_to_async(session.save)(
            update_fields=["is_streaming", "status", "updated_at"]
        )

        state = state_manager.get_state()

        # Yield final response FIRST (before EPGZ generation/upload)
        # This unblocks the frontend design_done event immediately
        yield ToolResponse(
            content=f"设计已完成，共 {len(state.get('pages', []))} 个页面，{len(state.get('elements', {}))} 个元素。",
            metadata={
                "session_id": str(session.id),
                "version": session.version,
                "epgz_url": None,
            },
            is_streaming=True,
            is_last=True,
        )

        # Generate EPGZ file, upload to S3, and cache locally
        # This runs AFTER design_done is sent, so it doesn't block the user
        epgz_url, epgz_cache_path = await _generate_upload_and_cache_epgz(
            session=session,
            state_manager=state_manager,
            tenant_id=tenant_id,
            project_id=str(project_id),
        )

        # Update session with URLs/paths
        update_fields = ["updated_at"]
        if epgz_url:
            session.epgz_url = epgz_url
            update_fields.append("epgz_url")
        if epgz_cache_path:
            session.pen_file_path = epgz_cache_path  # Reusing field for EPGZ cache
            update_fields.append("pen_file_path")

        if len(update_fields) > 1:
            await sync_to_async(session.save)(update_fields=update_fields)

        # Publish completion event via Redis (reaches frontend through Design SSE)
        publish_design_completed(
            design_session_id=str(session.id),
            tenant_id=tenant_id,
            version=session.version,
            epgz_url=epgz_url or "",
            page_count=len(state.get("pages", [])),
            element_count=len(state.get("elements", {})),
            project_id=str(project_id),
        )

    except Exception as e:
        logger.exception("Error in design_prototype_tool")

        # Mark session as not streaming
        session.is_streaming = False
        await sync_to_async(session.save)(update_fields=["is_streaming", "updated_at"])

        yield ToolResponse(
            content=f"设计生成过程中出错: {str(e)}",
            is_last=True,
        )


async def _stream_llm_design(
    system_prompt: str,
    user_prompt: str,
    llm_client: Any = None,
) -> AsyncGenerator[str, None]:
    """Stream LLM response for design generation.

    Args:
        system_prompt: System prompt for design generation.
        user_prompt: User prompt with instructions.
        llm_client: LLM client instance.

    Yields:
        str: Chunks of LLM response text.
    """
    if llm_client is None:
        # Use centralized LLM config (same as chat_service)
        try:
            from agentscope.scripts._llm_config import get_agent_llm_config

            cfg = get_agent_llm_config()
            provider = cfg["provider"]
            api_key = cfg["api_key"]
            base_url = cfg["base_url"]
            model = cfg["model"]

            if not api_key:
                logger.warning("[design] No API key configured, using mock response")
                for line in _mock_design_response():
                    yield line
                return

            if provider in ("zhipu-anthropic", "minimax", "anthropic", "siliconflow"):
                from anthropic import Anthropic

                client = Anthropic(api_key=api_key, base_url=base_url)
                with client.messages.stream(
                    model=model,
                    system=system_prompt,
                    messages=[{"role": "user", "content": user_prompt}],
                    max_tokens=8192,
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
                    max_tokens=8192,
                    stream=True,
                )
                for chunk in response:
                    if chunk.choices and chunk.choices[0].delta.content:
                        yield chunk.choices[0].delta.content
            else:
                logger.warning(f"[design] Unknown provider '{provider}', using mock response")
                for line in _mock_design_response():
                    yield line

        except ImportError as e:
            logger.warning(f"[design] Required package not available ({e}), using mock response")
            for line in _mock_design_response():
                yield line
        except Exception as e:
            logger.warning(f"[design] Failed to stream from LLM: {e}")
            for line in _mock_design_response():
                yield line
    else:
        # Use provided client
        async for chunk in llm_client.stream(system_prompt, user_prompt):
            yield chunk


def _mock_design_response() -> list[str]:
    """Generate mock design response for testing.

    Returns:
        list[str]: Mock JSON Lines response.
    """
    return [
        '{"event":"page_start","page":{"id":"p1","name":"示例页面","width":1440,"height":900}}',
        '{"event":"element","op":"add","element":{"id":"e1","type":"rect","pageId":"p1","x":100,"y":100,"w":200,"h":100,"fill":"#FFFFFF","stroke":"#E0E0E0","strokeWidth":1,"cornerRadius":8}}',
        '{"event":"element","op":"add","element":{"id":"e2","type":"text","pageId":"p1","x":120,"y":130,"text":"示例文本","fontSize":16,"fill":"#333333"}}',
        '{"event":"page_end","pageId":"p1"}',
        '{"event":"done"}',
    ]


async def _generate_upload_and_cache_epgz(
    session: Any,
    state_manager: DesignStateManager,
    tenant_id: str,
    project_id: str,
) -> tuple[str | None, str | None]:
    """Generate EPGZ file, upload to S3, and cache locally.

    The local cache is used for hierarchical context extraction
    in subsequent modify operations.

    Args:
        session: DesignSession instance.
        state_manager: DesignStateManager with current state.
        tenant_id: Tenant UUID.
        project_id: Project ID.

    Returns:
        tuple[str | None, str | None]: (S3 presigned URL, local cache path).
    """
    epgz_url = None
    cache_path = None

    try:
        from .pencil_generator import PencilGenerator

        generator = PencilGenerator()
        epgz_bytes = generator.generate_epgz(state_manager.get_state())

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

        return epgz_url, cache_path

    except Exception as e:
        logger.warning(f"Failed to generate EPGZ: {e}")
        return None, None


def _get_hierarchical_context(
    session: Any,
    state_manager: DesignStateManager,
) -> HierarchicalContext | None:
    """Get hierarchical context for modify operations.

    Tries to parse from cached EPGZ file if it exists,
    otherwise falls back to inferring from current state.

    Args:
        session: DesignSession instance.
        state_manager: DesignStateManager with current state.

    Returns:
        HierarchicalContext | None: Hierarchical context or None.
    """
    # Try to parse from cached EPGZ file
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

    # Fall back to inferring from state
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
