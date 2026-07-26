# -*- coding: utf-8 -*-
"""Redis pub/sub utilities for real-time event streaming.

This module provides a unified interface for publishing real-time events
via Redis pub/sub and Centrifugo. SSE subscribe functions have been removed
in favour of Centrifugo WebSocket delivery.

Usage:
    # Publishing events
    from observability.pubsub import publish_event, publish_execution_progress

    publish_event(tenant_id, 'agent_start', {'agent': 'Builder', 'task': 'Create component'})
    publish_execution_progress(execution_round_id, 'running', progress=50)
"""
import json
import logging
import re
from datetime import datetime
from typing import Any, Generator, Literal

from django.conf import settings

logger = logging.getLogger(__name__)


# Event types for execution progress
ExecutionEventType = Literal[
    'execution_started',
    'execution_progress',
    'execution_completed',
    'execution_failed',
    'execution_cancelled',
    'round_completed',  # Single round finished with acceptance results
    'agent_started',
    'agent_completed',
    'agent_error',
    'task_started',
    'task_completed',
    'artifact_created',
    'log_message',
    'usage_recorded',
    'tool_called',
    'filetree_updated',  # Per-Tool-Call architecture: incremental filetree sync
    'topology_init',     # Full topology snapshot on SSE connect
    'topology_update',   # Incremental topology node status change
    'requirement_changed',  # Requirement CRUD during execution
    'aa_proposal',          # AA proposal for requirement changes
    'aa_chat_token',        # AA streaming chat token
    'agent_user_gate_request',  # Agent asked the user to confirm (P3 user-gate)
    'user_gate_reply',          # User's answer, published back to the round
    'user_gate_resolved',       # Reply forwarded to the agent; gate closed
]


def _get_redis_client():
    """Get Redis client if available.

    Returns:
        redis.Redis | None: Redis client or None if unavailable.
    """
    redis_url = getattr(settings, 'REDIS_URL', None)
    if not redis_url:
        return None

    try:
        import redis
        return redis.from_url(redis_url)
    except ImportError:
        logger.warning("redis package not installed")
        return None
    except Exception as e:
        logger.warning(f"Failed to connect to Redis: {e}")
        return None


def _publish_to_centrifugo(channel: str, data: dict[str, Any]) -> None:
    """Best-effort publish to Centrifugo (non-blocking, fire-and-forget).

    Args:
        channel: Centrifugo channel name.
        data: Message payload.
    """
    try:
        from observability.centrifugo import get_centrifugo_client
        client = get_centrifugo_client()
        if client:
            client.publish(channel, data)
    except Exception as e:
        logger.debug("[Centrifugo] publish failed (non-fatal): %s", e)


def publish_event(
    tenant_id: str,
    event_type: str,
    data: dict[str, Any],
    project_id: str | None = None,
    execution_round_id: str | None = None,
) -> bool:
    """Publish an event to Redis pub/sub and Centrifugo.

    Args:
        tenant_id: Tenant UUID string.
        event_type: Type of event (e.g., 'agent_start', 'usage_recorded').
        data: Event data payload.
        project_id: Optional project ID for filtering.
        execution_round_id: Optional execution round ID for filtering.

    Returns:
        bool: True if published successfully, False otherwise.
    """
    client = _get_redis_client()
    if not client:
        return False

    try:
        message = {
            'type': event_type,
            'data': data,
            'timestamp': datetime.now().isoformat(),
        }
        if project_id:
            message['project_id'] = project_id
        if execution_round_id:
            message['execution_round_id'] = execution_round_id

        from observability.centrifugo import make_channel

        # Publish to tenant channel (Redis)
        channel = make_channel("sse", tenant_id)
        client.publish(channel, json.dumps(message))

        # Also publish to execution-specific channel if provided (Redis)
        if execution_round_id:
            exec_channel = make_channel("execution", execution_round_id)
            client.publish(exec_channel, json.dumps(message))

        # Dual-write to Centrifugo
        centrifugo_data = {'type': event_type, **data}
        if project_id:
            centrifugo_data['project_id'] = project_id
        if execution_round_id:
            centrifugo_data['execution_round_id'] = execution_round_id
            _publish_to_centrifugo(
                make_channel("execution", execution_round_id),
                centrifugo_data,
            )
        # Publish to tenant-level observability channel
        _publish_to_centrifugo(make_channel("sse", tenant_id), centrifugo_data)

        return True

    except Exception as e:
        logger.warning(f"Failed to publish event: {e}")
        return False


def publish_execution_progress(
    execution_round_id: str,
    tenant_id: str,
    status: str,
    *,
    phase: str = '',
    current_agent: str = '',
    current_task: str = '',
    progress_percent: int = 0,
    completed_tasks: int = 0,
    total_tasks: int = 0,
    message: str = '',
    extra_data: dict[str, Any] | None = None,
    # Usage statistics (for frontend display)
    total_tokens: int = 0,
    total_cost_usd: float = 0.0,
    total_llm_calls: int = 0,
    # Current requirement tracking
    current_requirement_id: str | None = None,
) -> bool:
    """Publish execution progress update.

    This is a convenience function for publishing execution progress events.

    Args:
        execution_round_id: The execution round UUID.
        tenant_id: Tenant UUID string.
        status: Current status (pending, running, completed, failed, cancelled).
        phase: Current phase (e.g., 'planning', 'executing', 'validating').
        current_agent: Currently active agent name.
        current_task: Currently executing task description.
        progress_percent: Overall progress percentage (0-100).
        completed_tasks: Number of completed tasks.
        total_tasks: Total number of tasks.
        message: Human-readable status message.
        extra_data: Additional data to include.
        total_tokens: Total tokens consumed so far.
        total_cost_usd: Total cost in USD so far.
        total_llm_calls: Total number of LLM API calls.

    Returns:
        bool: True if published successfully.
    """
    data = {
        'execution_round_id': execution_round_id,
        'status': status,
        'phase': phase,
        'current_agent': current_agent,
        'current_task': current_task,
        'progress_percent': progress_percent,
        'completed_tasks': completed_tasks,
        'total_tasks': total_tasks,
        'message': message,
        # Usage statistics (cost is in CNY from pricing)
        'total_tokens': total_tokens,
        'total_cost_usd': total_cost_usd,
        'total_llm_calls': total_llm_calls,
    }

    # 添加当前需求 ID（用于前端显示需求状态）
    if current_requirement_id:
        data['current_requirement_id'] = current_requirement_id

    if extra_data:
        data.update(extra_data)

    # 写入 AgentTaskItem 数据（用于任务板显示）
    if current_agent and current_task:
        try:
            from execution.models import ExecutionRound
            execution_round = ExecutionRound.objects.filter(id=execution_round_id).first()
            if execution_round:
                _save_agent_task_item(
                    project_id=execution_round.project_id,
                    agent_name=current_agent,
                    task_content=current_task,
                    phase=phase,
                    progress_percent=progress_percent,
                )
        except Exception as e:
            logger.debug("[Observability] Failed to save AgentTaskItem: %s", e)

    return publish_event(
        tenant_id=tenant_id,
        event_type='execution_progress',
        data=data,
        execution_round_id=execution_round_id,
    )


def _extract_user_friendly_message(task: str) -> str:
    """从 Requirement 对象字符串中提取用户友好的消息。

    如果 task 是 Requirement(..., notes='xxx') 格式，提取 notes 字段。
    否则返回原始 task 字符串。

    Args:
        task (`str`):
            任务描述字符串，可能是 Requirement 对象的 repr

    Returns:
        `str`:
            用户友好的任务描述
    """
    if not task or not isinstance(task, str):
        return task or ''

    # 检测 Requirement 对象格式
    if task.startswith('Requirement('):
        # 尝试提取 notes 字段（单引号）
        if "notes='" in task:
            notes_match = re.search(r"notes='([^']*(?:\\'[^']*)*)'", task)
            if notes_match and notes_match.group(1):
                # 还原转义字符
                return notes_match.group(1).replace('\\n', '\n').replace("\\'", "'")
        # 尝试提取 notes 字段（双引号）
        elif 'notes="' in task:
            notes_match = re.search(r'notes="([^"]*(?:\\"[^"]*)*)"', task)
            if notes_match and notes_match.group(1):
                return notes_match.group(1).replace('\\n', '\n').replace('\\"', '"')

    return task


def publish_agent_event(
    execution_round_id: str,
    tenant_id: str,
    event_type: Literal['agent_started', 'agent_completed', 'agent_error'],
    agent_name: str,
    *,
    agent_id: str | None = None,
    task: str | dict = '',
    output: str = '',
    error: str = '',
    duration_ms: float = 0,
    tokens_used: int = 0,
    current_requirement_id: str | None = None,
) -> bool:
    """Publish agent lifecycle event.

    Args:
        execution_round_id: The execution round UUID.
        tenant_id: Tenant UUID string.
        event_type: Type of agent event.
        agent_name: Name of the agent.
        task: Task being executed (string or dict from Requirement.to_dict()).
        output: Output from agent (for completed events).
        error: Error message (for error events).
        duration_ms: Execution duration in milliseconds.
        tokens_used: Tokens consumed during execution.

    Returns:
        bool: True if published successfully.
    """
    # 确保 task 是字符串，避免前端显示 [object Object]
    if isinstance(task, dict):
        task_str = task.get('notes') or task.get('content') or str(task)
    else:
        task_str = str(task) if task else ''

    data = {
        'execution_round_id': execution_round_id,
        'agent_name': agent_name,
        'task': task_str,  # 始终是字符串
    }

    # 添加当前需求 ID（用于前端显示需求状态）
    if current_requirement_id:
        data['current_requirement_id'] = current_requirement_id

    if event_type == 'agent_completed':
        data['output'] = output[:500] if output else ''  # Truncate large outputs
        data['duration_ms'] = duration_ms
        data['tokens_used'] = tokens_used
    elif event_type == 'agent_error':
        data['error'] = error

    # 单独查询 round_number，确保即使后续代码失败也能添加到 SSE 事件
    try:
        from execution.models import ExecutionRound
        execution_round_obj = ExecutionRound.objects.filter(id=execution_round_id).first()
        if execution_round_obj:
            data['round_number'] = execution_round_obj.round_number
    except Exception as e:
        logger.debug("[Observability] Failed to get round_number: %s", e)

    try:
        from execution.models import ExecutionRound
        from observability.models import TimelineEvent

        execution_round = ExecutionRound.objects.select_related('project').filter(
            id=execution_round_id
        ).first()
        if execution_round:
            project_id = str(execution_round.project_id)
            timeline_event_type = (
                'agent_start' if event_type == 'agent_started' else 'agent_end'
            )
            # Handle task as dict (extract notes) or string
            if isinstance(task, dict):
                message = task.get('notes') or str(task)
            else:
                # 从 Requirement 字符串中提取用户友好的描述
                message = _extract_user_friendly_message(task) or output or error or ''

            # 始终创建 TimelineEvent（不再限制 parallel 模式）
            TimelineEvent.objects.create(
                tenant_id=tenant_id,
                event_type=timeline_event_type,
                agentscope_project_id=project_id,
                agentscope_agent_id=agent_id or agent_name,
                node_id='',
                message=str(message)[:500],
                metadata={
                    'agent_name': agent_name,
                    'execution_round_id': execution_round_id,
                    'event_type': event_type,
                    'task': task,
                    'output': output[:500] if output else '',
                    'error': error,
                    'round_number': data.get('round_number'),  # 添加轮次编号用于历史数据展示
                },
            )

            # 写入 AgentThinking 数据（用于右侧抽屉显示）
            _save_agent_thinking(
                project_id=execution_round.project_id,
                agent_name=agent_name,
                content=message,
                event_type=event_type,
            )

            # 写入 AgentCollaboration 数据（用于协作历史显示）
            _save_agent_collaboration(
                project_id=execution_round.project_id,
                agent_name=agent_name,
                content=message,
                event_type=event_type,
                tag=data.get("tag", "discussion"),
            )

            # 当 agent_started 时，创建 thinking 事件（任务分析）
            if event_type == 'agent_started' and task:
                user_friendly_task = _extract_user_friendly_message(task)

                TimelineEvent.objects.create(
                    tenant_id=tenant_id,
                    event_type='thinking',
                    agentscope_project_id=project_id,
                    agentscope_agent_id=agent_id or agent_name,
                    node_id='',
                    message=f"📋 收到任务:\n{user_friendly_task[:500]}",
                    metadata={
                        'agent_name': agent_name,
                        'execution_round_id': execution_round_id,
                        'thinking_type': 'task_received',
                        'content': user_friendly_task[:2000],
                    },
                )
    except Exception as exception:
        logger.debug(
            "[Observability] Failed to store timeline event: %s",
            exception,
        )

    return publish_event(
        tenant_id=tenant_id,
        event_type=event_type,
        data=data,
        execution_round_id=execution_round_id,
    )


def publish_collaboration_event(
    execution_round_id: str,
    tenant_id: str,
    sender_agent_id: str,
    sender_role: str,
    msg_type: str,
    content: str,
    *,
    target_role: str | None = None,
    target_agent_id: str | None = None,
    artifact_key: str | None = None,
) -> bool:
    """Publish agent collaboration message event.

    Args:
        execution_round_id: The execution round UUID.
        tenant_id: Tenant UUID string.
        sender_agent_id: ID of the agent that sent the message.
        sender_role: Role of the sending agent.
        msg_type: Collaboration message type (e.g. 'artifact_share').
        content: Message content.
        target_role: Target role (None means broadcast).
        target_agent_id: Specific target agent ID.
        artifact_key: Artifact key for artifact_share messages.

    Returns:
        bool: True if published successfully.
    """
    # 1. Store TimelineEvent to database
    try:
        from execution.models import ExecutionRound
        from observability.models import TimelineEvent

        execution_round = ExecutionRound.objects.select_related('project').filter(
            id=execution_round_id
        ).first()
        if execution_round:
            project_id = str(execution_round.project_id)
            event_type = 'artifact_shared' if msg_type == 'artifact_share' else 'collaboration_message'

            TimelineEvent.objects.create(
                tenant_id=tenant_id,
                event_type=event_type,
                agentscope_project_id=project_id,
                agentscope_agent_id=sender_agent_id,
                node_id='collaboration',
                message=content[:500],
                metadata={
                    'msg_type': msg_type,
                    'sender_role': sender_role,
                    'target_role': target_role,
                    'target_agent_id': target_agent_id,
                    'artifact_key': artifact_key,
                    'execution_round_id': execution_round_id,
                },
            )

            # Dual-write: REST snapshot table (AgentCollaboration) so the
            # RoundTable history view doesn't lose messages when user reloads.
            # event_type=='broadcast' so _save_agent_collaboration picks
            # direction='received' (the default semantic for incoming messages).
            _save_agent_collaboration(
                project_id=execution_round.project_id,
                agent_name=sender_agent_id,
                content=content,
                event_type=msg_type,
            )
    except Exception as e:
        logger.debug("[Observability] Failed to store collaboration event: %s", e)

    # 2. Publish to Redis SSE (execution channel + tenant channel)
    data = {
        'execution_round_id': execution_round_id,
        'sender_agent_id': sender_agent_id,
        'sender_role': sender_role,
        'msg_type': msg_type,
        'content': content[:500],
        'target_role': target_role,
        'target_agent_id': target_agent_id,
        'artifact_key': artifact_key,
    }
    return publish_event(
        tenant_id=tenant_id,
        event_type='collaboration_message',
        data=data,
        execution_round_id=execution_round_id,
    )


def publish_tool_event(
    execution_round_id: str,
    tenant_id: str,
    tool_name: str,
    *,
    agent_id: str = '',
    agent_name: str = '',
    tool_input: dict[str, Any] | None = None,
    tool_output: str = '',
    success: bool = True,
    duration_ms: float = 0,
    event_subtype: str = 'tool_call',  # tool_call, tool_result
) -> bool:
    """Publish ClaudeCode tool call event.

    This enables real-time visibility into what ClaudeCode is doing:
    - File reads/writes
    - Bash commands
    - Glob/Grep searches
    - And other tool operations

    Args:
        execution_round_id: The execution round UUID.
        tenant_id: Tenant UUID string.
        tool_name: Name of the tool (Read, Write, Edit, Bash, Glob, Grep, etc.)
        agent_id: Agent ID that called the tool.
        agent_name: Human-readable agent name.
        tool_input: Tool input parameters (will be sanitized).
        tool_output: Tool output (truncated).
        success: Whether tool call succeeded.
        duration_ms: Tool execution duration in milliseconds.
        event_subtype: 'tool_call' for start, 'tool_result' for end.

    Returns:
        bool: True if published successfully.
    """
    # Sanitize tool input for display (remove large content)
    sanitized_input = {}
    if tool_input:
        for key, value in tool_input.items():
            if key == 'content' and isinstance(value, str) and len(value) > 100:
                sanitized_input[key] = f"{value[:100]}... ({len(value)} chars)"
            elif isinstance(value, str) and len(value) > 200:
                sanitized_input[key] = f"{value[:200]}..."
            else:
                sanitized_input[key] = value

    # Format human-readable description
    description = _format_tool_description(tool_name, sanitized_input)

    data = {
        'execution_round_id': execution_round_id,
        'tool_name': tool_name,
        'agent_id': agent_id,
        'agent_name': agent_name,
        'tool_input': sanitized_input,
        'tool_output': tool_output[:500] if tool_output else '',
        'success': success,
        'duration_ms': duration_ms,
        'description': description,
        'subtype': event_subtype,
    }

    # 单独查询 round_number，确保即使后续代码失败也能添加到 SSE 事件
    try:
        from execution.models import ExecutionRound
        execution_round_obj = ExecutionRound.objects.filter(id=execution_round_id).first()
        if execution_round_obj:
            data['round_number'] = execution_round_obj.round_number
    except Exception as e:
        logger.debug("[Observability] Failed to get round_number for tool event: %s", e)

    # 写入 TimelineEvent 持久化存储（用于历史数据查询）
    try:
        from execution.models import ExecutionRound
        from observability.models import TimelineEvent

        execution_round = ExecutionRound.objects.filter(id=execution_round_id).first()
        if execution_round:
            TimelineEvent.objects.create(
                tenant_id=tenant_id,
                event_type='tool_call',
                agentscope_project_id=str(execution_round.project_id),
                agentscope_agent_id=agent_id or agent_name,
                message=description,
                metadata={
                    'tool_name': tool_name,
                    'tool_input': sanitized_input,
                    'tool_output': tool_output[:500] if tool_output else '',
                    'success': success,
                    'duration_ms': duration_ms,
                    'agent_name': agent_name,
                    'execution_round_id': execution_round_id,
                    'subtype': event_subtype,
                    'round_number': data.get('round_number'),  # 添加轮次编号用于历史数据展示
                },
            )
    except Exception as e:
        logger.debug("[Observability] Failed to store tool_call timeline: %s", e)

    return publish_event(
        tenant_id=tenant_id,
        event_type='tool_called',
        data=data,
        execution_round_id=execution_round_id,
    )


def publish_thinking_event(
    execution_round_id: str,
    tenant_id: str,
    agent_name: str,
    thinking_content: str,
    *,
    agent_id: str | None = None,
    thinking_type: str = 'reasoning',
) -> bool:
    """Publish agent thinking event for display in thinking history panel.

    This captures the agent's reasoning and planning process before tool calls,
    enabling visibility into the agent's decision-making.

    Args:
        execution_round_id: The execution round UUID.
        tenant_id: Tenant UUID string.
        agent_name: Name of the agent.
        thinking_content: The thinking/reasoning content from the agent.
        agent_id: Optional agent ID.
        thinking_type: Type of thinking (reasoning, planning, task_received).

    Returns:
        bool: True if published successfully.
    """
    if not thinking_content or len(thinking_content.strip()) < 10:
        return False

    try:
        from execution.models import ExecutionRound
        from observability.models import TimelineEvent

        execution_round = ExecutionRound.objects.filter(id=execution_round_id).first()
        if execution_round:
            TimelineEvent.objects.create(
                tenant_id=tenant_id,
                event_type='thinking',
                agentscope_project_id=str(execution_round.project_id),
                agentscope_agent_id=agent_id or agent_name,
                node_id='',
                message=thinking_content[:500],
                metadata={
                    'agent_name': agent_name,
                    'execution_round_id': execution_round_id,
                    'thinking_type': thinking_type,
                    'content': thinking_content[:2000],
                },
            )
            logger.debug(
                "[Observability] Published thinking event: %s (%s)",
                agent_name,
                thinking_type,
            )

            # Dual-write: REST snapshot table (AgentThinking) for page-refresh
            # recovery. SSE-only would lose history when user reloads.
            _save_agent_thinking(
                project_id=execution_round.project_id,
                agent_name=agent_name,
                content=thinking_content,
                event_type=thinking_type,
            )

            # 推送到 Redis 以便 SSE 实时发送到前端
            publish_event(
                tenant_id=tenant_id,
                event_type='agent_thinking',
                data={
                    'execution_round_id': execution_round_id,
                    'agent_id': agent_id or agent_name,
                    'agent_name': agent_name,
                    'thinking_content': thinking_content[:2000],
                    'thinking_type': thinking_type,
                },
                execution_round_id=execution_round_id,
            )

            return True
    except Exception as e:
        logger.debug("[Observability] Failed to publish thinking event: %s", e)

    return False


def publish_task_board_event(
    execution_round_id: str,
    tenant_id: str,
    project_id: str,
    agent_name: str,
    tasks: list[dict[str, Any]],
    *,
    agent_id: str | None = None,
    agent_status: str = 'working',
    current_task_id: str | None = None,
) -> bool:
    """Publish task board update event for display in task board panel.

    This publishes HiveCore's TaskBoard data (not ClaudeCode's TodoWrite).
    The task board shows the actual task assignments and progress from the
    execution engine.

    Args:
        execution_round_id: The execution round UUID.
        tenant_id: Tenant UUID string.
        project_id: Project ID string.
        agent_name: Name of the agent.
        tasks: List of task items with structure:
            - task_id: str
            - description: str
            - status: 'pending' | 'in_progress' | 'completed' | 'failed' | 'blocked'
            - assigned_to: str | None
        agent_id: Optional agent ID.
        agent_status: Agent status ('idle', 'working', 'blocked', 'completed').
        current_task_id: ID of the currently executing task.

    Returns:
        bool: True if published successfully.
    """
    if not tasks:
        return False

    # Build SSE event data
    data = {
        'execution_round_id': execution_round_id,
        'project_id': project_id,
        'agent_name': agent_name,
        'agent_id': agent_id or agent_name,
        'agent_status': agent_status,
        'current_task_id': current_task_id,
        'tasks': tasks,
        'task_count': len(tasks),
        'completed_count': sum(1 for t in tasks if t.get('status') == 'completed'),
        'in_progress_count': sum(1 for t in tasks if t.get('status') == 'in_progress'),
    }

    # Save to TimelineEvent for historical display
    try:
        from execution.models import ExecutionRound
        from observability.models import TimelineEvent

        execution_round = ExecutionRound.objects.filter(id=execution_round_id).first()
        if execution_round:
            # Create task_board type event
            TimelineEvent.objects.create(
                tenant_id=tenant_id,
                event_type='task_board',
                agentscope_project_id=project_id,
                agentscope_agent_id=agent_id or agent_name,
                node_id=current_task_id or '',
                message=f"📋 任务板更新: {data['completed_count']}/{data['task_count']} 完成",
                metadata={
                    'agent_name': agent_name,
                    'execution_round_id': execution_round_id,
                    'agent_status': agent_status,
                    'current_task_id': current_task_id,
                    'tasks': tasks[:10],  # Limit to 10 tasks to avoid large payload
                    'task_count': data['task_count'],
                    'completed_count': data['completed_count'],
                    'in_progress_count': data['in_progress_count'],
                },
            )
            logger.debug(
                "[Observability] Published task_board event: %s (%d tasks)",
                agent_name,
                len(tasks),
            )

            # Dual-write: REST snapshot table (AgentTaskItem) so the
            # RoundTable task panel + WorkSpace gantt don't lose tasks
            # when user reloads. Each task becomes a row; status /
            # progress / duration come straight from the runtime payload
            # when present, so the timeline can render mid-flight states.
            for t in tasks:
                raw_status = (t.get('status') or 'pending').lower()
                progress = t.get('progress')
                if progress is None:
                    progress = 100 if raw_status == 'completed' else (
                        50 if raw_status in ('in_progress', 'running') else 0
                    )
                _save_agent_task_item(
                    project_id=int(project_id),
                    agent_name=agent_name,
                    task_content=t.get('description', ''),
                    phase=raw_status,
                    progress_percent=int(progress),
                    duration_minutes=t.get('duration_minutes'),
                    started_at=t.get('started_at'),
                    completed_at=t.get('completed_at'),
                    task_uid=t.get('task_uid'),
                )
    except Exception as e:
        logger.debug("[Observability] Failed to save task_board to DB: %s", e)

    # Publish SSE event
    return publish_event(
        tenant_id=tenant_id,
        event_type='task_board_updated',
        data=data,
        execution_round_id=execution_round_id,
        project_id=project_id,
    )


def _format_tool_description(tool_name: str, tool_input: dict[str, Any] | None) -> str:
    """Format tool call into human-readable description.

    Args:
        tool_name: Name of the tool.
        tool_input: Tool input parameters.

    Returns:
        Human-readable description in Chinese.
    """
    if not tool_input:
        return f"调用 {tool_name}"

    if tool_name == 'Read':
        file_path = tool_input.get('file_path', '')
        return f"📖 读取文件: {file_path}"

    elif tool_name == 'Write':
        file_path = tool_input.get('file_path', '')
        content = tool_input.get('content', '')
        char_count = len(content) if isinstance(content, str) else 0
        return f"✏️ 写入文件: {file_path} ({char_count} 字符)"

    elif tool_name == 'Edit':
        file_path = tool_input.get('file_path', '')
        return f"🔧 编辑文件: {file_path}"

    elif tool_name == 'Bash':
        command = tool_input.get('command', '')[:60]
        return f"💻 执行命令: {command}"

    elif tool_name == 'Glob':
        pattern = tool_input.get('pattern', '')
        return f"🔍 搜索文件: {pattern}"

    elif tool_name == 'Grep':
        pattern = tool_input.get('pattern', '')
        return f"🔍 搜索内容: {pattern}"

    elif tool_name == 'TodoWrite':
        return "📋 更新任务列表"

    elif tool_name == 'Task':
        prompt = tool_input.get('prompt', '')[:50]
        return f"🤖 启动子任务: {prompt}..."

    else:
        return f"🔧 {tool_name}"


def _save_agent_thinking(
    project_id: int,
    agent_name: str,
    content: str,
    event_type: str,
) -> None:
    """Save agent thinking to database for detail panel display.

    Args:
        project_id: Project ID.
        agent_name: Agent name or agent_no.
        content: Thinking content (task or output).
        event_type: Event type (agent_started, agent_completed, agent_error).
    """
    if not content:
        return

    try:
        from django.db.models import Q
        from api.models import AgentThinking, TeamMember

        # 查找项目中的 TeamMember，匹配 agent name 或 agent_no
        team_member = TeamMember.objects.select_related('agent').filter(
            project_id=project_id
        ).filter(
            # 尝试匹配 agent.name 或 agent.agent_no
            Q(agent__name__icontains=agent_name) |
            Q(agent__agent_no__icontains=agent_name)
        ).first()

        if not team_member:
            # 尝试直接通过 agent_no 查找（metaso 格式可能完全匹配）
            team_member = TeamMember.objects.select_related('agent').filter(
                project_id=project_id,
                agent__agent_no=agent_name,
            ).first()

        if not team_member:
            # 尝试模糊匹配
            for tm in TeamMember.objects.select_related('agent').filter(project_id=project_id):
                if (agent_name.lower() in tm.agent_name.lower() or
                    tm.agent_name.lower() in agent_name.lower() or
                    agent_name.lower() in tm.agent_no.lower() or
                    tm.agent_no.lower() in agent_name.lower()):
                    team_member = tm
                    break

        if team_member:
            # Append a new AgentThinking row so the RoundTable can show a
            # timeline of thoughts instead of just the latest one.
            # Cap at 100 rows per (agent, project) to bound DB growth:
            # drop the oldest before insert if at-or-above the limit.
            MAX_PER_AGENT = 100
            existing_count = AgentThinking.objects.filter(
                agent=team_member.agent,
                project_id=project_id,
            ).count()
            if existing_count >= MAX_PER_AGENT:
                ids_to_drop = list(
                    AgentThinking.objects.filter(
                        agent=team_member.agent,
                        project_id=project_id,
                    ).order_by('created_at').values_list('id', flat=True)[
                        :existing_count - MAX_PER_AGENT + 1
                    ]
                )
                AgentThinking.objects.filter(id__in=ids_to_drop).delete()
            # De-duplicate consecutive duplicates (best-effort) so backfill
            # of repeated identical TimelineEvent rows doesn't blow up the
            # snapshot. Compare against the most recent row.
            # Phase 8: agent FK nullable; use agent_no as the natural
            # per-agent locator for Phase-5 rows.
            tm_agent_no = team_member.agent_no or (
                team_member.agent.agent_no if team_member.agent_id else ""
            )
            last = AgentThinking.objects.filter(
                project_id=project_id,
            ).filter(
                Q(agent=team_member.agent) if team_member.agent_id
                else Q(agent_no=tm_agent_no, agent__isnull=True)
            ).order_by('-created_at').first()
            content_clipped = content[:2000]
            if last is not None and last.content == content_clipped:
                return  # same as last entry — skip
            AgentThinking.objects.create(
                agent=team_member.agent,
                agent_no=tm_agent_no,
                project_id=project_id,
                content=content_clipped,
            )
            logger.debug(
                "[Observability] Created AgentThinking for agent %s: %s",
                agent_name,
                content[:100],
            )
        else:
            logger.debug(
                "[Observability] Could not find TeamMember for agent %s in project %d",
                agent_name,
                project_id,
            )
    except Exception as e:
        logger.debug("[Observability] Failed to save AgentThinking: %s", e)


_PHASE_TO_TASK_STATUS = {
    'completed': 'done',
    'finished': 'done',
    'done': 'done',
    'failed': 'error',
    'error': 'error',
    'errored': 'error',
    'running': 'working',
    'executing': 'working',
    'in_progress': 'working',
    'working': 'working',
    'started': 'working',
}


def _derive_task_status(phase: str | None, progress_percent: int) -> str:
    """Map (phase, progress) to AgentTaskItem.Status.

    phase wins when it maps cleanly; otherwise we fall back to progress.
    """
    if phase:
        mapped = _PHASE_TO_TASK_STATUS.get(phase.lower())
        if mapped:
            return mapped
    if progress_percent >= 100:
        return 'done'
    if progress_percent > 0:
        return 'working'
    return 'waiting'


def _save_agent_task_item(
    project_id: int,
    agent_name: str,
    task_content: str,
    phase: str,
    progress_percent: int,
    *,
    status: str | None = None,
    duration_minutes: int | None = None,
    started_at: str | None = None,
    completed_at: str | None = None,
    task_uid: str | None = None,
    inner_round_number: int = 1,
) -> None:
    """Save / upsert agent task item for the task board + WorkSpace gantt.

    Args:
        project_id: Project ID.
        agent_name: Agent name or agent_no.
        task_content: Current task description.
        phase: Current execution phase (used to derive ``status`` when
            ``status`` is not given).
        progress_percent: Progress percentage 0-100.
        status: Explicit lifecycle status; overrides phase mapping.
        duration_minutes: Estimated or elapsed duration in minutes.
        started_at: ISO8601 timestamp when the task transitioned into
            working; takes precedence over the auto-set "now" fallback.
        completed_at: ISO8601 timestamp when task finished (done / error).
        task_uid: Stable task identifier (sidecar's board_task_id, e.g.
            ``<agent_id>/<subtask_id>``).  When supplied this becomes
            the primary upsert key — R4 plan + start + complete artifacts
            all reference the same row instead of creating duplicates
            when descriptions diverge (e.g. supervisor adds runtime
            context to the body).  Falls back to content match when blank.
    """
    if not task_content:
        return

    try:
        from django.utils import timezone
        from django.db.models import Q
        from api.models import AgentTaskItem, TeamMember

        # 查找项目中的 TeamMember
        team_member = TeamMember.objects.select_related('agent').filter(
            project_id=project_id
        ).filter(
            Q(agent__name__icontains=agent_name) |
            Q(agent__agent_no__icontains=agent_name)
        ).first()

        if not team_member:
            team_member = TeamMember.objects.select_related('agent').filter(
                project_id=project_id,
                agent__agent_no=agent_name,
            ).first()

        if not team_member:
            # 尝试模糊匹配
            for tm in TeamMember.objects.select_related('agent').filter(project_id=project_id):
                if (agent_name.lower() in tm.agent_name.lower() or
                    tm.agent_name.lower() in agent_name.lower() or
                    agent_name.lower() in tm.agent_no.lower() or
                    tm.agent_no.lower() in agent_name.lower()):
                    team_member = tm
                    break

        if not team_member:
            return

        # Phase 8: project + agent_no is the new natural key. ``agent``
        # FK may be NULL for Phase-5 TeamMembers; fall back to the
        # flat agent_no when locating existing rows / next order.
        tm_agent_no = team_member.agent_no or (
            team_member.agent.agent_no if team_member.agent_id else ""
        )
        owner_filter = (
            Q(agent=team_member.agent) if team_member.agent_id
            else Q(agent_no=tm_agent_no, agent__isnull=True)
        )

        resolved_status = status or _derive_task_status(phase, progress_percent)
        resolved_progress = max(0, min(100, int(progress_percent or 0)))

        def _parse_iso(ts: str | None):
            if not ts:
                return None
            try:
                from datetime import datetime as _dt
                # Accept "...Z" by translating to "+00:00" for fromisoformat.
                return _dt.fromisoformat(ts.replace('Z', '+00:00'))
            except (ValueError, TypeError):
                return None

        started_dt = _parse_iso(started_at)
        completed_dt = _parse_iso(completed_at)

        # Stable upsert key path: task_uid (sidecar board_task_id) is the
        # cleanest identifier — every lifecycle event for the same task
        # references the same id, so the row updates in place instead of
        # the old content-match approach creating duplicates whenever the
        # description body diverges (e.g. supervisor escalations rewrap
        # the description with runtime context).
        existing = None
        if task_uid:
            existing = AgentTaskItem.objects.filter(
                project_id=project_id, task_uid=task_uid,
            ).filter(owner_filter).first()
        if existing is None:
            existing = AgentTaskItem.objects.filter(
                project_id=project_id,
                content=task_content[:500],
            ).filter(owner_filter).first()

        if existing:
            existing.status = resolved_status
            existing.progress = resolved_progress
            existing.is_checked = resolved_status == 'done'
            # Backfill task_uid the first time we see one for an
            # existing (content-matched) row.
            if task_uid and not existing.task_uid:
                existing.task_uid = task_uid[:128]
            if duration_minutes is not None:
                existing.duration_minutes = duration_minutes
            # started_at policy: explicit param wins; otherwise auto-stamp
            # the first time we see a non-waiting status. Never overwrite
            # a previously-recorded start with a later "now".
            if started_dt is not None and existing.started_at is None:
                existing.started_at = started_dt
            elif existing.started_at is None and resolved_status in ('working', 'done', 'error'):
                existing.started_at = timezone.now()
            if completed_dt is not None:
                existing.completed_at = completed_dt
            elif existing.completed_at is None and resolved_status in ('done', 'error'):
                existing.completed_at = timezone.now()
            existing.save(update_fields=[
                'status', 'progress', 'is_checked', 'duration_minutes',
                'started_at', 'completed_at', 'task_uid',
            ])
            return

        max_order = AgentTaskItem.objects.filter(
            project_id=project_id,
        ).filter(owner_filter).order_by('-order').values_list('order', flat=True).first() or 0

        AgentTaskItem.objects.create(
            agent=team_member.agent,  # may be None — column now nullable
            agent_no=tm_agent_no,
            task_uid=(task_uid or "")[:128],
            project_id=project_id,
            category=phase or 'executing',
            content=task_content[:500],
            is_checked=resolved_status == 'done',
            status=resolved_status,
            progress=resolved_progress,
            duration_minutes=duration_minutes,
            started_at=(
                started_dt
                or (timezone.now() if resolved_status in ('working', 'done', 'error') else None)
            ),
            completed_at=(
                completed_dt
                or (timezone.now() if resolved_status in ('done', 'error') else None)
            ),
            order=max_order + 1,
            # Inner-round tag is sticky to the round that *created* the
            # row. Subsequent updates (start → complete) hit the upsert
            # branch above and intentionally don't touch this — same
            # task_uid across rounds means "logical continuation of the
            # original task"; the row stays under its origin round.
            inner_round_number=max(1, int(inner_round_number)),
        )
        logger.debug(
            "[Observability] Created AgentTaskItem for agent %s: %s",
            agent_name,
            task_content[:100],
        )
    except Exception as e:
        logger.debug("[Observability] Failed to save AgentTaskItem: %s", e)


_TITLE_PHASE_PREFIX_RE = re.compile(r'^\[[^\]]+\]\s*')


def _derive_collab_title(content: str, max_len: int = 60) -> str:
    """Best-effort short title from collaboration body.

    Strips a leading "[R1]" / "[consensus_r3]" phase tag so the title
    surface as the actual subject, then takes the first newline-separated
    line clipped to ``max_len`` chars.
    """
    if not content:
        return ""
    stripped = _TITLE_PHASE_PREFIX_RE.sub('', content.strip(), count=1)
    head = stripped.splitlines()[0] if stripped else ""
    return head[:max_len].strip()


def _save_agent_collaboration(
    project_id: int,
    agent_name: str,
    content: str,
    event_type: str,
    *,
    title: str | None = None,
    inner_round_number: int = 1,
    tag: str = "discussion",
    phase: str = "",
) -> None:
    """Save agent collaboration to database for collaboration history display.

    Args:
        project_id: Project ID.
        agent_name: Agent name or agent_no.
        content: Collaboration message content.
        event_type: Event type (agent_started, agent_completed, agent_error).
        title: Explicit mail-style subject; falls back to a slice of content.
        tag: Collaboration message category (discussion/output/decision).
        phase: Round-table phase tag (consensus_r1/r2/r3/r3_final), empty
            for non-consensus collaboration events.
    """
    if not content:
        return

    try:
        from django.db.models import Q
        from api.models import AgentCollaboration, TeamMember

        # 查找项目中的 TeamMember
        team_member = TeamMember.objects.select_related('agent').filter(
            project_id=project_id
        ).filter(
            Q(agent__name__icontains=agent_name) |
            Q(agent__agent_no__icontains=agent_name)
        ).first()

        if not team_member:
            team_member = TeamMember.objects.select_related('agent').filter(
                project_id=project_id,
                agent__agent_no=agent_name,
            ).first()

        if not team_member:
            # 尝试模糊匹配
            for tm in TeamMember.objects.select_related('agent').filter(project_id=project_id):
                if (agent_name.lower() in tm.agent_name.lower() or
                    tm.agent_name.lower() in agent_name.lower() or
                    agent_name.lower() in tm.agent_no.lower() or
                    tm.agent_no.lower() in agent_name.lower()):
                    team_member = tm
                    break

        if team_member:
            # 根据事件类型确定方向
            direction = 'sent' if event_type == 'agent_completed' else 'received'

            # Phase 8: agent FK is nullable; mirror agent_no for Phase-5 TMs.
            tm_agent_no = team_member.agent_no or (
                team_member.agent.agent_no if team_member.agent_id else ""
            )
            resolved_title = (title or _derive_collab_title(content))[:200]
            AgentCollaboration.objects.create(
                agent=team_member.agent,
                agent_no=tm_agent_no,
                project_id=project_id,
                direction=direction,
                from_agent=None,  # System message
                to_agent=None,
                title=resolved_title,
                content=content[:1000],
                inner_round_number=max(1, int(inner_round_number)),
                tag=tag,
                phase=phase,
            )
            logger.debug(
                "[Observability] Created AgentCollaboration for agent %s: %s",
                agent_name,
                content[:100],
            )
    except Exception as e:
        logger.debug("[Observability] Failed to save AgentCollaboration: %s", e)


def _save_project_decision(
    project_id: int,
    category: str,
    key: str,
    value: str,
    description: str = "",
    made_by_agent_name: str = "",
    round_index: int = 0,
    execution_round_id: str | None = None,
) -> None:
    """Persist a ProjectDecision row produced by the round-table R2/R3 consensus.

    Idempotent: if an active decision with the same (project, category, key)
    already exists with the same value, the call is a no-op; if the value
    changed, the existing row is superseded and a new active row is created.

    Args:
        project_id (`int`):
            Django Project pk.
        category (`str`):
            One of ProjectDecision.Category choices
            (tech_stack / architecture / file_structure / api_design /
            component / constraint / dependency / tooling). Invalid values
            are dropped via the broad except.
        key (`str`):
            Decision key (e.g. ``repo:frontend``).
        value (`str`):
            Decision value (e.g. ``Vue 3``).
        description (`str`, optional):
            Human-readable rationale.
        made_by_agent_name (`str`, optional):
            Agent name string; used for FK lookup and preserved as text.
        round_index (`int`, optional):
            R1/R2/R3/R4 sub-round index when the decision was emitted.
        execution_round_id (`str | None`, optional):
            ExecutionRound UUID for FK link.
    """
    if not category or not key or not value:
        return

    try:
        from api.models import Agent, ProjectDecision
        from execution.models import ExecutionRound

        agent = None
        if made_by_agent_name:
            agent = Agent.objects.filter(name=made_by_agent_name).first()

        execution_round = None
        if execution_round_id:
            try:
                execution_round = ExecutionRound.objects.filter(
                    id=execution_round_id
                ).first()
            except (ValueError, TypeError):
                pass

        key_clipped = str(key)[:200]
        value_clipped = str(value)
        existing = ProjectDecision.objects.filter(
            project_id=project_id,
            category=category,
            key=key_clipped,
            is_active=True,
        ).first()

        if existing and existing.value == value_clipped:
            return

        # Drop the old active flag BEFORE inserting the new row — the
        # UniqueConstraint (project, category, key) is filtered on
        # ``is_active=True`` and would otherwise reject the insert.
        if existing:
            existing.is_active = False
            existing.save(update_fields=["is_active", "updated_at"])

        new_decision = ProjectDecision.objects.create(
            project_id=project_id,
            execution_round=execution_round,
            category=category,
            key=key_clipped,
            value=value_clipped,
            description=description or "",
            made_by_agent=agent,
            made_by_agent_name=made_by_agent_name or "",
            round_index=round_index,
        )
        if existing:
            existing.superseded_by = new_decision
            existing.save(update_fields=["superseded_by", "updated_at"])

        logger.debug(
            "[Observability] Created ProjectDecision %s:%s = %s",
            category,
            key_clipped,
            value_clipped[:50],
        )
    except Exception as e:
        logger.debug("[Observability] Failed to save ProjectDecision: %s", e)


def publish_round_completed(
    execution_round_id: str,
    tenant_id: str,
    *,
    round_number: int = 1,
    status: str = 'completed',
    total_requirements: int = 0,
    passed_requirements: int = 0,
    failed_requirements: int = 0,
    summary: str = '',
) -> bool:
    """Publish round completion event with acceptance results.

    This event is sent when a single execution round finishes its acceptance
    validation. Frontend can use this to update the requirements status display
    without polling the full acceptance_map.

    Args:
        execution_round_id: The execution round UUID.
        tenant_id: Tenant UUID string.
        round_number: The round number (1-based).
        status: Final status ('completed' or 'failed').
        total_requirements: Total number of requirements validated.
        passed_requirements: Number of requirements that passed.
        failed_requirements: Number of requirements that failed.
        summary: Human-readable summary of the round result.

    Returns:
        bool: True if published successfully.
    """
    return publish_event(
        tenant_id=tenant_id,
        event_type='round_completed',
        data={
            'execution_round_id': execution_round_id,
            'round_number': round_number,
            'status': status,
            'total_requirements': total_requirements,
            'passed_requirements': passed_requirements,
            'failed_requirements': failed_requirements,
            'summary': summary,
        },
        execution_round_id=execution_round_id,
    )


def publish_topology_update(
    execution_round_id: str,
    tenant_id: str,
    updates: list[dict],
    progress: dict | None = None,
) -> bool:
    """Publish topology node status incremental update.

    Args:
        execution_round_id: The execution round UUID.
        tenant_id: Tenant UUID string.
        updates: List of node change dicts, each with node_id, status, etc.
        progress: Optional progress summary dict.

    Returns:
        bool: True if published successfully.
    """
    data: dict[str, Any] = {
        'execution_round_id': execution_round_id,
        'updates': updates,
    }
    if progress:
        data['progress'] = progress
    return publish_event(
        tenant_id=tenant_id,
        event_type='topology_update',
        data=data,
        execution_round_id=execution_round_id,
    )


def publish_artifact_event(
    execution_round_id: str,
    tenant_id: str,
    artifact_type: str,
    file_path: str,
    file_name: str,
    *,
    language: str = '',
    size_bytes: int = 0,
    generated_by: str = '',
    change_type: str = '',
    additions: int = 0,
    deletions: int = 0,
    author_agent_name: str = '',
) -> bool:
    """Publish artifact creation event.

    Args:
        execution_round_id: The execution round UUID.
        tenant_id: Tenant UUID string.
        artifact_type: Type of artifact (code, config, document, etc.).
        file_path: Full path to the file.
        file_name: File name.
        language: Programming language (for code files).
        size_bytes: File size in bytes.
        generated_by: Agent that generated this artifact.
        change_type: Git change type (added/modified/deleted).
        additions: Lines added.
        deletions: Lines deleted.
        author_agent_name: Name of the agent that authored this change.

    Returns:
        bool: True if published successfully.
    """
    return publish_event(
        tenant_id=tenant_id,
        event_type='artifact_created',
        data={
            'execution_round_id': execution_round_id,
            'artifact_type': artifact_type,
            'file_path': file_path,
            'file_name': file_name,
            'language': language,
            'size_bytes': size_bytes,
            'generated_by': generated_by,
            'change_type': change_type,
            'additions': additions,
            'deletions': deletions,
            'author_agent_name': author_agent_name,
        },
        execution_round_id=execution_round_id,
    )




def publish_filetree_updated(
    execution_round_id: str,
    tenant_id: str,
    *,
    files_count: int = 0,
    new_files: list[str] | None = None,
    modified_files: list[str] | None = None,
    agent_name: str = '',
    tool_name: str = '',
) -> bool:
    """Publish filetree update event after tool execution.

    Part of the Per-Tool-Call architecture: notifies frontend
    to refresh filetree after each toolkit execution.

    Args:
        execution_round_id: The execution round UUID.
        tenant_id: Tenant UUID string.
        files_count: Total number of files in workspace.
        new_files: List of newly created file paths.
        modified_files: List of modified file paths.
        agent_name: Agent that triggered the tool.
        tool_name: Tool that was executed (e.g., 'claude_code_edit').

    Returns:
        bool: True if published successfully.
    """
    return publish_event(
        tenant_id=tenant_id,
        event_type='filetree_updated',
        data={
            'execution_round_id': execution_round_id,
            'files_count': files_count,
            'new_files': new_files or [],
            'modified_files': modified_files or [],
            'agent_name': agent_name,
            'tool_name': tool_name,
        },
        execution_round_id=execution_round_id,
    )


# ============ Design Session Events ============


DesignEventType = Literal[
    'design_connected',      # Initial connection with current state
    'design_operation',      # Single design operation (add/update/delete element)
    'design_page_start',     # New page started
    'design_page_end',       # Page completed
    'design_completed',      # Design generation completed
    'design_error',          # Error during design generation
]


def publish_design_event(
    design_session_id: str,
    tenant_id: str,
    event_type: str,
    data: dict[str, Any],
    *,
    project_id: str | None = None,
) -> bool:
    """Publish design event to Redis pub/sub.

    Args:
        design_session_id: The design session UUID.
        tenant_id: Tenant UUID string.
        event_type: Type of design event (see DesignEventType).
        data: Event data payload.
        project_id: Optional project ID for filtering.

    Returns:
        bool: True if published successfully, False otherwise.
    """
    client = _get_redis_client()
    if not client:
        return False

    try:
        message = {
            'type': event_type,
            'data': data,
            'timestamp': datetime.now().isoformat(),
            'design_session_id': design_session_id,
        }
        if project_id:
            message['project_id'] = project_id

        from observability.centrifugo import make_channel

        # Publish to design session channel (Redis)
        channel = make_channel("design", design_session_id)
        client.publish(channel, json.dumps(message))

        # Also publish to tenant channel for monitoring (Redis)
        tenant_channel = make_channel("sse", tenant_id)
        client.publish(tenant_channel, json.dumps(message))

        # Dual-write to Centrifugo
        _publish_to_centrifugo(
            make_channel("design", design_session_id),
            {'type': event_type, **data},
        )

        return True

    except Exception as e:
        logger.warning(f"Failed to publish design event: {e}")
        return False


def publish_design_operation(
    design_session_id: str,
    tenant_id: str,
    operation: dict[str, Any],
    *,
    version: int = 0,
    project_id: str | None = None,
) -> bool:
    """Publish a design operation event.

    Convenience function for publishing design operations from LLM streaming.

    Args:
        design_session_id: The design session UUID.
        tenant_id: Tenant UUID string.
        operation: The operation dictionary (event, op, element, etc.).
        version: Current state version.
        project_id: Optional project ID.

    Returns:
        bool: True if published successfully.
    """
    data = {
        'design_session_id': design_session_id,
        'operation': operation,
        'version': version,
    }

    event_type = operation.get('event', 'element')
    if event_type == 'page_start':
        sse_event_type = 'design_page_start'
    elif event_type == 'page_end':
        sse_event_type = 'design_page_end'
    elif event_type == 'done':
        sse_event_type = 'design_completed'
    else:
        sse_event_type = 'design_operation'

    return publish_design_event(
        design_session_id=design_session_id,
        tenant_id=tenant_id,
        event_type=sse_event_type,
        data=data,
        project_id=project_id,
    )


def publish_design_status_change(
    design_session_id: str,
    tenant_id: str,
    *,
    new_status: str,
    version: int = 0,
    project_id: str | None = None,
) -> bool:
    """Publish a design status change event.

    Args:
        design_session_id: The design session UUID.
        tenant_id: Tenant UUID string.
        new_status: The new status value (generating, background, stopped, completed).
        version: Current state version.
        project_id: Optional project ID.

    Returns:
        bool: True if published successfully.
    """
    return publish_design_event(
        design_session_id=design_session_id,
        tenant_id=tenant_id,
        event_type='design_status_change',
        data={
            'design_session_id': design_session_id,
            'new_status': new_status,
            'version': version,
        },
        project_id=project_id,
    )


def publish_design_completed(
    design_session_id: str,
    tenant_id: str,
    *,
    version: int = 0,
    epgz_url: str = '',
    page_count: int = 0,
    element_count: int = 0,
    project_id: str | None = None,
) -> bool:
    """Publish design completed event.

    Args:
        design_session_id: The design session UUID.
        tenant_id: Tenant UUID string.
        version: Final state version.
        epgz_url: Presigned URL for the generated .epgz file.
        page_count: Number of pages in the design.
        element_count: Number of elements in the design.
        project_id: Optional project ID.

    Returns:
        bool: True if published successfully.
    """
    return publish_design_event(
        design_session_id=design_session_id,
        tenant_id=tenant_id,
        event_type='design_completed',
        data={
            'design_session_id': design_session_id,
            'version': version,
            'epgz_url': epgz_url,
            'page_count': page_count,
            'element_count': element_count,
        },
        project_id=project_id,
    )


# ─── Topology snapshot persistence ─────────────────────────────────
#
# ContainerOrchestrator computes the complete topology (5-stage
# pipeline + requirements + edges + progress) inside its own process
# and broadcasts it via SSE. The new orchestrator does NOT write the
# legacy ``ExecutionRound.task_graph_state`` field that the prior REST
# topology view derived its output from. As a result, rounds executed
# by ContainerOrchestrator have an empty ``/topology/`` response even
# though the SSE stream carries the full graph.
#
# To fix this, the orchestrator also POSTs the snapshot to
# ``IngestTimelineView`` with ``event_type='topology_init'``. This
# helper persists the payload under ``ExecutionProgress.topology_state
# ['snapshot']``; ``ExecutionTopologyView`` then prefers that key over
# the legacy derivation path.


def _save_topology_snapshot(
    *,
    execution_round_id: str | None,
    snapshot: dict[str, Any],
) -> None:
    """Persist a topology snapshot under ExecutionProgress.topology_state.

    Args:
        execution_round_id (`str | None`):
            UUID string of the ExecutionRound that owns this topology.
            No-op when empty (the orchestrator should always pass it,
            but we don't want a malformed event to crash the ingest).
        snapshot (`dict[str, Any]`):
            Full TopologyResponse-shaped dict — pipeline, requirements,
            edges, progress. Stored verbatim so REST consumers do not
            need to re-derive anything.
    """
    if not execution_round_id or not snapshot:
        return
    from django.db import transaction
    from execution.models import ExecutionRound, ExecutionProgress

    try:
        with transaction.atomic():
            try:
                er = ExecutionRound.objects.select_for_update().get(
                    pk=execution_round_id,
                )
            except ExecutionRound.DoesNotExist:
                logger.warning(
                    "[topology_init] round %s not found",
                    execution_round_id,
                )
                return
            progress, _ = ExecutionProgress.objects.get_or_create(
                execution_round=er,
            )
            ts = progress.topology_state or {}
            ts["snapshot"] = snapshot
            progress.topology_state = ts
            progress.save(update_fields=["topology_state"])
    except Exception:
        logger.exception(
            "[topology_init] failed to persist snapshot for round %s",
            execution_round_id,
        )


def _apply_topology_update(
    *,
    execution_round_id: str | None,
    update: dict[str, Any],
    progress: dict[str, Any] | None = None,
) -> None:
    """Apply an incremental topology update to the persisted snapshot.

    ``update`` matches the SSE ``topology_update`` event shape:
    ``{node_id, status, started_at?, completed_at?}``. The helper
    locates the node within the cached snapshot's pipeline and patches
    it in place so subsequent REST reads reflect live state without
    waiting for a re-init.

    Args:
        execution_round_id (`str | None`):
            UUID string of the ExecutionRound; no-op when blank.
        update (`dict[str, Any]`):
            Single node patch — ``node_id`` is the lookup key.
        progress (`dict[str, Any] | None`, optional):
            Optional updated progress block (``completed_nodes``,
            ``total_nodes``, ``percent``). Overwrites the snapshot's
            ``progress`` when present.
    """
    node_id = (update or {}).get("node_id")
    if not execution_round_id or not node_id:
        return
    new_status = update.get("status")
    started_at = update.get("started_at")
    completed_at = update.get("completed_at")

    from django.db import transaction
    from execution.models import ExecutionRound, ExecutionProgress

    try:
        with transaction.atomic():
            try:
                er = ExecutionRound.objects.select_for_update().get(
                    pk=execution_round_id,
                )
            except ExecutionRound.DoesNotExist:
                return
            try:
                prog = er.progress
            except ExecutionProgress.DoesNotExist:
                return
            ts = prog.topology_state or {}
            snapshot = ts.get("snapshot")
            if not snapshot:
                # No init yet — nothing to patch. The next topology_init
                # event will pick up the freshest state anyway.
                return
            pipeline = snapshot.get("pipeline") or []
            patched = False
            for stage in pipeline:
                for n in stage.get("nodes", []):
                    if n.get("id") == node_id:
                        if new_status:
                            n["status"] = new_status
                        if started_at:
                            n["started_at"] = started_at
                        if completed_at:
                            n["completed_at"] = completed_at
                        patched = True
                        break
                if patched:
                    break
            if progress:
                snapshot["progress"] = progress
            ts["snapshot"] = snapshot
            prog.topology_state = ts
            prog.save(update_fields=["topology_state"])
    except Exception:
        logger.exception(
            "[topology_update] failed to patch node %s of round %s",
            node_id, execution_round_id,
        )


# ─── Execution phase persistence ───────────────────────────────────
#
# ContainerOrchestrator emits ``on_progress(phase=...)`` at every
# round-table milestone (``consensus_r1``..``consensus_r5_5``) and
# execution-phase change (``executing`` / ``merging`` / ``uploading`` /
# ``acceptance`` ...). The SSE stream is transient — by the time a
# user lands on the V2 RoundTable page, the consensus phases may have
# already streamed by. Persisting the latest phase to
# ``ExecutionProgress.current_phase`` keeps the REST snapshot in sync
# so consumers can read it directly instead of deriving from indirect
# signals (decisions count, taskItems count) which break on rounds
# that skip a stage.

# Activity/usage event tags that ride the ``on_progress(phase=...)`` channel but
# are NOT execution stages. ``cli_activity`` (a per-tool-call CLI heartbeat fired
# every few seconds while an agent runs Claude Code) and ``usage_update`` (a token
# usage tick) carry a message/usage payload only — letting them overwrite
# ``current_phase`` clobbers the real stage (``executing`` / ``acceptance_*`` /
# ``consensus_*``) constantly, which breaks stage display and any phase-driven UI
# (e.g. 会议室↔办公室 auto-navigation). Their other fields are still persisted; only
# ``current_phase`` is preserved.
_TRANSIENT_PROGRESS_PHASES = frozenset({"cli_activity", "usage_update"})


def _save_execution_phase(
    *,
    execution_round_id: str | None,
    phase: str,
    current_agent: str = "",
    current_task: str = "",
    progress_percent: int | None = None,
    inner_round_number: int | None = None,
) -> None:
    """Update ExecutionProgress.current_phase for a round.

    Mirrors ``ExecutionProgress.update_phase`` plus optional
    ``progress_percent`` write, but is callable from the observability
    ingest layer without needing to fetch the round / model directly
    in views.

    Args:
        execution_round_id (`str | None`):
            UUID string; no-op when blank or the round doesn't exist.
        phase (`str`):
            Phase tag (e.g. ``consensus_r1``, ``executing``). No-op when
            empty.
        current_agent (`str`, optional):
            Human-readable agent label; written to
            ``ExecutionProgress.current_agent``.
        current_task (`str`, optional):
            Short message describing the current activity; written to
            ``current_task`` (capped at 255 chars by the model field).
        progress_percent (`int | None`, optional):
            0-100 progress percent. Only written when not None and >= 0.
        inner_round_number (`int | None`, optional):
            Current inner round (1=首轮, 2+=增量轮). Persisted to
            ``ExecutionProgress.current_inner_round`` so the V2 RoundTable
            sidebar can highlight the latest round; also bumps
            ``ExecutionRound.current_inner_round`` for REST consumers
            that don't go through ExecutionProgress.
    """
    if not execution_round_id or not phase:
        return
    from django.db import transaction
    from execution.models import ExecutionRound, ExecutionProgress

    try:
        with transaction.atomic():
            er = ExecutionRound.objects.filter(
                pk=execution_round_id,
            ).first()
            if er is None:
                return
            progress, _ = ExecutionProgress.objects.get_or_create(
                execution_round=er,
            )
            update_fields = ["updated_at"]
            # Keep the last meaningful stage on current_phase; transient activity
            # tags (cli_activity / usage_update) only update the message/usage.
            if phase not in _TRANSIENT_PROGRESS_PHASES:
                progress.current_phase = phase[:50]
                update_fields.append("current_phase")
            if current_agent:
                progress.current_agent = current_agent[:100]
                update_fields.append("current_agent")
            if current_task:
                progress.current_task = current_task[:255]
                update_fields.append("current_task")
            if isinstance(progress_percent, int) and progress_percent >= 0:
                progress.progress_percent = min(100, progress_percent)
                update_fields.append("progress_percent")
            if (
                isinstance(inner_round_number, int)
                and inner_round_number >= 1
                and inner_round_number != progress.current_inner_round
            ):
                progress.current_inner_round = inner_round_number
                update_fields.append("current_inner_round")
                # Mirror onto ExecutionRound so REST consumers that
                # only fetch the round (not the nested progress) still
                # see the latest round.
                if er.current_inner_round != inner_round_number:
                    er.current_inner_round = inner_round_number
                    er.save(update_fields=["current_inner_round"])
            progress.save(update_fields=update_fields)
    except Exception:
        logger.exception(
            "[execution_progress] failed to save phase=%s for round %s",
            phase, execution_round_id,
        )


