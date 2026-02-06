# -*- coding: utf-8 -*-
"""Celery tasks for project execution."""
import logging
import traceback
from celery import shared_task

from backend.celery import app

logger = logging.getLogger(__name__)


def _publish_progress(execution_round, phase: str, message: str, progress_percent: int = 0):
    """Helper to publish progress events via Redis.

    Args:
        execution_round: ExecutionRound instance
        phase: Current execution phase
        message: Progress message
        progress_percent: Progress percentage (0-100)
    """
    from observability.pubsub import publish_execution_progress

    tenant_id = str(execution_round.tenant.id) if execution_round.tenant else ''
    if not tenant_id:
        return

    # Query real-time stats directly from UsageRecord table
    # (ExecutionRound stats only update on agent_completed, but we need live data)
    total_tokens = 0
    total_cost_usd = 0.0
    total_llm_calls = 0
    try:
        from observability.models import UsageRecord
        from django.db.models import Sum, Count

        project_id = str(execution_round.project_id)
        stats = UsageRecord.objects.filter(project_id=project_id).aggregate(
            total_tokens=Sum('total_tokens'),
            total_cost=Sum('cost_usd'),
            total_calls=Count('id'),
        )
        total_tokens = stats['total_tokens'] or 0
        total_cost_usd = float(stats['total_cost'] or 0)
        total_llm_calls = stats['total_calls'] or 0
    except Exception as e:
        logger.debug(f"[_publish_progress] Failed to query UsageRecord: {e}")

    publish_execution_progress(
        execution_round_id=str(execution_round.id),
        tenant_id=tenant_id,
        status=execution_round.status,
        phase=phase,
        progress_percent=progress_percent,
        message=message,
        # Usage statistics (directly passed for frontend display)
        total_tokens=total_tokens,
        total_cost_usd=total_cost_usd,
        total_llm_calls=total_llm_calls,
    )


def _publish_status_change(execution_round, status: str, message: str = '', extra_data: dict = None):
    """Helper to publish status change events via Redis.

    Args:
        execution_round: ExecutionRound instance
        status: New status
        message: Status message
        extra_data: Additional data to include
    """
    from observability.pubsub import publish_event

    tenant_id = str(execution_round.tenant.id) if execution_round.tenant else ''
    if not tenant_id:
        return

    event_type = f"execution_{status}"
    data = {
        'execution_round_id': str(execution_round.id),
        'project_id': execution_round.project_id,
        'status': status,
        'message': message,
        'round_number': execution_round.round_number,
    }

    if extra_data:
        data.update(extra_data)

    publish_event(
        tenant_id=tenant_id,
        event_type=event_type,
        data=data,
        project_id=str(execution_round.project_id) if execution_round.project_id else None,
        execution_round_id=str(execution_round.id),
    )


def _load_agent_mcp_clients(agent_id: str) -> list:
    """Load MCP clients from Agent's profile_json.mcp_configs.

    Args:
        agent_id: The agent ID (e.g., "metaso_frontend_abc123").

    Returns:
        List of initialized MCP clients, or empty list if none configured.
    """
    from api.models import Agent
    from asgiref.sync import async_to_sync

    # Find agent by runtime_agent_id or agent_no
    agent = None
    try:
        # Try runtime_agent_id first
        agent = Agent.objects.filter(runtime_agent_id=agent_id).first()
        if not agent:
            # Try agent_no
            agent = Agent.objects.filter(agent_no=agent_id).first()
        if not agent:
            # Try matching partial ID in agent_no
            agent = Agent.objects.filter(agent_no__icontains=agent_id.split('_')[-1]).first()
    except Exception as e:
        logger.warning(f"[_load_agent_mcp_clients] Failed to find agent {agent_id}: {e}")
        return []

    if not agent:
        logger.debug(f"[_load_agent_mcp_clients] Agent {agent_id} not found in database")
        return []

    # Get MCP configs from profile_json
    profile = agent.profile_json or {}
    mcp_configs = profile.get('mcp_configs', [])

    if not mcp_configs:
        logger.debug(f"[_load_agent_mcp_clients] No MCP configs for agent {agent_id}")
        return []

    # Initialize MCP clients
    clients = []
    try:
        from agentscope.mcp import StdIOStatefulClient

        for config in mcp_configs:
            name = config.get('name', 'unknown')
            command = config.get('command', '')
            args = config.get('args', [])

            if not command:
                logger.warning(f"[_load_agent_mcp_clients] Skipping MCP {name}: no command")
                continue

            try:
                client = StdIOStatefulClient(
                    name=name,
                    command=command,
                    args=args,
                )
                # Connect synchronously
                async_to_sync(client.connect)()
                clients.append(client)
                logger.info(f"[_load_agent_mcp_clients] Connected MCP: {name}")
            except Exception as e:
                logger.warning(f"[_load_agent_mcp_clients] Failed to connect MCP {name}: {e}")

    except ImportError:
        logger.warning("[_load_agent_mcp_clients] agentscope.mcp not available")

    return clients


def _save_claude_code_usage(result, execution_round, checkpoint, tool_call):
    """Save ClaudeCode token usage to UsageRecord table.

    Extracts usage metadata from ToolResponse and creates a UsageRecord
    for ClaudeCode's token consumption (separate from Agent LLM calls).

    Args:
        result: ToolResponse from tool execution
        execution_round: ExecutionRound instance
        checkpoint: ExecutionCheckpoint instance
        tool_call: The tool call dict
    """
    try:
        # Check if result has metadata with claude_code_usage
        if not hasattr(result, 'metadata') or not result.metadata:
            return

        usage = result.metadata.get('claude_code_usage')
        if not usage:
            return

        input_tokens = usage.get('input_tokens', 0)
        output_tokens = usage.get('output_tokens', 0)
        total_cost_usd = usage.get('total_cost_usd', 0)

        if input_tokens == 0 and output_tokens == 0:
            return

        # Fallback: calculate cost if not provided
        # ClaudeCode uses MiniMax M2.1: $0.0003/1K input, $0.0012/1K output
        if total_cost_usd == 0 and (input_tokens > 0 or output_tokens > 0):
            total_cost_usd = (
                input_tokens * 0.0003 / 1000 + output_tokens * 0.0012 / 1000
            )

        from django.utils import timezone
        from observability.models import UsageRecord

        # Create UsageRecord for ClaudeCode usage
        usage_record = UsageRecord.objects.create(
            tenant=execution_round.tenant,
            project=execution_round.project,
            timestamp=timezone.now(),
            agentscope_project_id=str(execution_round.project_id),
            agentscope_agent_id=f"claude_code_{checkpoint.agent_id}",
            agent_name=f"ClaudeCode ({checkpoint.agent_id})",
            model_name="minimax-m2.1",  # ClaudeCode uses MiniMax M2.1
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
            cost_usd=total_cost_usd,
            duration_ms=0,  # Duration not available from ClaudeCode
            span_id=tool_call.get('id', ''),
        )

        # Deduct from wallet
        if total_cost_usd > 0:
            try:
                from decimal import Decimal
                from tenants.wallet import deduct_for_usage
                deduct_for_usage(
                    tenant=execution_round.tenant,
                    cost_usd=Decimal(str(total_cost_usd)),
                    usage_record=usage_record,
                    execution_round=execution_round,
                    description=f"ClaudeCode: {input_tokens + output_tokens} tokens",
                )
            except Exception as e:
                logger.warning(f"[_save_claude_code_usage] Wallet deduction failed: {e}")

        logger.info(
            f"[_save_claude_code_usage] Saved ClaudeCode usage: "
            f"input={input_tokens}, output={output_tokens}, cost=${total_cost_usd:.6f}"
        )

    except Exception as e:
        logger.warning(f"[_save_claude_code_usage] Failed to save usage: {e}")


def _collect_project_assets(project) -> list[dict]:
    """Collect all uploaded files from project's conversations.

    Retrieves files that users have uploaded in chat messages,
    which can be used as reference materials for agents.

    Args:
        project: Django Project instance

    Returns:
        List of dicts with 'url', 'filename', and 'file_id' keys
    """
    from api.models import MessageAttachment, File
    from api.services.s3_upload import get_file_url

    assets = []
    seen_file_ids = set()

    try:
        # Get all conversations for this project
        conversations = project.conversations.all()

        for conversation in conversations:
            # Get all messages with attachments
            messages = conversation.messages.prefetch_related(
                'attachments__file'
            ).all()

            for message in messages:
                for attachment in message.attachments.all():
                    file_obj = attachment.file
                    if not file_obj or file_obj.id in seen_file_ids:
                        continue

                    seen_file_ids.add(file_obj.id)

                    # Get download URL (file.url contains S3 key or CloudFront URL)
                    file_url = file_obj.url
                    if not file_url:
                        continue

                    # If url is an S3 key (not full URL), generate presigned URL
                    if not file_url.startswith('http'):
                        file_url = get_file_url(file_url)

                    if file_url:
                        assets.append({
                            'url': file_url,
                            'filename': file_obj.name,
                            'file_id': file_obj.id,
                        })

        logger.info(
            f"[_collect_project_assets] Collected {len(assets)} assets "
            f"from {len(seen_file_ids)} unique files for project {project.id}"
        )

    except Exception as e:
        logger.warning(f"[_collect_project_assets] Failed to collect assets: {e}")

    return assets


def _download_assets_to_ecs(workspace, assets: list[dict]) -> bool:
    """Download collected assets to ECS container's assets directory.

    Args:
        workspace: AWSRuntimeWorkspace instance
        assets: List of asset dicts with 'url' and 'filename'

    Returns:
        True if all downloads succeeded
    """
    from asgiref.sync import async_to_sync

    if not assets:
        logger.info("[_download_assets_to_ecs] No assets to download")
        return True

    try:
        result = async_to_sync(workspace.download_assets_from_s3)(assets)

        if result['success']:
            logger.info(
                f"[_download_assets_to_ecs] Downloaded {len(result['downloaded'])} assets"
            )
        else:
            logger.warning(
                f"[_download_assets_to_ecs] Some downloads failed: {result['errors']}"
            )

        return result['success']

    except Exception as e:
        logger.error(f"[_download_assets_to_ecs] Failed to download assets: {e}")
        return False


def _save_design_state_to_ecs(workspace, project) -> str | None:
    """Save design state JSON to ECS container as a readable reference file.

    Writes the design session's current_state (pages, elements with
    coordinates, colors, text, etc.) as JSON to /workspace/assets/ so
    that Claude Code can read and reference the design when implementing
    frontend code.

    Args:
        workspace: AWSRuntimeWorkspace instance.
        project: Django Project instance.

    Returns:
        Filename if saved successfully, None otherwise.
    """
    import json
    import base64
    from asgiref.sync import async_to_sync

    try:
        main_conv = project.main_conversation
        if not main_conv:
            return None

        design_session = getattr(main_conv, 'design_session', None)
        if not design_session or design_session.status != 'completed':
            return None

        state = design_session.current_state
        if not state:
            return None

        filename = f'design_state_{design_session.id}.json'
        json_content = json.dumps(state, ensure_ascii=False, indent=2)

        # Base64 encode to avoid shell escaping issues with JSON content
        encoded = base64.b64encode(json_content.encode('utf-8')).decode('ascii')

        async_to_sync(workspace.exec)(
            f'echo "{encoded}" | base64 -d > /workspace/assets/{filename}'
        )

        logger.info(
            f"[_save_design_state_to_ecs] Saved design state: {filename} "
            f"({len(json_content)} bytes, "
            f"{len(state.get('pages', []))} pages, "
            f"{len(state.get('elements', {}))} elements)"
        )
        return filename

    except Exception as e:
        logger.warning(f"[_save_design_state_to_ecs] Failed: {e}")
        return None


def _collect_project_mcp_configs(project) -> dict:
    """Collect MCP configurations from all Agents in a project.

    Iterates through project's TeamMembers and collects MCP configs
    from each Agent's profile_json.mcp_configs field.

    Args:
        project: Django Project instance

    Returns:
        Dict in Claude Code format: {"mcpServers": {...}}
    """
    from api.models import TeamMember

    mcp_servers = {}

    try:
        # Get all TeamMembers with their Agents
        team_members = TeamMember.objects.filter(
            project=project
        ).select_related('agent').prefetch_related('agent')

        for tm in team_members:
            if not tm.agent:
                continue

            # Get MCP configs from Agent's profile_json
            profile = tm.agent.profile_json or {}
            agent_mcp_configs = profile.get('mcp_configs', [])

            for config in agent_mcp_configs:
                name = config.get('name', '')
                if not name:
                    continue

                # Skip if already collected (dedup by name)
                if name in mcp_servers:
                    continue

                # Build Claude Code MCP server config based on transport type
                transport = config.get('transport', 'stdio')

                if transport == 'websocket' or config.get('url'):
                    # WebSocket MCP server
                    url = config.get('url', '')
                    if url:
                        server_config = {
                            'transport': 'websocket',
                            'url': url,
                        }
                        mcp_servers[name] = server_config
                        logger.debug(
                            f"[_collect_project_mcp_configs] Added WebSocket MCP: {name} "
                            f"(from agent {tm.agent.name})"
                        )
                elif config.get('command'):
                    # Stdio MCP server
                    server_config = {
                        'command': config.get('command', ''),
                        'args': config.get('args', []),
                    }
                    if config.get('env'):
                        server_config['env'] = config.get('env')
                    mcp_servers[name] = server_config
                    logger.debug(
                        f"[_collect_project_mcp_configs] Added Stdio MCP: {name} "
                        f"(from agent {tm.agent.name})"
                    )

        logger.info(
            f"[_collect_project_mcp_configs] Collected {len(mcp_servers)} MCP servers "
            f"for project {project.id}"
        )

    except Exception as e:
        logger.warning(f"[_collect_project_mcp_configs] Failed to collect MCP configs: {e}")

    return {"mcpServers": mcp_servers} if mcp_servers else {}


def _install_mcp_to_ecs_container(workspace, mcp_config: dict) -> bool:
    """Install MCP configuration to ECS container for Claude Code.

    Creates the Claude Code settings file with MCP server configurations
    so that Claude Code running in the container can use the MCP tools.

    Args:
        workspace: AWSRuntimeWorkspace instance (must be attached)
        mcp_config: MCP config dict in Claude Code format {"mcpServers": {...}}

    Returns:
        bool: True if installation succeeded
    """
    import json

    if not mcp_config.get('mcpServers'):
        logger.info("[_install_mcp_to_ecs_container] No MCP servers to install")
        return True

    try:
        # Claude Code reads MCP config from ~/.claude/settings.local.json
        # We create this file in the container
        config_json = json.dumps(mcp_config, indent=2)

        # Escape single quotes and special characters for shell
        escaped_json = config_json.replace("'", "'\\''")

        # Create the .claude directory and write settings
        commands = [
            "mkdir -p /home/node/.claude",
            f"cat > /home/node/.claude/settings.local.json << 'MCPEOF'\n{config_json}\nMCPEOF",
            "chown -R node:node /home/node/.claude",
        ]

        for cmd in commands:
            result = workspace.execute_command(cmd, timeout=30)
            if not result.get('success'):
                logger.warning(
                    f"[_install_mcp_to_ecs_container] Command failed: {cmd[:50]}... "
                    f"error={result.get('error', 'unknown')}"
                )
                # Continue anyway - the file might still be created

        # Verify the config was written
        verify_result = workspace.execute_command(
            "cat /home/node/.claude/settings.local.json 2>/dev/null | head -5",
            timeout=10,
        )

        if verify_result.get('success') and 'mcpServers' in verify_result.get('output', ''):
            mcp_count = len(mcp_config.get('mcpServers', {}))
            logger.info(
                f"[_install_mcp_to_ecs_container] Successfully installed {mcp_count} MCP servers "
                f"to /home/node/.claude/settings.local.json"
            )
            return True
        else:
            logger.warning(
                f"[_install_mcp_to_ecs_container] Config file verification failed: "
                f"{verify_result.get('output', '')[:100]}"
            )
            return False

    except Exception as e:
        logger.error(f"[_install_mcp_to_ecs_container] Installation failed: {e}")
        return False


async def _consume_tool_generator(toolkit, tool_call):
    """Consume an async generator from toolkit.call_tool_function.

    toolkit.call_tool_function is decorated with @trace_toolkit, which wraps it
    as an async function returning AsyncGenerator[ToolResponse, None].
    We need to:
    1. await the coroutine to get the async generator
    2. async for to iterate through the generator

    Args:
        toolkit: The Toolkit instance
        tool_call: Tool call dict with {id, name, input}

    Returns:
        The final ToolResponse after consuming all chunks
    """
    result = None
    # First await the coroutine to get the async generator
    tool_gen = await toolkit.call_tool_function(tool_call)
    # Then iterate through the async generator
    async for chunk in tool_gen:
        result = chunk  # Keep the last chunk (accumulated result)
    return result


def _serialize_tool_result(result):
    """Serialize a tool result to a JSON-serializable dict.

    Converts ToolResponse and its content blocks to plain dicts.
    Handles async_generator and other non-serializable types.

    Args:
        result: ToolResponse or dict from tool execution

    Returns:
        A JSON-serializable dict
    """
    from dataclasses import is_dataclass
    import inspect

    if result is None:
        return None

    # If already a dict, return as-is
    if isinstance(result, dict):
        return result

    # Handle async_generator - this should not happen if _consume_tool_generator is used
    if inspect.isasyncgen(result):
        logger.warning("[_serialize_tool_result] Received async_generator - should use _consume_tool_generator")
        return {'error': 'async_generator not supported', 'type': 'async_generator'}

    # If it's a dataclass (ToolResponse, TextBlock, etc.)
    if is_dataclass(result):
        try:
            # Manual conversion to handle nested objects
            result_dict = {}

            # Handle ToolResponse specifically
            if hasattr(result, 'content'):
                content_list = []
                for block in result.content:
                    if is_dataclass(block):
                        block_dict = {}
                        for field_name in block.__dataclass_fields__:
                            value = getattr(block, field_name)
                            # Skip non-serializable values
                            if inspect.isasyncgen(value) or callable(value):
                                continue
                            block_dict[field_name] = value
                        content_list.append(block_dict)
                    elif isinstance(block, dict):
                        content_list.append(block)
                    else:
                        content_list.append({'text': str(block)})
                result_dict['content'] = content_list

            if hasattr(result, 'metadata') and result.metadata:
                result_dict['metadata'] = result.metadata

            if hasattr(result, 'stream'):
                result_dict['stream'] = result.stream

            if hasattr(result, 'is_last'):
                result_dict['is_last'] = result.is_last

            if hasattr(result, 'is_interrupted'):
                result_dict['is_interrupted'] = result.is_interrupted

            return result_dict
        except Exception as e:
            logger.warning(f"[_serialize_tool_result] Dataclass conversion failed: {e}")

    # Try to convert to string as fallback
    try:
        return {'text': str(result)}
    except Exception:
        return {'error': 'Unable to serialize tool result'}


def _build_acceptance_prompt(execution_round) -> str:
    """构建验收 prompt，让 Claude Code 在容器中执行全面验收。

    Args:
        execution_round: ExecutionRound 实例

    Returns:
        验收 prompt 字符串
    """
    requirement = execution_round.requirement_text or "项目需求未指定"

    return f"""你是一个严格的项目验收专家。请对当前工作区的项目进行全面验收测试。

## 用户需求
{requirement}

## 验收步骤

请按以下步骤执行验收，**每一步都必须严格对照用户需求**：

### 1. 文件检查
- 列出工作区中的所有文件（使用 ls -la 或 find 命令）
- 检查关键文件是否存在（index.html, package.json, main.py, app.py 等）
- 检查文件是否非空

### 2. 依赖和构建（如适用）
- 如果有 package.json: 检查是否能运行 `npm install`（如果 node_modules 不存在）
- 如果有 requirements.txt: 检查是否能运行 `pip install -r requirements.txt`
- 如果有构建脚本: 尝试运行构建命令

### 3. 语法检查
- HTML: 检查基本结构是否完整（有 html, head, body 标签）
- JavaScript: 使用 `node --check <file>` 检查语法
- Python: 使用 `python -m py_compile <file>` 检查语法
- CSS: 检查是否有明显语法错误

### 4. 需求匹配度验证（最重要的步骤）
这是验收的核心步骤，权重最高。请逐条检查：
- **逐一对照用户需求**：将用户需求拆解为具体功能点，逐条检查代码是否实现
- **关键词匹配**：在代码中搜索用户需求的关键词（如产品名称、功能名称等），确认代码确实在实现该需求
- **数据真实性**：如果需求涉及数据展示，检查数据是否合理（不应是明显的虚构数据、TODO 占位符或与需求无关的内容）
- **功能完整性**：检查是否所有核心功能都已实现，而非仅有框架代码
- **主题一致性**：确认代码实现的功能与用户需求的主题一致，没有做成完全不同的产品

### 5. 功能验证
- 检查代码是否实现了用户需求的核心功能
- 对于 Web 项目：检查 HTML 结构、JS 逻辑、样式
- 对于后端项目：检查 API 路由、数据处理逻辑
- 如果可以启动服务，尝试启动并验证基本功能

## 输出要求

验收完成后，请输出：

1. **验收报告**（人类可读的总结）

2. **JSON 结果**（必须包含，用于系统解析）：
```json
{{
  "passed": true或false,
  "score": 0.0到1.0之间的数字,
  "summary": "一句话总结验收结果",
  "checks": [
    {{"name": "文件检查", "passed": true或false, "output": "检查详情"}},
    {{"name": "语法检查", "passed": true或false, "output": "检查详情"}},
    {{"name": "需求匹配度", "passed": true或false, "output": "逐条需求对照结果"}},
    {{"name": "功能验证", "passed": true或false, "output": "检查详情"}}
  ]
}}
```

**评分标准（严格执行）**:
- 1.0: 完全满足需求，所有功能点都已实现，无错误
- 0.8-0.9: 实现了大部分核心功能，有小问题但不影响主要使用
- 0.6-0.7: 实现了部分功能，但有明显缺失或问题
- 0.3-0.5: 仅有框架代码，核心功能缺失严重
- 0.0-0.2: 代码与用户需求完全不匹配，或做成了完全不同的产品

**关键规则**:
- 如果代码实现的产品与用户需求描述的产品**主题不一致**（例如用户要求做"央企验证系统"但代码做了"待办事项应用"），score 必须 <= 0.2，passed 必须为 false
- 如果数据明显是虚构的占位数据（如使用"测试公司A"、"宇宙科技集团"等假数据），需求匹配度应扣分
- 文件存在且语法正确**不等于**满足需求，必须验证实际功能

请开始验收。
"""


def _parse_acceptance_result(result_data: dict) -> dict:
    """从 Claude Code 输出中解析验收结果。

    Args:
        result_data: 工具执行结果（序列化后的 ToolResponse）

    Returns:
        验收结果字典: {passed, score, summary, checks}
    """
    import re
    import json

    # 获取输出文本
    text = ""
    if isinstance(result_data, dict) and 'content' in result_data:
        for block in result_data['content']:
            if isinstance(block, dict) and 'text' in block:
                text += block['text']
    elif isinstance(result_data, str):
        text = result_data
    else:
        text = str(result_data)

    # 尝试提取 JSON 块（多种模式）
    json_patterns = [
        r'```json\s*(\{.*?\})\s*```',
        r'```\s*(\{[^`]*"passed"[^`]*\})\s*```',
        r'(\{[^{}]*"passed"\s*:\s*(?:true|false)[^{}]*\})',
    ]

    for pattern in json_patterns:
        matches = re.findall(pattern, text, re.DOTALL | re.IGNORECASE)
        for match in matches:
            try:
                result = json.loads(match)
                if 'passed' in result:
                    return {
                        'passed': bool(result.get('passed', False)),
                        'score': float(result.get('score', 0.0)),
                        'summary': str(result.get('summary', '')),
                        'checks': result.get('checks', []),
                    }
            except json.JSONDecodeError:
                continue

    # 回退：从文本推断
    text_lower = text.lower()
    passed = any(x in text_lower for x in [
        '"passed": true',
        '"passed":true',
        '验收通过',
        '全部通过',
        '验收结论: 通过',
        '验收结论：通过',
    ])

    # 尝试从文本中提取分数
    score = 1.0 if passed else 0.0
    score_match = re.search(r'"score"\s*:\s*([\d.]+)', text)
    if score_match:
        try:
            score = float(score_match.group(1))
        except ValueError:
            pass

    return {
        'passed': passed,
        'score': score,
        'summary': text[:500] if len(text) > 500 else text,
        'checks': [],
    }


@shared_task(bind=True, max_retries=0, time_limit=3600, soft_time_limit=3500)
def execute_project_task(self, execution_round_id: str):
    """Execute a project in the background.

    This task:
    1. Loads the ExecutionRound from database
    2. Initializes WebhookExporter for progress reporting
    3. Calls run_cli_for_api() to execute the project
    4. Updates execution status on completion/failure
    5. Publishes real-time progress events via Redis SSE

    Args:
        execution_round_id: UUID of the ExecutionRound to execute
    """
    from django.conf import settings
    from execution.models import ExecutionRound, ExecutionProgress

    logger.info(f"Starting execution for round {execution_round_id}")

    # Load execution round
    # Handle both UUID formats (with and without hyphens) due to char(32) column
    # Note: Cannot use select_related('tenant') due to UUID format mismatch in JOIN
    try:
        execution_round = ExecutionRound.objects.select_related(
            'project'
        ).get(id=execution_round_id)
    except ExecutionRound.DoesNotExist:
        # Try without hyphens (for char(32) column compatibility)
        execution_round_id_clean = execution_round_id.replace('-', '')
        try:
            execution_round = ExecutionRound.objects.select_related(
                'project'
            ).get(id=execution_round_id_clean)
        except ExecutionRound.DoesNotExist:
            logger.error(f"ExecutionRound {execution_round_id} not found")
            return {'error': 'ExecutionRound not found'}

    # Mark as running
    execution_round.start()

    # Publish started event
    _publish_status_change(execution_round, 'started', 'Execution started')

    # Update progress
    try:
        progress = execution_round.progress
    except ExecutionProgress.DoesNotExist:
        progress = ExecutionProgress.objects.create(execution_round=execution_round)

    progress.update_phase('initializing', '', 'Setting up execution environment')
    _publish_progress(execution_round, 'initializing', 'Setting up execution environment', 5)

    try:
        # Get tenant API key for webhook
        api_key = execution_round.tenant.api_key if execution_round.tenant else None
        backend_url = getattr(settings, 'INTERNAL_API_URL', 'http://localhost:8000')

        # Get execution options
        options = execution_round.options or {}

        # Update progress: starting execution
        progress.update_phase('executing', '', 'Starting project execution')
        _publish_progress(execution_round, 'executing', 'Starting project execution', 10)

        # Import and run the API execution function
        from execution.runner import run_execution_for_api

        result = run_execution_for_api(
            execution_round_id=str(execution_round.id),
            project_id=str(execution_round.project.id),
            requirement=execution_round.requirement_text,
            tenant_id=str(execution_round.tenant_id) if execution_round.tenant_id else None,
            api_key=api_key,
            backend_url=backend_url,
            max_rounds=options.get('max_rounds', 3),
            use_parallel=options.get('parallel', True),
            use_pr_mode=options.get('pr_mode', True),
            skip_validation=options.get('skip_validation', False),
            use_edit_mode=options.get('edit_mode', False),
        )

        # Update execution round with results
        execution_round.total_tokens = result.get('total_tokens', 0)
        execution_round.total_cost_usd = result.get('total_cost', 0)
        execution_round.total_llm_calls = result.get('total_llm_calls', 0)

        # Check acceptance result to determine final status
        # HiveCoreRunner sets 'accepted' field based on AcceptanceAgent validation
        accepted = result.get('accepted', False)
        if accepted:
            # 保存 acceptance_map（需在 complete() 之前设置，因为 complete() 只更新特定字段）
            if result.get('acceptance_result'):
                execution_round.acceptance_map = result['acceptance_result']
                execution_round.save(update_fields=['acceptance_map', 'updated_at'])
            execution_round.complete(summary=result.get('summary', ''))
            final_status = 'completed'
            status_message = 'Execution completed successfully'
        else:
            # Keep the status as set by HiveCoreRunner (which should be 'failed')
            # but ensure we have the correct state
            execution_round.status = 'completed'  # Task finished, but acceptance failed
            execution_round.summary = result.get('summary', 'Acceptance validation did not pass')
            # 保存 acceptance_map
            if result.get('acceptance_result'):
                execution_round.acceptance_map = result['acceptance_result']
            execution_round.save()
            final_status = 'completed'  # Task completed, even if not accepted
            status_message = 'Execution completed (acceptance not passed)'

        # Update progress to completed
        progress.update_phase('completed', '', '')
        progress.update_progress(100)

        # Publish completed event
        _publish_status_change(
            execution_round,
            final_status,
            status_message,
            extra_data={
                'summary': result.get('summary', ''),
                'total_tokens': result.get('total_tokens', 0),
                'total_cost_usd': result.get('total_cost', 0),
                'accepted': accepted,
            }
        )

        # Trigger preview decision after execution completes
        # This will analyze artifacts and decide whether to start a preview service
        try:
            from execution.preview_tasks import preview_decision_task
            preview_decision_task.delay(execution_round_id)
            logger.info(f"[Preview] Triggered preview decision for round {execution_round_id}")
        except Exception as preview_error:
            logger.warning(f"[Preview] Failed to trigger preview decision: {preview_error}")
            # Don't fail the execution if preview decision fails

        logger.info(f"Execution completed for round {execution_round_id}, accepted={accepted}")
        return {
            'status': final_status,
            'execution_round_id': execution_round_id,
            'summary': result.get('summary', ''),
        }

    except Exception as e:
        error_msg = f"{type(e).__name__}: {str(e)}\n{traceback.format_exc()}"
        logger.error(f"Execution failed for round {execution_round_id}: {error_msg}")

        execution_round.fail(error_msg)
        progress.update_phase('failed', '', str(e))

        # Publish failed event
        _publish_status_change(
            execution_round,
            'failed',
            f'Execution failed: {str(e)}',
            extra_data={'error': str(e)}
        )

        return {
            'status': 'failed',
            'execution_round_id': execution_round_id,
            'error': str(e),
        }


@shared_task
def cleanup_old_executions(days: int = 30):
    """Clean up old execution data.

    Args:
        days: Number of days to keep execution data
    """
    from django.utils import timezone
    from datetime import timedelta
    from execution.models import ExecutionRound, ExecutionLog, ExecutionArtifact

    cutoff = timezone.now() - timedelta(days=days)

    # Delete old logs (keep artifacts longer)
    old_logs = ExecutionLog.objects.filter(timestamp__lt=cutoff)
    log_count = old_logs.count()
    old_logs.delete()

    logger.info(f"Cleaned up {log_count} old execution logs")
    return {'deleted_logs': log_count}


@shared_task
def migrate_artifacts_to_s3(batch_size: int = 100):
    """Migrate large artifacts from database to S3.

    Scans for artifacts with content in database that exceed
    the S3 threshold and migrates them to S3.

    Args:
        batch_size: Maximum number of artifacts to migrate per run
    """
    from execution.models import ExecutionArtifact
    from execution.storage import migrate_artifact_to_s3, S3_THRESHOLD_BYTES

    # Find artifacts that should be in S3 but aren't
    large_artifacts = ExecutionArtifact.objects.filter(
        s3_key='',  # Not in S3
        size_bytes__gt=S3_THRESHOLD_BYTES,  # Large enough for S3
    ).exclude(
        content=''  # Has content in DB
    )[:batch_size]

    migrated = 0
    failed = 0

    for artifact in large_artifacts:
        try:
            if migrate_artifact_to_s3(artifact):
                migrated += 1
            else:
                failed += 1
        except Exception as e:
            logger.error(f"Failed to migrate artifact {artifact.id}: {e}")
            failed += 1

    logger.info(f"S3 migration: {migrated} migrated, {failed} failed")
    return {'migrated': migrated, 'failed': failed}


@shared_task
def cleanup_orphan_s3_artifacts(dry_run: bool = True):
    """Clean up S3 artifacts that no longer have database records.

    Args:
        dry_run: If True, only report what would be deleted
    """
    from django.conf import settings
    from execution.models import ExecutionArtifact
    from execution.storage import _get_s3_client, _get_bucket_name, _is_s3_enabled

    if not _is_s3_enabled():
        return {'status': 'skipped', 'reason': 'S3 not enabled'}

    try:
        client = _get_s3_client()
        bucket = _get_bucket_name()

        # List all artifact S3 keys in database
        db_keys = set(
            ExecutionArtifact.objects.exclude(s3_key='').values_list('s3_key', flat=True)
        )

        # List all S3 objects under artifacts/ prefix
        s3_keys = set()
        paginator = client.get_paginator('list_objects_v2')
        for page in paginator.paginate(Bucket=bucket, Prefix='artifacts/'):
            for obj in page.get('Contents', []):
                s3_keys.add(obj['Key'])

        # Find orphans (in S3 but not in DB)
        orphans = s3_keys - db_keys

        if dry_run:
            logger.info(f"Dry run: Found {len(orphans)} orphan S3 objects")
            return {
                'status': 'dry_run',
                'orphan_count': len(orphans),
                'orphan_keys': list(orphans)[:100],  # Limit to first 100
            }

        # Delete orphans
        deleted = 0
        for key in orphans:
            try:
                client.delete_object(Bucket=bucket, Key=key)
                deleted += 1
            except Exception as e:
                logger.error(f"Failed to delete orphan {key}: {e}")

        logger.info(f"Cleaned up {deleted} orphan S3 objects")
        return {'status': 'completed', 'deleted': deleted}

    except Exception as e:
        logger.error(f"Failed to cleanup orphan S3 artifacts: {e}")
        return {'status': 'error', 'error': str(e)}


@shared_task
def sync_artifact_from_workspace(
    execution_round_id: str,
    file_path: str,
    content: str,
    artifact_type: str = 'code',
    language: str = '',
    agent_id: int | None = None,
):
    """Sync a single artifact from execution workspace to storage.

    Called by the execution runner to save generated artifacts.

    Args:
        execution_round_id: UUID of the execution round
        file_path: Relative file path
        content: File content
        artifact_type: Type of artifact (code, config, document, etc.)
        language: Programming language if code
        agent_id: ID of agent that generated this artifact
    """
    import os
    from execution.models import ExecutionRound, ExecutionArtifact
    from execution.storage import store_artifact_content

    try:
        execution_round = ExecutionRound.objects.get(id=execution_round_id)
    except ExecutionRound.DoesNotExist:
        logger.error(f"ExecutionRound {execution_round_id} not found")
        return {'error': 'ExecutionRound not found'}

    # Determine content type
    ext = os.path.splitext(file_path)[1].lower()
    content_type_map = {
        '.py': 'text/x-python',
        '.js': 'text/javascript',
        '.ts': 'text/typescript',
        '.tsx': 'text/typescript-jsx',
        '.jsx': 'text/javascript-jsx',
        '.json': 'application/json',
        '.yaml': 'text/yaml',
        '.yml': 'text/yaml',
        '.md': 'text/markdown',
        '.html': 'text/html',
        '.css': 'text/css',
        '.sql': 'text/x-sql',
    }
    content_type = content_type_map.get(ext, 'text/plain')

    # Store content to S3 with multi-tenant hierarchy
    content_for_db, content_hash, size_bytes, s3_key = store_artifact_content(
        execution_round_id=execution_round_id,
        file_path=file_path,
        content=content,
        content_type=content_type,
        tenant_id=str(execution_round.tenant_id) if execution_round.tenant_id else None,
        project_id=execution_round.project_id,
    )

    # Create or update artifact record
    artifact, created = ExecutionArtifact.objects.update_or_create(
        execution_round=execution_round,
        file_path=file_path,
        defaults={
            'tenant': execution_round.tenant,
            'artifact_type': artifact_type,
            'file_name': os.path.basename(file_path),
            'language': language,
            'content': content_for_db,
            'content_hash': content_hash,
            'size_bytes': size_bytes,
            's3_key': s3_key,
            'generated_by_agent_id': agent_id,
        }
    )

    logger.info(
        f"Artifact {'created' if created else 'updated'}: {file_path} "
        f"({size_bytes} bytes, storage: {'S3' if s3_key else 'DB'})"
    )

    return {
        'artifact_id': str(artifact.id),
        'file_path': file_path,
        'size_bytes': size_bytes,
        'storage': 's3' if s3_key else 'database',
    }


@shared_task
def cleanup_stale_ecs_tasks(
    max_age_hours: int = 24,
    cluster_name: str = 'hivecore-cluster',
    task_family: str = 'hivecore-sandbox',
    dry_run: bool = False,
):
    """Clean up stale ECS sandbox tasks that have been running too long.

    This task scans for ECS tasks that:
    - Belong to the hivecore-sandbox task family
    - Have been running longer than max_age_hours
    - Are likely orphaned due to execution crashes or timeouts

    Args:
        max_age_hours: Maximum age in hours before a task is considered stale.
                       Default is 24 hours.
        cluster_name: ECS cluster name. Default is 'hivecore-cluster'.
        task_family: Task definition family to filter. Default is 'hivecore-sandbox'.
        dry_run: If True, only report what would be stopped without actually stopping.

    Returns:
        dict: Summary of cleanup results.
    """
    from datetime import datetime, timezone as dt_timezone

    try:
        import boto3
    except ImportError:
        logger.warning("boto3 not installed, skipping ECS cleanup")
        return {'status': 'skipped', 'reason': 'boto3 not installed'}

    try:
        ecs_client = boto3.client('ecs', region_name='ap-northeast-1')

        # List all running tasks in the cluster
        running_tasks = []
        paginator = ecs_client.get_paginator('list_tasks')
        for page in paginator.paginate(cluster=cluster_name, desiredStatus='RUNNING'):
            running_tasks.extend(page.get('taskArns', []))

        if not running_tasks:
            logger.info("No running ECS tasks found")
            return {'status': 'completed', 'stopped': 0, 'checked': 0}

        # Describe tasks to get details
        # ECS describe_tasks supports max 100 tasks per call
        stale_tasks = []
        checked = 0
        now = datetime.now(dt_timezone.utc)

        for i in range(0, len(running_tasks), 100):
            batch = running_tasks[i:i+100]
            response = ecs_client.describe_tasks(cluster=cluster_name, tasks=batch)

            for task in response.get('tasks', []):
                checked += 1
                task_def_arn = task.get('taskDefinitionArn', '')

                # Only process sandbox tasks
                if task_family not in task_def_arn:
                    continue

                # Check task age
                started_at = task.get('startedAt')
                if not started_at:
                    continue

                age_hours = (now - started_at).total_seconds() / 3600

                if age_hours > max_age_hours:
                    task_id = task['taskArn'].split('/')[-1]
                    stale_tasks.append({
                        'task_arn': task['taskArn'],
                        'task_id': task_id,
                        'task_def': task_def_arn.split('/')[-1],
                        'age_hours': round(age_hours, 2),
                        'started_at': started_at.isoformat(),
                    })

        if not stale_tasks:
            logger.info(f"No stale sandbox tasks found (checked {checked} tasks)")
            return {'status': 'completed', 'stopped': 0, 'checked': checked}

        logger.info(f"Found {len(stale_tasks)} stale sandbox tasks")

        if dry_run:
            logger.info(f"Dry run: Would stop {len(stale_tasks)} tasks")
            return {
                'status': 'dry_run',
                'would_stop': len(stale_tasks),
                'checked': checked,
                'stale_tasks': stale_tasks,
            }

        # Stop stale tasks
        stopped = 0
        failed = 0
        for task_info in stale_tasks:
            try:
                ecs_client.stop_task(
                    cluster=cluster_name,
                    task=task_info['task_id'],
                    reason=f"Cleanup: task running for {task_info['age_hours']} hours (max {max_age_hours}h)",
                )
                stopped += 1
                logger.info(
                    f"Stopped stale task {task_info['task_id']} "
                    f"(running for {task_info['age_hours']}h)"
                )
            except Exception as e:
                failed += 1
                logger.error(f"Failed to stop task {task_info['task_id']}: {e}")

        logger.info(f"ECS cleanup completed: stopped {stopped}, failed {failed}")
        return {
            'status': 'completed',
            'stopped': stopped,
            'failed': failed,
            'checked': checked,
        }

    except Exception as e:
        logger.error(f"ECS cleanup failed: {e}")
        return {'status': 'error', 'error': str(e)}


# ============================================================================
# Per-Tool-Call Architecture: New Celery Tasks
# ============================================================================
# These tasks implement the suspend-resume mechanism for Worker efficiency.
# Key design:
#   - Worker is released BEFORE slow ClaudeCode tool execution
#   - Worker is reclaimed AFTER tool completion via callback
#   - ECS container stays running for the entire project execution
# ============================================================================


def sync_filetree_incremental(execution_round, workspace, agent_name: str = '', tool_name: str = ''):
    """Incrementally sync filetree after each toolkit execution.

    This is a SYNC function that internally calls async methods via async_to_sync.
    This avoids Django ORM "async context" errors when called from Celery tasks.

    Uses direct S3 upload from ECS container to avoid ECS exec truncation issues.

    Args:
        execution_round: ExecutionRound instance
        workspace: AWSRuntimeWorkspace instance
        agent_name: Name of the agent that triggered this sync
        tool_name: Name of the tool that was executed
    """
    from asgiref.sync import async_to_sync
    from django.conf import settings
    from django.utils import timezone
    from execution.models import ExecutionArtifact
    from observability.pubsub import publish_filetree_updated
    import os

    tenant_id = str(execution_round.tenant.id) if execution_round.tenant else ''
    project_id = execution_round.project_id

    try:
        # List files in workspace (with limit to avoid overwhelming)
        files = async_to_sync(workspace.list_files_async)(max_files=100)

        # Get existing artifacts for comparison
        existing_paths = set(
            ExecutionArtifact.objects.filter(execution_round=execution_round)
            .values_list('file_path', flat=True)
        )

        # Find new/modified files
        new_files = [f for f in files if f not in existing_paths]

        # Upload new files directly to S3 from container (avoids ECS exec truncation)
        if new_files:
            # Build S3 prefix
            s3_bucket = getattr(settings, 'AWS_STORAGE_BUCKET_NAME', 'hivecore-media')
            if tenant_id and project_id:
                s3_prefix = f"tenants/{tenant_id}/projects/{project_id}/executions/{execution_round.id}"
            elif tenant_id:
                s3_prefix = f"tenants/{tenant_id}/executions/{execution_round.id}"
            else:
                s3_prefix = f"artifacts/{execution_round.id}"

            # Try direct S3 upload first (more reliable)
            uploaded = {}
            if hasattr(workspace, 'sync_files_to_s3_async'):
                uploaded = async_to_sync(workspace.sync_files_to_s3_async)(
                    files=new_files[:20],
                    s3_bucket=s3_bucket,
                    s3_prefix=s3_prefix,
                    max_files=20,
                )

            # For files that were uploaded to S3, create artifact records
            for path, s3_key in uploaded.items():
                ExecutionArtifact.objects.update_or_create(
                    execution_round=execution_round,
                    file_path=path,
                    defaults={
                        'tenant': execution_round.tenant,
                        'artifact_type': 'code',
                        'file_name': os.path.basename(path),
                        'content': '',  # Content is in S3
                        's3_key': s3_key,
                        'size_bytes': 0,  # Will be updated later
                        'updated_at': timezone.now(),
                    }
                )

            # Fallback: for files not uploaded to S3, use read_files_async
            failed_files = [f for f in new_files[:20] if f not in uploaded]
            if failed_files:
                contents = async_to_sync(workspace.read_files_async)(failed_files, max_files=20)
                for path, content in contents.items():
                    ExecutionArtifact.objects.update_or_create(
                        execution_round=execution_round,
                        file_path=path,
                        defaults={
                            'tenant': execution_round.tenant,
                            'artifact_type': 'code',
                            'file_name': os.path.basename(path),
                            'content': content[:100000] if content else '',
                            'size_bytes': len(content) if content else 0,
                            'updated_at': timezone.now(),
                        }
                    )

            logger.info(
                f"[sync_filetree] Uploaded {len(uploaded)} to S3, "
                f"read {len(failed_files)} via exec for round {execution_round.id}"
            )

        # Publish SSE event to notify frontend
        if tenant_id:
            publish_filetree_updated(
                execution_round_id=str(execution_round.id),
                tenant_id=tenant_id,
                files_count=len(files),
                new_files=new_files[:20],  # Limit list size
                agent_name=agent_name,
                tool_name=tool_name,
            )

        logger.info(
            f"[sync_filetree] Synced {len(new_files)} new files for round {execution_round.id}"
        )

    except Exception as e:
        logger.warning(f"[sync_filetree] Failed to sync filetree: {e}")


# ============================================================================
# Async Tool Execution (Container Task Agent Mode)
# ============================================================================

@shared_task(bind=True, max_retries=3, default_retry_delay=5)
def execute_tool_task_async(
    self,
    execution_round_id: str,
    checkpoint_id: str,
    tool_call: dict,
    is_acceptance: bool = False,
):
    """异步执行工具任务 - 提交到容器队列后立即返回。

    Per-Tool-Call 架构 V2 (异步模式):
    - Worker 只负责提交任务到 Redis 队列
    - 容器内的 Task Agent 执行实际工作
    - 完成后通过 HTTP 回调触发下一步
    - Worker 立即释放，不阻塞

    Args:
        execution_round_id: UUID of the ExecutionRound
        checkpoint_id: UUID of the ExecutionCheckpoint
        tool_call: Tool call dict with {id, name, input}
        is_acceptance: If True, this is an acceptance validation task
    """
    import json
    import uuid
    import redis
    from django.conf import settings
    from execution.models import ExecutionRound, ExecutionCheckpoint

    logger.info(
        f"[execute_tool_task_async] Starting async tool submission for "
        f"checkpoint {checkpoint_id}, tool {tool_call.get('name')}"
    )

    try:
        execution_round = ExecutionRound.objects.select_related(
            'project', 'tenant'
        ).get(id=execution_round_id)
    except ExecutionRound.DoesNotExist:
        logger.error(f"[execute_tool_task_async] ExecutionRound {execution_round_id} not found")
        return {'status': 'error', 'error': 'ExecutionRound not found'}

    try:
        checkpoint = ExecutionCheckpoint.objects.get(id=checkpoint_id)
    except ExecutionCheckpoint.DoesNotExist:
        logger.error(f"[execute_tool_task_async] ExecutionCheckpoint {checkpoint_id} not found")
        return {'status': 'error', 'error': 'ExecutionCheckpoint not found'}

    # 获取项目 ID 和 ECS 上下文
    project_id = str(execution_round.project_id) if execution_round.project_id else 'default'
    ecs_context = execution_round.ecs_context or {}

    if not ecs_context.get('task_arn'):
        logger.error(f"[execute_tool_task_async] No ECS container for round {execution_round_id}")
        return {'status': 'error', 'error': 'ECS container not running'}

    # 获取 agent_id
    agent_id = checkpoint.agent_id

    # 构建 worktree_dir（如果启用了并行执行）
    # 验收任务使用 delivery 目录（包含所有 agent 合并后的代码）
    # STRICT MODE: 并行执行必须成功创建 worktree，否则报错
    parallel_enabled = ecs_context.get('parallel_execution', False)

    if is_acceptance:
        # 验收任务：使用 /workspace/delivery 目录（包含所有 agent 合并后的代码）
        worktree_dir = "/workspace/delivery"
        logger.info(
            f"[execute_tool_task_async] Acceptance task, "
            f"using delivery directory: {worktree_dir}"
        )
    elif parallel_enabled and agent_id:
        worktree_dir = f"/workspace/working/{agent_id}"
        logger.info(
            f"[execute_tool_task_async] Parallel mode enabled (STRICT), "
            f"creating worktree: {worktree_dir}"
        )

        # 创建 agent worktree（必须成功）
        try:
            from src.agentscope.scripts._aws_runtime import AWSRuntimeWorkspace
            from asgiref.sync import async_to_sync

            workspace = AWSRuntimeWorkspace(
                execution_id=f"exec-{execution_round_id[:8]}",
                tenant_id=str(execution_round.tenant_id) if execution_round.tenant_id else 'default',
                project_id=str(execution_round.project_id),
                cluster_name=ecs_context.get('cluster', 'hivecore-cluster'),
                task_definition="hivecore-sandbox",
                region=ecs_context.get('region', 'ap-northeast-1'),
            )
            # Attach to existing container
            attach_success = async_to_sync(workspace.attach)(ecs_context.get('task_arn'))
            if not attach_success:
                error_msg = f"Failed to attach to ECS container for worktree creation (agent: {agent_id})"
                logger.error(f"[execute_tool_task_async] {error_msg}")
                return {'status': 'error', 'error': error_msg}

            # Create worktree for this agent (REQUIRED)
            worktree_success = async_to_sync(workspace.create_agent_worktree)(agent_id)
            if not worktree_success:
                error_msg = (
                    f"Failed to create worktree for agent {agent_id}. "
                    f"Multi-agent isolation requires successful worktree creation."
                )
                logger.error(f"[execute_tool_task_async] {error_msg}")
                return {'status': 'error', 'error': error_msg}

            logger.info(f"[execute_tool_task_async] Successfully created worktree for {agent_id}")

        except Exception as e:
            error_msg = f"Worktree creation failed with exception for agent {agent_id}: {e}"
            logger.error(f"[execute_tool_task_async] {error_msg}")
            return {'status': 'error', 'error': error_msg}
    else:
        worktree_dir = None  # 使用默认 /workspace（单 agent 模式）
        logger.info(f"[execute_tool_task_async] Single agent mode, using default /workspace")

    # 生成唯一任务 ID
    task_id = str(uuid.uuid4())

    # 构建回调 URL
    backend_url = getattr(settings, 'BACKEND_URL', 'https://mainapi.yisuitec.com')
    callback_url = f"{backend_url}/api/v1/execution/tool-callback/"

    # 构建任务请求
    task_request = {
        'task_id': task_id,
        'checkpoint_id': str(checkpoint_id),
        'execution_round_id': str(execution_round_id),
        'tool_call': tool_call,
        'callback_url': callback_url,
        'timeout': 3600,  # 1 小时
        'is_acceptance': is_acceptance,
        'worktree_dir': worktree_dir,
        'agent_id': agent_id,
    }

    # 发送到 Redis 队列（使用 task_arn_suffix 确保路由到正确的 ECS 容器）
    try:
        redis_url = getattr(settings, 'CELERY_BROKER_URL', 'redis://localhost:6379/0')
        redis_client = redis.from_url(redis_url)

        # 从 ecs_context 获取 task_arn 并提取后缀
        task_arn = ecs_context.get('task_arn', '')
        # task_arn 格式: arn:aws:ecs:ap-northeast-1:123456789:task/hivecore-cluster/abc123def456
        task_arn_suffix = task_arn.split('/')[-1] if task_arn else ''
        queue_name = f"claudecode:tasks:{project_id}:{task_arn_suffix}" if task_arn_suffix else f"claudecode:tasks:{project_id}"

        redis_client.lpush(queue_name, json.dumps(task_request))
        logger.info(
            f"[execute_tool_task_async] Task {task_id} submitted to queue {queue_name}"
        )
    except Exception as e:
        logger.error(f"[execute_tool_task_async] Failed to submit task to Redis: {e}")
        # 回退到同步模式
        logger.info("[execute_tool_task_async] Falling back to sync mode")
        return execute_tool_task.apply(
            args=[execution_round_id, checkpoint_id, tool_call, is_acceptance]
        ).get()

    # 发布 SSE 事件（工具开始执行）
    try:
        from observability.pubsub import publish_tool_event
        from execution.hivecore_runner import get_node_agent_name

        task_graph_state = execution_round.task_graph_state
        display_name = get_node_agent_name(task_graph_state, checkpoint.node_id) if task_graph_state else checkpoint.agent_id
        display_name = display_name or checkpoint.agent_id

        publish_tool_event(
            execution_round_id=execution_round_id,
            tenant_id=str(execution_round.tenant_id) if execution_round.tenant_id else None,
            tool_name=tool_call.get('name', 'claude_code_edit'),
            agent_id=checkpoint.agent_id,
            agent_name=display_name,
            tool_input=tool_call.get('input', {}),
            tool_output='Task submitted to container, waiting for execution...',
            success=True,
            duration_ms=0,
            event_subtype='tool_call',
        )
    except Exception as e:
        logger.warning(f"[execute_tool_task_async] Failed to publish SSE event: {e}")

    # 立即返回，Worker 释放
    return {
        'status': 'submitted',
        'task_id': task_id,
        'queue': f"claudecode:tasks:{project_id}",
        'mode': 'async',
    }


# ============================================================================
# Sync Tool Execution (Legacy execute-command Mode)
# ============================================================================

@shared_task(bind=True, max_retries=2, time_limit=7200, soft_time_limit=7100)
def execute_tool_task(
    self,
    execution_round_id: str,
    checkpoint_id: str,
    tool_call: dict,
    is_acceptance: bool = False,
):
    """Execute a single tool call (e.g., claude_code_edit).

    Per-Tool-Call 架构关键任务:
    - 工具执行可能需要 1-60 分钟（ClaudeCode 复杂任务）
    - 不使用严格的时间限制，而是依赖 ClaudeCode 自身的 max_turns 限制
    - time_limit=7200 是极端情况保护（2小时）
    - Worker 只用于工具执行，Agent 推理在单独的任务中

    After completion, it syncs filetree and triggers Agent resume if all tools done.
    For acceptance tasks, triggers acceptance_completion_task instead.

    Args:
        execution_round_id: UUID of the ExecutionRound
        checkpoint_id: UUID of the ExecutionCheckpoint
        tool_call: Tool call dict with {id, name, input}
        is_acceptance: If True, this is an acceptance validation task
    """
    import asyncio
    from asgiref.sync import async_to_sync
    from execution.models import ExecutionRound, ExecutionCheckpoint

    logger.info(
        f"[execute_tool_task] Starting tool {tool_call.get('name')} "
        f"for checkpoint {checkpoint_id}"
    )

    try:
        execution_round = ExecutionRound.objects.select_related(
            'project', 'tenant'
        ).get(id=execution_round_id)
    except ExecutionRound.DoesNotExist:
        logger.error(f"ExecutionRound {execution_round_id} not found")
        return {'status': 'error', 'error': 'ExecutionRound not found'}

    try:
        checkpoint = ExecutionCheckpoint.objects.get(id=checkpoint_id)
    except ExecutionCheckpoint.DoesNotExist:
        logger.error(f"ExecutionCheckpoint {checkpoint_id} not found")
        return {'status': 'error', 'error': 'ExecutionCheckpoint not found'}

    # Check if ECS context is available
    if not execution_round.ecs_context:
        logger.error(f"No ECS context for round {execution_round_id}")
        return {'status': 'error', 'error': 'No ECS context'}

    try:
        # Import and attach to ECS workspace
        from src.agentscope.scripts._aws_runtime import AWSRuntimeWorkspace

        task_arn = execution_round.ecs_context.get('task_arn')
        workspace_path = execution_round.ecs_context.get('workspace', '/workspace')
        cluster = execution_round.ecs_context.get('cluster', 'hivecore-cluster')
        region = execution_round.ecs_context.get('region', 'ap-northeast-1')

        # Create workspace instance and attach to existing ECS task
        workspace = AWSRuntimeWorkspace(
            execution_id=f"exec-{execution_round_id[:8]}",
            tenant_id=str(execution_round.tenant_id) if execution_round.tenant_id else f"tenant-{execution_round.project_id}",
            project_id=str(execution_round.project_id) if execution_round.project_id else None,
            cluster_name=cluster,
            region=region,
        )
        async_to_sync(workspace.attach)(task_arn)

        # Set ECS context for toolkit (must use keyword arguments)
        from agentscope.scripts._claude_code import set_ecs_context, set_sse_context
        set_ecs_context(
            task_arn=task_arn,
            cluster=cluster,
            region=region,
            container_name='sandbox',
            workspace=workspace_path,
        )
        # ⭐ 设置 SSE context（每个 task 都需要，因为可能在不同的 worker 进程中）
        set_sse_context(
            execution_round_id=execution_round_id,
            tenant_id=str(execution_round.tenant_id) if execution_round.tenant_id else None,
        )
        logger.info(f"[execute_tool_task] SSE context set: execution_round_id={execution_round_id}")

        # ⭐ 从 Agent 的 profile_json 加载 MCP 配置
        mcp_clients = []
        try:
            mcp_clients = _load_agent_mcp_clients(checkpoint.agent_id)
            if mcp_clients:
                logger.info(f"[execute_tool_task] Loaded {len(mcp_clients)} MCP clients for agent {checkpoint.agent_id}")
        except Exception as e:
            logger.warning(f"[execute_tool_task] Failed to load MCP clients: {e}")

        # Execute the tool
        from agentscope.scripts.hive_toolkit import HiveToolkitManager
        toolkit_manager = HiveToolkitManager(mcp_clients=mcp_clients if mcp_clients else None)
        toolkit = toolkit_manager.build_toolkit()

        # ⭐ 记录工具执行开始时间
        import time
        tool_start_time = time.time()
        tool_name = tool_call.get('name', 'unknown')
        tool_input = tool_call.get('input', {})

        # Run tool execution - use _consume_tool_generator to properly handle async generator
        result = async_to_sync(_consume_tool_generator)(toolkit, tool_call)

        # ⭐ 计算执行时长并发布工具事件到 SSE 和 TimelineEvent
        tool_duration_ms = (time.time() - tool_start_time) * 1000
        try:
            from observability.pubsub import publish_tool_event
            from execution.hivecore_runner import get_node_agent_name
            # 获取工具输出的文本表示
            tool_output = str(result)[:500] if result else ''
            # 获取 agent 友好名称（用于前端显示）
            task_graph_state = execution_round.task_graph_state
            display_name = get_node_agent_name(task_graph_state, checkpoint.node_id) if task_graph_state else checkpoint.agent_id
            display_name = display_name or checkpoint.agent_id
            publish_tool_event(
                execution_round_id=execution_round_id,
                tenant_id=str(execution_round.tenant_id) if execution_round.tenant_id else None,
                tool_name=tool_name,
                agent_id=checkpoint.agent_id,
                agent_name=display_name,
                tool_input=tool_input,
                tool_output=tool_output,
                success=True,
                duration_ms=tool_duration_ms,
                event_subtype='tool_call',
            )
            logger.info(f"[execute_tool_task] Published tool_call event: {tool_name} ({tool_duration_ms:.0f}ms)")
        except Exception as e:
            logger.warning(f"[execute_tool_task] Failed to publish tool event: {e}")

        # ⭐ 提取并保存 ClaudeCode 的 token 统计
        _save_claude_code_usage(result, execution_round, checkpoint, tool_call)

        # Sync filetree after tool execution (now a sync function)
        sync_filetree_incremental(
            execution_round,
            workspace,
            agent_name=checkpoint.agent_id,
            tool_name=tool_call.get('name', 'unknown'),
        )

        # Update checkpoint with tool result (serialize to ensure JSON compatibility)
        serialized_result = _serialize_tool_result(result)
        checkpoint.add_tool_result(tool_call['id'], serialized_result)

        # Check if all tools are completed
        if checkpoint.all_tools_completed():
            if is_acceptance:
                # Acceptance task - trigger completion handler
                logger.info(
                    f"[execute_tool_task] Acceptance tool completed for checkpoint {checkpoint_id}, "
                    f"triggering acceptance_completion_task"
                )
                acceptance_completion_task.delay(
                    execution_round_id,
                    checkpoint_id,
                )
            else:
                # Normal agent - trigger resume
                logger.info(
                    f"[execute_tool_task] All tools completed for checkpoint {checkpoint_id}, "
                    f"triggering Agent resume"
                )
                agent_reasoning_task.delay(
                    execution_round_id,
                    checkpoint.agent_id,
                    checkpoint.node_id,
                    checkpoint_id,
                )

        return {
            'status': 'completed',
            'tool_call_id': tool_call['id'],
            'result_preview': str(result)[:200],
            'is_acceptance': is_acceptance,
        }

    except Exception as e:
        error_msg = f"{type(e).__name__}: {str(e)}"
        logger.error(f"[execute_tool_task] Failed: {error_msg}")

        # ⭐ 发布失败的工具事件
        try:
            from observability.pubsub import publish_tool_event
            from execution.hivecore_runner import get_node_agent_name
            tool_name = tool_call.get('name', 'unknown')
            tool_input = tool_call.get('input', {})
            # 获取 agent 友好名称（用于前端显示）
            display_name = checkpoint.agent_id if checkpoint else ''
            if checkpoint and execution_round.task_graph_state:
                display_name = get_node_agent_name(execution_round.task_graph_state, checkpoint.node_id) or display_name
            publish_tool_event(
                execution_round_id=execution_round_id,
                tenant_id=str(execution_round.tenant_id) if execution_round.tenant_id else None,
                tool_name=tool_name,
                agent_id=checkpoint.agent_id if checkpoint else '',
                agent_name=display_name,
                tool_input=tool_input,
                tool_output=error_msg,
                success=False,
                duration_ms=0,
                event_subtype='tool_call',
            )
        except Exception as publish_err:
            logger.warning(f"[execute_tool_task] Failed to publish error event: {publish_err}")

        # Mark checkpoint as failed and trigger error handling
        checkpoint.tool_results[tool_call['id']] = {'error': error_msg}
        checkpoint.save()

        return {'status': 'error', 'error': error_msg}


@shared_task(bind=True, max_retries=20, time_limit=180, soft_time_limit=170)
def agent_reasoning_task(
    self,
    execution_round_id: str,
    agent_id: str,
    node_id: str,
    checkpoint_id: str | None = None,
):
    """Execute Agent single-step reasoning (Per-Tool-Call 架构).

    关键变化:
    - time_limit 降低到 180 秒（每步只做一次 LLM 推理）
    - 如果 LLM 返回工具调用，挂起并调度 execute_tool_task
    - 工具完成后会再次调度此任务恢复推理
    - 使用轮次限制（max_iterations）而非时间限制

    Args:
        execution_round_id: UUID of the ExecutionRound
        agent_id: Agent identifier
        node_id: Node ID in TaskGraph
        checkpoint_id: Optional checkpoint ID for resume
    """
    from asgiref.sync import async_to_sync
    from execution.models import ExecutionRound, ExecutionCheckpoint
    from execution.stepped_executor import SteppedReActExecutor, StepStatus

    logger.info(
        f"[agent_reasoning_task] Agent {agent_id} "
        f"{'resuming from checkpoint' if checkpoint_id else 'starting fresh'}"
    )

    try:
        execution_round = ExecutionRound.objects.select_related(
            'project', 'tenant'
        ).get(id=execution_round_id)
    except ExecutionRound.DoesNotExist:
        logger.error(f"ExecutionRound {execution_round_id} not found")
        return {'status': 'error', 'error': 'ExecutionRound not found'}

    # Check if ECS context is available
    if not execution_round.ecs_context:
        logger.error(f"No ECS context for round {execution_round_id}")
        return {'status': 'error', 'error': 'No ECS context'}

    try:
        # Import and attach to ECS workspace
        from src.agentscope.scripts._aws_runtime import AWSRuntimeWorkspace

        task_arn = execution_round.ecs_context.get('task_arn')
        workspace_path = execution_round.ecs_context.get('workspace', '/workspace')
        cluster = execution_round.ecs_context.get('cluster', 'hivecore-cluster')
        region = execution_round.ecs_context.get('region', 'ap-northeast-1')

        # Create workspace instance and attach to existing ECS task
        workspace = AWSRuntimeWorkspace(
            execution_id=f"exec-{execution_round_id[:8]}",
            tenant_id=str(execution_round.tenant_id) if execution_round.tenant_id else f"tenant-{execution_round.project_id}",
            project_id=str(execution_round.project_id) if execution_round.project_id else None,
            cluster_name=cluster,
            region=region,
        )
        async_to_sync(workspace.attach)(task_arn)

        # Set ECS context (must use keyword arguments for correct parameter mapping)
        from agentscope.scripts._claude_code import set_ecs_context, set_sse_context
        set_ecs_context(
            task_arn=task_arn,
            cluster=cluster,
            region=region,
            container_name='sandbox',
            workspace=workspace_path,
        )
        # ⭐ 设置 SSE context（每个 task 都需要，因为可能在不同的 worker 进程中）
        set_sse_context(
            execution_round_id=execution_round_id,
            tenant_id=str(execution_round.tenant_id) if execution_round.tenant_id else None,
        )
        logger.info(f"[agent_reasoning_task] SSE context set: execution_round_id={execution_round_id}")

        # ⭐ 设置 tracing 和 WebhookExporter（每个 task 都需要，因为可能在不同的 worker 进程中）
        try:
            from agentscope import _config
            _config.trace_enabled = True
            _config.current_project_id = str(execution_round.project_id)

            # 配置 WebhookExporter
            from agentscope.observability import ObservabilityHub, WebhookExporter
            from django.conf import settings

            backend_url = getattr(settings, 'INTERNAL_API_URL', 'http://localhost:8000')
            api_key = execution_round.tenant.api_key if execution_round.tenant else None

            exporter = WebhookExporter(
                api_url=f"{backend_url}/api/v1/observability",
                api_key=api_key,
                timeout=10.0,
                async_mode=True,
            )
            hub = ObservabilityHub()
            hub.set_webhook(exporter)

            logger.info(
                f"[agent_reasoning_task] Tracing + WebhookExporter enabled: project_id={_config.current_project_id}"
            )
        except Exception as e:
            logger.warning(f"[agent_reasoning_task] Failed to enable tracing: {e}")

        # Load or create Agent
        from execution.hivecore_runner import create_agent_for_task

        # Get task_graph_state from execution_round
        task_graph_state = execution_round.task_graph_state
        if not task_graph_state:
            raise ValueError(f"No task_graph_state found for round {execution_round_id}")

        # Get execution options for max_iterations
        options = execution_round.options or {}
        max_iterations = options.get('max_iterations', 20)

        # ============ 三阶段架构: 获取收集的信息和 Agent 专业背景 ============
        # 1. 获取信息收集阶段的结果
        gathered_information = execution_round.gathered_information

        # 2. 获取 Agent 的专业背景 (从数据库 Agent profile 加载)
        # 重要: 不使用 profile_json.system_prompt，因为该字段可能来自旧项目
        # 的上下文（跨项目复用 Agent 时会导致上下文污染）。
        # 改为使用 TeamMember.role（项目特定）和项目需求作为上下文。
        agent_context = None
        try:
            from api.models import Agent as DBAgent, TeamMember
            # 通过 agent_id 查找数据库中的 Agent
            db_agent = DBAgent.objects.filter(
                agent_no=agent_id
            ).first() or DBAgent.objects.filter(
                runtime_agent_id=agent_id
            ).first()

            if db_agent:
                # 优先使用 TeamMember.role（项目特定），而非 agent 的全局属性
                team_member = TeamMember.objects.filter(
                    agent=db_agent,
                    project=execution_round.project,
                ).first()
                role = team_member.role if team_member else db_agent.name

                agent_context = {
                    'role': role,
                    'expertise': db_agent.duty or '',
                    # 不注入旧的 system_prompt，避免跨项目上下文污染
                    'system_prompt': '',
                    # 注入项目级需求，确保 Agent 知道当前项目是什么
                    'project_requirement': execution_round.requirement_text or '',
                }
                logger.info(
                    f"[agent_reasoning_task] Loaded agent context for {agent_id}: "
                    f"role={role}, project_req={bool(execution_round.requirement_text)}"
                )
        except Exception as e:
            logger.warning(f"[agent_reasoning_task] Failed to load agent context: {e}")

        # 3. 获取设计原型上下文（如果项目有已完成的设计稿）
        design_context = None
        try:
            main_conv = execution_round.project.main_conversation
            if main_conv:
                ds = getattr(main_conv, 'design_session', None)
                if ds and ds.status == 'completed' and ds.current_state:
                    design_context = {
                        'session_id': str(ds.id),
                        'filename': f'design_state_{ds.id}.json',
                        'state_summary': ds.get_state_summary(),
                    }
                    logger.info(
                        f"[agent_reasoning_task] Design context loaded: session={ds.id}"
                    )
        except Exception as e:
            logger.warning(f"[agent_reasoning_task] Failed to load design context: {e}")

        agent = create_agent_for_task(
            agent_id=agent_id,
            node_id=node_id,
            task_graph_state=task_graph_state,
            workspace_dir=workspace_path,
            gathered_information=gathered_information,
            agent_context=agent_context,
            design_context=design_context,
        )

        # Create SteppedReActExecutor
        executor = SteppedReActExecutor(
            agent=agent,
            max_iterations=max_iterations,
            workspace_dir=workspace_path,
        )

        # Restore from checkpoint if resuming
        tool_results = None
        if checkpoint_id:
            checkpoint = ExecutionCheckpoint.objects.get(id=checkpoint_id)
            checkpoint.mark_resuming()

            # Restore executor state
            executor.restore_state(
                agent_state=checkpoint.agent_state or {},
                llm_messages=checkpoint.llm_messages or [],
                current_iteration=checkpoint.current_iteration or 0,
            )

            # Get tool results from checkpoint
            tool_results = checkpoint.tool_results or {}
            logger.info(
                f"[agent_reasoning_task] Restored from checkpoint: "
                f"iteration={checkpoint.current_iteration}, tool_results={len(tool_results)}"
            )
        else:
            checkpoint = None

        # Prepare initial message (only for first call)
        initial_msg = None
        if not checkpoint_id:
            from agentscope.message import Msg

            # Get node requirement
            node_requirement = None
            node_requirement_obj = None  # Keep the original object for SSE
            for node in task_graph_state.get('nodes', []):
                if node['node_id'] == node_id:
                    req = node.get('requirement', '')
                    # Handle both dict (new format) and string (legacy format)
                    if isinstance(req, dict):
                        node_requirement_obj = req
                        # Extract notes for task content, fallback to string repr
                        node_requirement = req.get('notes') or str(req)
                    else:
                        node_requirement = req
                        node_requirement_obj = req
                    break

            task_content = node_requirement or f"请执行你的任务: {agent_id}"
            initial_msg = Msg(
                name="user",
                content=f"{task_content}\n\n请立即调用 claude_code_edit 工具完成此任务。",
                role="user",
            )

        logger.info(f"[agent_reasoning_task] Agent {agent_id} executing step...")

        # 发布 agent_started 事件（仅在首次执行时）
        if not checkpoint_id:
            try:
                from observability.pubsub import publish_agent_event
                from execution.hivecore_runner import get_node_agent_name
                tenant_id = str(execution_round.tenant.id) if execution_round.tenant else ''
                # Use requirement object (dict or string) for SSE event
                task_for_sse = node_requirement_obj if 'node_requirement_obj' in locals() else (
                    task_content if 'task_content' in locals() else f"执行任务: {agent_id}"
                )
                # 获取 agent 友好名称（用于前端显示）
                display_name = get_node_agent_name(task_graph_state, node_id) or agent_id
                logger.info(f"[agent_reasoning_task] Publishing agent_started event for {agent_id} (display: {display_name})")
                publish_agent_event(
                    execution_round_id=execution_round_id,
                    tenant_id=tenant_id,
                    event_type='agent_started',
                    agent_name=display_name,
                    task=task_for_sse,
                    current_requirement_id=node_id,  # node_id 就是 requirement_id
                )
                logger.info(f"[agent_reasoning_task] agent_started event published for {agent_id}")
            except Exception as pub_err:
                logger.warning(f"[agent_reasoning_task] Failed to publish agent_started: {pub_err}")

        # Execute single step
        step_result = async_to_sync(executor.step)(
            input_msg=initial_msg,
            tool_results=tool_results,
        )

        logger.info(
            f"[agent_reasoning_task] Step result: status={step_result.status.value}, "
            f"iteration={step_result.current_iteration}, tool_calls={len(step_result.tool_calls)}"
        )

        # 发布 Agent thinking 事件（LLM 推理响应）
        if step_result.response_text:
            try:
                from observability.pubsub import publish_thinking_event
                from execution.hivecore_runner import get_node_agent_name
                tenant_id = str(execution_round.tenant.id) if execution_round.tenant else ''
                display_name = get_node_agent_name(task_graph_state, node_id) or agent_id
                publish_thinking_event(
                    execution_round_id=execution_round_id,
                    tenant_id=tenant_id,
                    agent_name=display_name,
                    thinking_content=step_result.response_text,
                    agent_id=agent_id,
                    thinking_type='agent_thinking',
                )
                logger.info(f"[agent_reasoning_task] agent_thinking event published for {agent_id}")
            except Exception as think_err:
                logger.warning(f"[agent_reasoning_task] Failed to publish agent_thinking: {think_err}")

        # Handle step result
        if step_result.status == StepStatus.NEED_TOOL_EXECUTION:
            # 需要执行工具 - 保存 Checkpoint，调度工具任务，然后结束（释放 Worker）
            logger.info(
                f"[agent_reasoning_task] Suspending for tool execution: "
                f"{[tc.name for tc in step_result.tool_calls]}"
            )

            # Create or update checkpoint
            if not checkpoint:
                checkpoint = ExecutionCheckpoint.objects.create(
                    execution_round=execution_round,
                    tenant=execution_round.tenant,  # Required by TenantModelMixin
                    agent_id=agent_id,
                    node_id=node_id,
                    agent_state=step_result.agent_state,
                    llm_messages=step_result.llm_messages,
                    current_iteration=step_result.current_iteration,
                    pending_tool_calls=[tc.to_dict() for tc in step_result.tool_calls],
                    tool_results={},
                    status='suspended',
                )
            else:
                checkpoint.agent_state = step_result.agent_state
                checkpoint.llm_messages = step_result.llm_messages
                checkpoint.current_iteration = step_result.current_iteration
                checkpoint.pending_tool_calls = [tc.to_dict() for tc in step_result.tool_calls]
                checkpoint.tool_results = {}  # 清空，等待新结果
                checkpoint.status = 'suspended'
                checkpoint.save()

            # Schedule tool execution tasks (async mode - Worker releases immediately)
            for tool_call in step_result.tool_calls:
                logger.info(
                    f"[agent_reasoning_task] Scheduling execute_tool_task_async: {tool_call.name}"
                )
                execute_tool_task_async.delay(
                    execution_round_id,
                    str(checkpoint.id),
                    tool_call.to_dict(),
                )

            return {
                'status': 'suspended',
                'agent_id': agent_id,
                'node_id': node_id,
                'iteration': step_result.current_iteration,
                'tool_calls_count': len(step_result.tool_calls),
            }

        elif step_result.status in (StepStatus.COMPLETED, StepStatus.MAX_ITERATIONS):
            # Agent 完成或达到最大轮次
            logger.info(
                f"[agent_reasoning_task] Agent {agent_id} completed: "
                f"status={step_result.status.value}, iterations={step_result.current_iteration}"
            )

            if checkpoint:
                checkpoint.mark_completed()

            # Commit and merge agent changes to main (for worktree mode)
            parallel_enabled = execution_round.ecs_context.get('parallel_execution', False)
            if parallel_enabled:
                try:
                    # Step 1: Commit agent's changes
                    commit_success = async_to_sync(workspace.commit_agent_changes)(
                        agent_id,
                        f"Agent {agent_id} completed task"
                    )
                    if commit_success:
                        logger.info(f"[agent_reasoning_task] Committed changes for {agent_id}")
                    else:
                        logger.warning(f"[agent_reasoning_task] No changes to commit for {agent_id}")

                    # Step 2: Merge agent branch to main
                    merge_result = async_to_sync(workspace.merge_agent_to_main)(agent_id)
                    if merge_result.success:
                        logger.info(f"[agent_reasoning_task] Merged {agent_id} to main")
                    else:
                        logger.warning(
                            f"[agent_reasoning_task] Merge failed for {agent_id}: "
                            f"{merge_result.message}, conflicts: {merge_result.conflicts}"
                        )
                except Exception as merge_err:
                    logger.warning(f"[agent_reasoning_task] Commit/merge failed for {agent_id}: {merge_err}")

            # Sync filetree after agent completion
            try:
                sync_filetree_incremental(
                    execution_round,
                    workspace,
                    agent_name=agent_id,
                    tool_name='step',
                )
            except Exception as sync_err:
                logger.warning(f"[agent_reasoning_task] Filetree sync failed: {sync_err}")

            # 发布 agent_completed 事件
            try:
                from observability.pubsub import publish_agent_event
                from execution.hivecore_runner import get_node_agent_name
                tenant_id = str(execution_round.tenant.id) if execution_round.tenant else ''
                # 获取 agent 友好名称（用于前端显示）
                display_name = get_node_agent_name(task_graph_state, node_id) or agent_id
                logger.info(f"[agent_reasoning_task] Publishing agent_completed event for {agent_id} (display: {display_name})")
                publish_agent_event(
                    execution_round_id=execution_round_id,
                    tenant_id=tenant_id,
                    event_type='agent_completed',
                    agent_name=display_name,
                    output=step_result.response_text[:500] if step_result.response_text else '',
                    current_requirement_id=node_id,  # node_id 就是 requirement_id
                )
                logger.info(f"[agent_reasoning_task] agent_completed event published for {agent_id}")
            except Exception as pub_err:
                logger.warning(f"[agent_reasoning_task] Failed to publish agent_completed: {pub_err}")

            # 发布 progress 更新（包含最新的 token 统计）
            # 这样前端可以在每个 Agent 完成后获取最新的 usage 数据
            try:
                _publish_progress(
                    execution_round,
                    phase='agents_running',
                    message=f'{display_name} 完成',
                    progress_percent=execution_round.progress.progress_percent if hasattr(execution_round, 'progress') else 0,
                )
            except Exception as prog_err:
                logger.debug(f"[agent_reasoning_task] Failed to publish progress: {prog_err}")

            # Notify completion handler to trigger next agents or acceptance
            logger.info(f"[agent_reasoning_task] Triggering agent_completion_handler for node {node_id}")
            agent_completion_handler.delay(
                execution_round_id,
                agent_id,
                node_id,
            )

            return {
                'status': 'completed',
                'agent_id': agent_id,
                'node_id': node_id,
                'iterations': step_result.current_iteration,
                'result': step_result.response_text[:500] if step_result.response_text else 'No response',
            }

        else:
            # Error
            error_msg = step_result.error_message or 'Unknown error'
            logger.error(f"[agent_reasoning_task] Step failed: {error_msg}")

            # 发布 agent_error 事件
            try:
                from observability.pubsub import publish_agent_event
                from execution.hivecore_runner import get_node_agent_name
                tenant_id = str(execution_round.tenant.id) if execution_round.tenant else ''
                # 获取 agent 友好名称（用于前端显示）
                display_name = get_node_agent_name(task_graph_state, node_id) or agent_id
                logger.info(f"[agent_reasoning_task] Publishing agent_error event for {agent_id} (display: {display_name})")
                publish_agent_event(
                    execution_round_id=execution_round_id,
                    tenant_id=tenant_id,
                    event_type='agent_error',
                    agent_name=display_name,
                    error=error_msg,
                    current_requirement_id=node_id,  # node_id 就是 requirement_id
                )
                logger.info(f"[agent_reasoning_task] agent_error event published for {agent_id}")
            except Exception as pub_err:
                logger.warning(f"[agent_reasoning_task] Failed to publish agent_error: {pub_err}")

            if checkpoint:
                checkpoint.status = 'failed'
                checkpoint.save()

            return {
                'status': 'error',
                'agent_id': agent_id,
                'node_id': node_id,
                'error': error_msg,
            }

    except Exception as e:
        error_msg = f"{type(e).__name__}: {str(e)}"
        logger.error(f"[agent_reasoning_task] Failed: {error_msg}")
        import traceback
        logger.error(f"[agent_reasoning_task] Traceback: {traceback.format_exc()}")
        return {'status': 'error', 'error': error_msg}


@shared_task(bind=True, max_retries=0, time_limit=60, soft_time_limit=55)
def agent_completion_handler(
    self,
    execution_round_id: str,
    agent_id: str,
    node_id: str,
):
    """Handle Agent completion and trigger next steps.

    Called when an Agent completes (no more tool calls).
    Checks if there are dependent agents to trigger, or if all agents are done.

    Args:
        execution_round_id: UUID of the ExecutionRound
        agent_id: Agent identifier
        node_id: Node ID in TaskGraph
    """
    from execution.models import ExecutionRound
    from execution.hivecore_runner import (
        get_ready_nodes_from_state,
        get_node_agent_id,
        all_nodes_completed,
    )

    logger.info(
        f"[agent_completion_handler] Agent {agent_id} (node {node_id}) completed"
    )

    try:
        execution_round = ExecutionRound.objects.select_related(
            'project', 'tenant'
        ).get(id=execution_round_id)
    except ExecutionRound.DoesNotExist:
        logger.error(f"ExecutionRound {execution_round_id} not found")
        return {'status': 'error', 'error': 'ExecutionRound not found'}

    # Get current task graph state
    task_graph_state = execution_round.task_graph_state
    if not task_graph_state:
        logger.error(f"[agent_completion_handler] No task_graph_state for {execution_round_id}")
        return {'status': 'error', 'error': 'No task_graph_state'}

    # Mark current node as completed
    completed_nodes = task_graph_state.get('completed_nodes', [])
    if node_id not in completed_nodes:
        completed_nodes.append(node_id)
        task_graph_state['completed_nodes'] = completed_nodes
        execution_round.task_graph_state = task_graph_state
        execution_round.save(update_fields=['task_graph_state', 'updated_at'])

    logger.info(
        f"[agent_completion_handler] Completed nodes: {len(completed_nodes)}/{len(task_graph_state['nodes'])}"
    )

    # 动态计算进度百分比并更新 ExecutionProgress
    total_nodes = len(task_graph_state.get('nodes', []))
    completed_count = len(completed_nodes)
    progress_percent = int((completed_count / total_nodes * 100)) if total_nodes > 0 else 0

    try:
        if hasattr(execution_round, 'progress') and execution_round.progress:
            execution_round.progress.update_progress(
                percent=progress_percent,
                completed_tasks=completed_count,
                total_tasks=total_nodes,
            )
            logger.info(
                f"[agent_completion_handler] Updated progress: {progress_percent}% "
                f"({completed_count}/{total_nodes})"
            )
    except Exception as progress_err:
        logger.warning(f"[agent_completion_handler] Failed to update progress: {progress_err}")

    # 发布进度更新 SSE 事件
    try:
        tenant_id = str(execution_round.tenant.id) if execution_round.tenant else ''
        _publish_progress(
            execution_round,
            phase='agents_running',
            message=f'Agent {agent_id} completed ({completed_count}/{total_nodes})',
            progress_percent=progress_percent,
        )
        logger.info(f"[agent_completion_handler] Published progress update: {progress_percent}%")
    except Exception as pub_err:
        logger.warning(f"[agent_completion_handler] Failed to publish progress: {pub_err}")

    # 防止在 acceptance 阶段重复触发
    if execution_round.execution_phase in ('acceptance', 'finalizing', 'completed'):
        logger.info(
            f"[agent_completion_handler] Already in {execution_round.execution_phase} phase, "
            f"not triggering acceptance again"
        )
        return {
            'status': 'skipped',
            'reason': f'Already in {execution_round.execution_phase} phase',
            'completed_count': len(completed_nodes),
        }

    # Check if all agents are done
    if all_nodes_completed(task_graph_state):
        logger.info("[agent_completion_handler] All agents completed, triggering acceptance")
        acceptance_task.delay(execution_round_id)
        return {
            'status': 'all_completed',
            'completed_count': len(completed_nodes),
        }

    # Find newly ready nodes (dependencies satisfied)
    ready_nodes = get_ready_nodes_from_state(task_graph_state)
    # Filter out already completed nodes
    new_ready_nodes = [n for n in ready_nodes if n not in completed_nodes]

    triggered_count = 0
    for next_node_id in new_ready_nodes:
        next_agent_id = get_node_agent_id(task_graph_state, next_node_id)
        if next_agent_id:
            logger.info(
                f"[agent_completion_handler] Triggering next agent: "
                f"node={next_node_id}, agent={next_agent_id}"
            )
            agent_reasoning_task.delay(
                execution_round_id,
                next_agent_id,
                next_node_id,
            )
            triggered_count += 1

    return {
        'status': 'triggered_next',
        'completed_count': len(completed_nodes),
        'triggered_count': triggered_count,
    }


@shared_task(bind=True, max_retries=0, time_limit=60, soft_time_limit=55)
def acceptance_task(
    self,
    execution_round_id: str,
):
    """Run acceptance validation after all Agents complete (Per-Tool-Call 架构).

    Per-Tool-Call 改进版本:
    - 不在 Worker 中直接运行验收，而是调度 execute_tool_task
    - 验收在 ECS 容器中通过 Claude Code 执行
    - Worker 只创建 checkpoint 和调度任务，然后立即释放

    This task:
    1. Creates acceptance prompt using _build_acceptance_prompt
    2. Creates ExecutionCheckpoint for acceptance
    3. Schedules execute_tool_task with is_acceptance=True
    4. Returns immediately (releases Worker)

    Args:
        execution_round_id: UUID of the ExecutionRound
    """
    import uuid
    from execution.models import ExecutionRound, ExecutionCheckpoint

    logger.info(f"[acceptance_task] Starting acceptance for {execution_round_id}")

    try:
        execution_round = ExecutionRound.objects.select_related(
            'project', 'tenant'
        ).get(id=execution_round_id)
    except ExecutionRound.DoesNotExist:
        logger.error(f"ExecutionRound {execution_round_id} not found")
        return {'status': 'error', 'error': 'ExecutionRound not found'}

    # Check ECS context
    if not execution_round.ecs_context:
        logger.error(f"[acceptance_task] No ECS context for {execution_round_id}")
        finalize_execution_task.delay(
            execution_round_id,
            failed=True,
            error_message='No ECS context for acceptance validation',
        )
        return {'status': 'error', 'error': 'No ECS context'}

    # 快速路径：如果已经有 acceptance_map，说明验收已完成
    if execution_round.acceptance_map:
        logger.info(
            f"[acceptance_task] Acceptance already completed: "
            f"passed={execution_round.acceptance_map.get('passed')}, skipping"
        )
        return {
            'status': 'already_completed',
            'acceptance_map': execution_round.acceptance_map,
        }

    # Update phase
    execution_round.execution_phase = 'acceptance'
    execution_round.save(update_fields=['execution_phase', 'updated_at'])

    # 防止竞态条件：检查是否已存在 acceptance checkpoint
    existing_acceptance = ExecutionCheckpoint.objects.filter(
        execution_round=execution_round,
        agent_id='acceptance_agent',
        status__in=['suspended', 'resuming', 'running'],
    ).first()
    if existing_acceptance:
        logger.info(
            f"[acceptance_task] Acceptance checkpoint already exists: {existing_acceptance.id}, skipping"
        )
        return {
            'status': 'skipped',
            'reason': 'Acceptance checkpoint already exists',
            'checkpoint_id': str(existing_acceptance.id),
        }

    try:
        # Build acceptance prompt
        acceptance_prompt = _build_acceptance_prompt(execution_round)

        # Create tool call for claude_code_edit
        tool_call_id = f"acceptance_{uuid.uuid4().hex[:8]}"
        tool_call = {
            'id': tool_call_id,
            'name': 'claude_code_edit',
            'input': {
                'prompt': acceptance_prompt,
                # Note: claude_code_edit only accepts: prompt, workspace, api_key, timeout, agent_id
            },
        }

        # Create checkpoint for acceptance
        checkpoint = ExecutionCheckpoint.objects.create(
            execution_round=execution_round,
            tenant=execution_round.tenant,
            agent_id='acceptance_agent',
            node_id='acceptance_validation',
            agent_state={},
            llm_messages=[],
            current_iteration=0,
            pending_tool_calls=[tool_call],
            tool_results={},
            status='suspended',
        )

        logger.info(
            f"[acceptance_task] Created checkpoint {checkpoint.id}, "
            f"scheduling execute_tool_task_async with is_acceptance=True"
        )

        # Schedule tool execution (async mode - Worker releases immediately)
        execute_tool_task_async.delay(
            execution_round_id,
            str(checkpoint.id),
            tool_call,
            is_acceptance=True,
        )

        return {
            'status': 'scheduled',
            'checkpoint_id': str(checkpoint.id),
            'tool_call_id': tool_call_id,
        }

    except Exception as e:
        error_msg = f"{type(e).__name__}: {str(e)}"
        logger.error(f"[acceptance_task] Failed: {error_msg}")
        import traceback
        logger.error(f"[acceptance_task] Traceback: {traceback.format_exc()}")

        # Trigger finalization with failure
        finalize_execution_task.delay(
            execution_round_id,
            failed=True,
            error_message=error_msg,
        )

        return {'status': 'error', 'error': error_msg}


@shared_task(bind=True, max_retries=0, time_limit=60, soft_time_limit=55)
def acceptance_completion_task(
    self,
    execution_round_id: str,
    checkpoint_id: str,
):
    """Handle acceptance validation completion (Per-Tool-Call 架构).

    Called after Claude Code completes the acceptance validation in ECS container.
    This task:
    1. Retrieves tool execution result from checkpoint
    2. Parses acceptance result using _parse_acceptance_result
    3. Updates ExecutionRound.acceptance_map
    4. Decides next action: finalize or continue to next round

    Args:
        execution_round_id: UUID of the ExecutionRound
        checkpoint_id: UUID of the ExecutionCheckpoint with acceptance result
    """
    from execution.models import ExecutionRound, ExecutionCheckpoint

    logger.info(
        f"[acceptance_completion_task] Processing acceptance result "
        f"for checkpoint {checkpoint_id}"
    )

    try:
        execution_round = ExecutionRound.objects.select_related(
            'project', 'tenant'
        ).get(id=execution_round_id)
    except ExecutionRound.DoesNotExist:
        logger.error(f"ExecutionRound {execution_round_id} not found")
        return {'status': 'error', 'error': 'ExecutionRound not found'}

    try:
        checkpoint = ExecutionCheckpoint.objects.get(id=checkpoint_id)
    except ExecutionCheckpoint.DoesNotExist:
        logger.error(f"ExecutionCheckpoint {checkpoint_id} not found")
        return {'status': 'error', 'error': 'ExecutionCheckpoint not found'}

    try:
        # Get tool results from checkpoint
        tool_results = checkpoint.tool_results or {}
        if not tool_results:
            logger.warning(
                f"[acceptance_completion_task] No tool results in checkpoint {checkpoint_id}"
            )
            acceptance_result = {
                'passed': False,
                'score': 0.0,
                'summary': 'No acceptance result available',
                'checks': [],
            }
        else:
            # Get the first (and should be only) tool result
            result_data = list(tool_results.values())[0]
            acceptance_result = _parse_acceptance_result(result_data)

        logger.info(
            f"[acceptance_completion_task] Parsed result: "
            f"passed={acceptance_result['passed']}, score={acceptance_result['score']}"
        )

        # Mark checkpoint as completed
        checkpoint.mark_completed()

        # Update acceptance_map
        execution_round.acceptance_map = acceptance_result
        execution_round.save(update_fields=['acceptance_map', 'updated_at'])

        # Get execution options
        options = execution_round.options or {}
        max_rounds = options.get('max_rounds', 3)
        current_round = (
            execution_round.task_graph_state.get('current_round', 1)
            if execution_round.task_graph_state else 1
        )

        # Decide next action
        if acceptance_result['passed'] or current_round >= max_rounds:
            # Execution complete - trigger finalization
            logger.info(
                f"[acceptance_completion_task] Finalizing: "
                f"passed={acceptance_result['passed']}, round={current_round}/{max_rounds}"
            )
            finalize_execution_task.delay(
                execution_round_id,
                failed=not acceptance_result['passed'],
                error_message=(
                    '' if acceptance_result['passed']
                    else acceptance_result.get('summary', 'Acceptance failed')
                ),
            )
            return {
                'status': 'accepted' if acceptance_result['passed'] else 'max_rounds_reached',
                'score': acceptance_result['score'],
                'round': current_round,
            }
        else:
            # Continue to next round
            logger.info(
                f"[acceptance_completion_task] Round {current_round} not accepted, "
                f"triggering round {current_round + 1}"
            )
            round_orchestrator_task.delay(
                execution_round_id,
                round_number=current_round + 1,
            )
            return {
                'status': 'continuing',
                'score': acceptance_result['score'],
                'round': current_round,
                'next_round': current_round + 1,
            }

    except Exception as e:
        error_msg = f"{type(e).__name__}: {str(e)}"
        logger.error(f"[acceptance_completion_task] Failed: {error_msg}")
        import traceback
        logger.error(f"[acceptance_completion_task] Traceback: {traceback.format_exc()}")

        # Trigger finalization with failure
        finalize_execution_task.delay(
            execution_round_id,
            failed=True,
            error_message=error_msg,
        )

        return {'status': 'error', 'error': error_msg}


@shared_task(bind=True, max_retries=0, time_limit=300, soft_time_limit=290)
def finalize_execution_task(
    self,
    execution_round_id: str,
    failed: bool = False,
    error_message: str = '',
):
    """Finalize project execution (all rounds, all Agents completed).

    - Final filetree sync to artifacts
    - Stop ECS container (only released after project completion)
    - Update ExecutionRound final status
    - Cleanup checkpoints

    Args:
        execution_round_id: UUID of the ExecutionRound
        failed: Whether execution failed
        error_message: Error message if failed
    """
    import asyncio
    from asgiref.sync import async_to_sync
    from execution.models import ExecutionRound, ExecutionCheckpoint

    logger.info(f"[finalize_execution_task] Finalizing round {execution_round_id}")

    try:
        execution_round = ExecutionRound.objects.select_related(
            'project', 'tenant'
        ).get(id=execution_round_id)
    except ExecutionRound.DoesNotExist:
        logger.error(f"ExecutionRound {execution_round_id} not found")
        return {'status': 'error', 'error': 'ExecutionRound not found'}

    try:
        # Final filetree sync
        if execution_round.ecs_context:
            from src.agentscope.scripts._aws_runtime import AWSRuntimeWorkspace

            ecs_ctx = execution_round.ecs_context
            task_arn = ecs_ctx.get('task_arn')

            # Create workspace instance and attach to existing ECS task
            workspace = AWSRuntimeWorkspace(
                execution_id=f"finalize-{execution_round_id[:8]}",
                tenant_id=str(execution_round.tenant_id) if execution_round.tenant_id else '',
                project_id=str(execution_round.project_id),
                cluster_name=ecs_ctx.get('cluster', 'hivecore-cluster'),
                task_definition="hivecore-sandbox",
                region=ecs_ctx.get('region', 'ap-northeast-1'),
            )
            async_to_sync(workspace.attach)(task_arn)

            # Comprehensive file sync (now a sync function)
            sync_filetree_incremental(
                execution_round,
                workspace,
                agent_name='finalize',
                tool_name='final_sync',
            )

            # NOTE: Do NOT stop ECS container here!
            # preview_decision_task will decide whether to:
            # - Start preview service (keep container running)
            # - Stop container (if no preview needed)

        # ⭐ 聚合 UsageRecord 数据到 ExecutionRound
        try:
            from django.db.models import Sum, Count
            from observability.models import UsageRecord

            project_id = str(execution_round.project_id)

            # 通过 agentscope_project_id 聚合 UsageRecord
            usage_stats = UsageRecord.objects.filter(
                agentscope_project_id=project_id
            ).aggregate(
                total_tokens=Sum('total_tokens'),
                total_cost=Sum('cost_usd'),
                total_calls=Count('id'),
            )

            tokens = usage_stats['total_tokens'] or 0
            cost = usage_stats['total_cost'] or 0
            calls = usage_stats['total_calls'] or 0

            logger.info(
                f"[finalize_execution_task] Aggregating UsageRecord: "
                f"project_id={project_id}, tokens={tokens}, cost={cost}, calls={calls}"
            )

            execution_round.total_tokens = tokens
            execution_round.total_cost_usd = cost
            execution_round.total_llm_calls = calls
            execution_round.save(update_fields=['total_tokens', 'total_cost_usd', 'total_llm_calls', 'updated_at'])

        except Exception as e:
            logger.warning(f"[finalize_execution_task] Failed to aggregate UsageRecord: {e}")

        # Update execution status
        if failed:
            execution_round.fail(error_message)
            final_status = 'failed'
        else:
            execution_round.complete(summary='Execution completed via Per-Tool-Call architecture')
            final_status = 'completed'

        # Update execution phase (but keep ecs_context for preview_decision_task)
        execution_round.execution_phase = 'completed'
        execution_round.save(update_fields=['execution_phase', 'updated_at'])

        # Update project status and phase when execution completes successfully
        if not failed:
            from api.models import Project
            Project.objects.filter(
                id=execution_round.project_id
            ).update(
                status=Project.Status.COMPLETED,
                phase=Project.Phase.DELIVERY,
            )

        # Cleanup checkpoints
        deleted_count = ExecutionCheckpoint.objects.filter(
            execution_round=execution_round
        ).delete()[0]
        logger.info(f"[finalize_execution_task] Cleaned up {deleted_count} checkpoints")

        # Publish completion event
        _publish_status_change(
            execution_round,
            final_status,
            'Execution finalized',
            extra_data={'cleanup_checkpoints': deleted_count},
        )

        # Trigger preview decision after execution completes
        # This will analyze artifacts and decide whether to start a preview service
        # or stop the ECS container
        try:
            from execution.preview_tasks import preview_decision_task
            preview_decision_task.delay(execution_round_id)
            logger.info(f"[finalize_execution_task] Triggered preview decision for round {execution_round_id}")
        except Exception as preview_error:
            logger.warning(f"[finalize_execution_task] Failed to trigger preview decision: {preview_error}")
            # If preview decision fails, stop the container manually
            if execution_round.ecs_context:
                task_arn = execution_round.ecs_context.get('task_arn')
                if task_arn:
                    try:
                        from execution.preview_tasks import stop_ecs_container_task
                        stop_ecs_container_task.delay(task_arn, "Preview decision failed")
                    except Exception:
                        pass

        return {
            'status': final_status,
            'execution_round_id': execution_round_id,
            'checkpoints_cleaned': deleted_count,
        }

    except Exception as e:
        error_msg = f"{type(e).__name__}: {str(e)}"
        logger.error(f"[finalize_execution_task] Failed: {error_msg}")

        # Mark as failed if finalization itself fails
        execution_round.fail(f"Finalization failed: {error_msg}")

        return {'status': 'error', 'error': error_msg}


@shared_task(bind=True, max_retries=0, time_limit=300, soft_time_limit=290)
def round_orchestrator_task(
    self,
    execution_round_id: str,
    round_number: int = 1,
):
    """Orchestrate a single execution round (Per-Tool-Call 第二阶段版本).

    This task handles:
    1. Initialize HiveCore components (LLM, Orchestrator, TaskGraphBuilder)
    2. Plan strategy and build TaskGraph
    3. Save TaskGraph state to database
    4. Trigger first batch of Agent tasks (nodes with no dependencies)

    Agent completion is handled by agent_completion_handler, which triggers
    subsequent agents or acceptance validation.

    Args:
        execution_round_id: UUID of the ExecutionRound
        round_number: Current round number (1-indexed)
    """
    from asgiref.sync import async_to_sync
    from execution.models import ExecutionRound, ExecutionProgress
    from execution.hivecore_runner import (
        initialize_llm_for_task,
        initialize_hivecore_components_for_task,
        build_task_graph_from_requirement,
        get_ready_nodes_from_state,
        get_node_agent_id,
    )

    logger.info(
        f"[round_orchestrator_task] Starting round {round_number} "
        f"for execution {execution_round_id}"
    )

    try:
        execution_round = ExecutionRound.objects.select_related(
            'project', 'tenant'
        ).get(id=execution_round_id)
    except ExecutionRound.DoesNotExist:
        logger.error(f"ExecutionRound {execution_round_id} not found")
        return {'status': 'error', 'error': 'ExecutionRound not found'}

    # Update phase
    execution_round.execution_phase = 'planning'
    execution_round.current_inner_round = round_number
    execution_round.save(update_fields=['execution_phase', 'current_inner_round', 'updated_at'])

    try:
        # Get execution options
        options = execution_round.options or {}

        # Set up ECS context from execution_round (already started by execute_project_task_v2)
        ecs_context = execution_round.ecs_context
        if ecs_context:
            from agentscope.scripts._claude_code import set_ecs_context, set_sse_context

            set_ecs_context(
                task_arn=ecs_context.get('task_arn'),
                cluster=ecs_context.get('cluster', 'hivecore-cluster'),
                region=ecs_context.get('region', 'ap-northeast-1'),
                container_name=ecs_context.get('container_name', 'sandbox'),
                workspace=ecs_context.get('workspace', '/workspace'),
            )
            set_sse_context(
                execution_round_id=str(execution_round.id),
                tenant_id=str(execution_round.tenant_id) if execution_round.tenant_id else None,
            )
            logger.info(f"[round_orchestrator_task] Using ECS context: {ecs_context.get('task_arn')}")

        # 1. Initialize LLM
        logger.info("[round_orchestrator_task] Initializing LLM...")
        llm = initialize_llm_for_task()

        # 2. Initialize HiveCore components
        logger.info("[round_orchestrator_task] Initializing HiveCore components...")
        components = async_to_sync(initialize_hivecore_components_for_task)(
            project=execution_round.project,
            execution_round=execution_round,
            llm=llm,
            workspace_dir=ecs_context.get('workspace', '/workspace') if ecs_context else '/workspace',
        )

        # 3. Build TaskGraph
        logger.info("[round_orchestrator_task] Building TaskGraph...")
        task_graph_state = build_task_graph_from_requirement(
            orchestrator=components['orchestrator'],
            task_graph_builder=components['task_graph_builder'],
            project=execution_round.project,
            requirement=execution_round.requirement_text,
        )

        # Add round number to state
        task_graph_state['current_round'] = round_number

        # 4. Save TaskGraph state to database
        execution_round.task_graph_state = task_graph_state
        execution_round.execution_phase = 'agents_running'
        execution_round.save(update_fields=['task_graph_state', 'execution_phase', 'updated_at'])

        logger.info(
            f"[round_orchestrator_task] TaskGraph built: "
            f"{len(task_graph_state['nodes'])} nodes, "
            f"order={task_graph_state['topological_order']}"
        )

        # 4.5. Publish initial task board to SSE
        try:
            from observability.pubsub import publish_task_board_event

            # Group tasks by agent
            agent_tasks: dict[str, list[dict]] = {}
            agent_names: dict[str, str] = {}
            for node in task_graph_state.get('nodes', []):
                agent_id = node.get('agent_id')
                if not agent_id:
                    continue
                if agent_id not in agent_tasks:
                    agent_tasks[agent_id] = []
                    agent_names[agent_id] = node.get('agent_name', agent_id)

                # Extract requirement description
                req_str = node.get('requirement', '')
                description = req_str
                if 'notes=' in req_str:
                    # Parse the notes field from Requirement string
                    import re
                    match = re.search(r"notes='([^']*)'", req_str)
                    if match:
                        description = match.group(1).replace('\\n', '\n').split('\n')[0]

                agent_tasks[agent_id].append({
                    'task_id': node.get('node_id'),
                    'description': description[:200] if description else f"Task {node.get('node_id')}",
                    'status': node.get('status', 'pending'),
                    'assigned_to': agent_names.get(agent_id, agent_id),
                })

            # Publish task board for each agent
            for agent_id, tasks in agent_tasks.items():
                publish_task_board_event(
                    execution_round_id=str(execution_round.id),
                    tenant_id=str(execution_round.tenant_id) if execution_round.tenant_id else '',
                    project_id=str(execution_round.project_id),
                    agent_name=agent_names.get(agent_id, agent_id),
                    tasks=tasks,
                    agent_id=agent_id,
                    agent_status='idle',
                )
                logger.info(
                    f"[round_orchestrator_task] Published task_board for agent {agent_id}: "
                    f"{len(tasks)} tasks"
                )
        except Exception as e:
            logger.warning(f"[round_orchestrator_task] Failed to publish task_board: {e}")

        # 5. Trigger first batch of Agent tasks (nodes with no dependencies)
        ready_nodes = get_ready_nodes_from_state(task_graph_state)
        logger.info(f"[round_orchestrator_task] Ready nodes to trigger: {ready_nodes}")

        triggered_count = 0
        for node_id in ready_nodes:
            agent_id = get_node_agent_id(task_graph_state, node_id)
            if agent_id:
                logger.info(f"[round_orchestrator_task] Triggering agent_reasoning_task: node={node_id}, agent={agent_id}")
                agent_reasoning_task.delay(
                    execution_round_id,
                    agent_id,
                    node_id,
                )
                triggered_count += 1

        if triggered_count == 0:
            # No agents to trigger - this shouldn't happen normally
            logger.warning("[round_orchestrator_task] No agents to trigger, going to acceptance")
            acceptance_task.delay(execution_round_id)

        return {
            'status': 'agents_triggered',
            'round_number': round_number,
            'nodes_count': len(task_graph_state['nodes']),
            'triggered_count': triggered_count,
        }

    except Exception as e:
        error_msg = f"{type(e).__name__}: {str(e)}"
        logger.error(f"[round_orchestrator_task] Failed: {error_msg}")
        import traceback
        logger.error(f"[round_orchestrator_task] Traceback: {traceback.format_exc()}")

        # Trigger finalization with failure
        finalize_execution_task.delay(
            execution_round_id,
            failed=True,
            error_message=error_msg,
        )

        return {'status': 'error', 'error': error_msg}


# ============================================================================
# Information Gathering Phase (三阶段架构: 信息收集-决策-执行)
# ============================================================================

def _build_information_gathering_prompt(execution_round, mcp_tools: list[str]) -> str:
    """构建信息收集阶段的 prompt。

    P1 修复: 增加网络搜索能力，即使没有 MCP 工具也能通过 curl/python 获取真实数据。

    Args:
        execution_round: ExecutionRound 实例
        mcp_tools: 可用的 MCP 工具列表

    Returns:
        信息收集 prompt 字符串
    """
    requirement = execution_round.requirement_text or "项目需求未指定"
    mcp_tools_str = '\n'.join(f'- {tool}' for tool in mcp_tools) if mcp_tools else '- 无可用 MCP 工具'

    # 根据是否有 MCP 工具，提供不同的搜索指导
    web_search_section = ""
    if not mcp_tools:
        web_search_section = """
## 网络搜索工具（重要！）

你没有 MCP 工具，但你可以使用 bash 命令进行网络搜索和数据获取：

### 方法1: 使用 curl 获取网页内容
```bash
# 搜索关键信息
curl -s "https://www.baidu.com/s?wd=关键词" | head -200

# 获取特定网页内容
curl -s -L "https://example.com/api/data" | head -500
```

### 方法2: 使用 python 进行结构化数据获取
```bash
python3 -c "
import urllib.request
import json
url = 'https://api.example.com/data'
req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
response = urllib.request.urlopen(req, timeout=10)
print(response.read().decode('utf-8')[:2000])
"
```

### 方法3: 使用 python 解析搜索结果
```bash
python3 -c "
import urllib.request, urllib.parse
query = urllib.parse.quote('搜索关键词')
url = f'https://www.baidu.com/s?wd={query}'
req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
response = urllib.request.urlopen(req, timeout=10)
html = response.read().decode('utf-8')
# 提取有用信息...
print(html[:3000])
"
```

**你必须使用上述方法主动搜索和收集与需求相关的真实数据！不要跳过信息收集！**
"""
    else:
        web_search_section = """
## 补充：网络搜索（当 MCP 工具不足时）

除了 MCP 工具外，你还可以使用 bash 命令 (curl, python3) 进行补充搜索：
```bash
curl -s -L "URL" | head -500
python3 -c "import urllib.request; ..."
```
"""

    return f"""你是一个信息收集专家。在执行任务之前，你需要收集相关信息供后续决策使用。

【重要】你的核心职责是收集**真实、准确、最新的数据**。禁止编造或凭记忆杜撰数据。
所有数据都必须来自网络搜索或 MCP 工具的实际返回结果。

## 用户需求
{requirement}

## 可用的 MCP 工具
{mcp_tools_str}
{web_search_section}

## 信息收集任务

请分析上述需求，判断需要收集哪些信息来帮助后续的开发工作。你应该：

1. **分析需求**：识别需求中涉及的实体、数据、技术栈、API、数据源等
2. **主动搜索**：使用可用工具（MCP 或 bash）搜索获取真实数据
3. **验证数据**：确保收集到的数据是真实的，不是编造的
4. **整理信息**：将收集到的信息整理成结构化格式

## 收集重点（根据需求选择性收集）

- **核心数据**：需求中涉及的实际数据（如名单、列表、配置项等），这是最重要的
- **技术文档**：相关框架、库的官方文档或最佳实践
- **API 信息**：需要调用的外部 API 的接口文档
- **参考实现**：类似功能的实现参考

## 约束

- **只读操作**：只能读取信息，禁止修改任何数据
- **真实数据**：必须通过网络搜索获取真实数据，禁止编造
- **聚焦相关**：只收集与当前需求相关的信息
- **限制范围**：每类信息最多收集 5 条关键内容
- **数据完整性**：如果需求涉及某个完整列表（如企业名单），尽量收集完整

## 输出格式

请以 JSON 格式输出收集到的信息：

```json
{{{{
  "analysis": "对需求的简要分析，说明需要哪些信息",
  "collected_items": [
    {{{{
      "category": "分类（如 core_data, technical_docs, api_info, reference）",
      "source": "信息来源（URL 或 MCP 工具名）",
      "title": "信息标题",
      "content": "具体内容（限 1000 字）",
      "relevance": "与任务的关联说明"
    }}}}
  ],
  "summary": "收集到的关键信息摘要，供决策阶段使用",
  "recommendations": ["给开发者的建议1", "建议2"]
}}}}
```

请开始收集信息。**务必进行网络搜索，获取真实数据。**
"""


def _parse_gathered_information(result_data: dict) -> dict:
    """从 Claude Code 输出中解析收集到的信息。

    Args:
        result_data: 工具执行结果（序列化后的 ToolResponse）

    Returns:
        收集到的信息字典
    """
    import re
    import json

    # 获取输出文本
    text = ""
    if isinstance(result_data, dict) and 'content' in result_data:
        for block in result_data['content']:
            if isinstance(block, dict) and 'text' in block:
                text += block['text']
    elif isinstance(result_data, str):
        text = result_data
    else:
        text = str(result_data)

    # 尝试提取 JSON 块
    json_patterns = [
        r'```json\s*(\{.*?\})\s*```',
        r'```\s*(\{[^`]*"collected_items"[^`]*\})\s*```',
        r'(\{[^{}]*"collected_items"\s*:\s*\[[^\]]*\][^{}]*\})',
    ]

    for pattern in json_patterns:
        matches = re.findall(pattern, text, re.DOTALL | re.IGNORECASE)
        for match in matches:
            try:
                result = json.loads(match)
                if 'collected_items' in result or 'analysis' in result:
                    return {
                        'analysis': result.get('analysis', ''),
                        'collected_items': result.get('collected_items', []),
                        'summary': result.get('summary', ''),
                        'recommendations': result.get('recommendations', []),
                        'raw_text': text[:5000] if len(text) > 5000 else text,
                    }
            except json.JSONDecodeError:
                continue

    # 回退：返回原始文本作为摘要（增加长度限制以保留更多数据）
    return {
        'analysis': '未能解析结构化信息，原始文本已保存',
        'collected_items': [],
        'summary': text[:2000] if len(text) > 2000 else text,
        'recommendations': [],
        'raw_text': text[:1000] if len(text) > 1000 else text,
    }


@shared_task(bind=True, max_retries=1, time_limit=600, soft_time_limit=580)
def information_gathering_task(self, execution_round_id: str):
    """信息收集阶段任务。

    三阶段架构（信息收集-决策-执行）的第一阶段。
    使用 MCP 工具收集与任务相关的外部信息，供 Agent 决策时使用。

    Args:
        execution_round_id: ExecutionRound UUID

    Returns:
        dict: {status, gathered_information}
    """
    from asgiref.sync import async_to_sync
    from execution.models import ExecutionRound, ExecutionProgress

    logger.info(f"[information_gathering_task] Starting for {execution_round_id}")

    try:
        execution_round = ExecutionRound.objects.select_related(
            'project', 'tenant'
        ).get(id=execution_round_id)
    except ExecutionRound.DoesNotExist:
        logger.error(f"[information_gathering_task] ExecutionRound {execution_round_id} not found")
        return {'status': 'error', 'error': 'ExecutionRound not found'}

    # Update progress
    try:
        progress = execution_round.progress
        progress.update_phase('information_gathering', '', 'Gathering information via MCP')
        _publish_progress(execution_round, 'information_gathering', 'Collecting relevant information', 8)
    except Exception:
        pass

    # Check if ECS context is available
    ecs_context = execution_round.ecs_context or {}
    if not ecs_context.get('task_arn'):
        logger.warning(f"[information_gathering_task] No ECS context, skipping information gathering")
        # 没有 ECS 容器，直接触发下一阶段
        round_orchestrator_task.delay(execution_round_id, round_number=1)
        return {'status': 'skipped', 'reason': 'No ECS container'}

    # Collect available MCP tools from project agents
    mcp_tools = []
    try:
        mcp_config = _collect_project_mcp_configs(execution_round.project)
        mcp_servers = mcp_config.get('mcpServers', {})
        for server_name, config in mcp_servers.items():
            mcp_tools.append(f"{server_name}: {config.get('command', config.get('url', 'unknown'))}")
    except Exception as e:
        logger.warning(f"[information_gathering_task] Failed to collect MCP tools: {e}")

    # P1 修复: 即使没有 MCP 工具也不跳过，使用 bash (curl/python) 进行网络搜索
    if not mcp_tools:
        logger.info(f"[information_gathering_task] No MCP tools available, will use web search via bash")

    try:
        # Build prompt for information gathering
        prompt = _build_information_gathering_prompt(execution_round, mcp_tools)

        # Set ECS context for Claude Code execution
        from agentscope.scripts._claude_code import set_ecs_context, set_sse_context

        task_arn = ecs_context.get('task_arn')
        set_ecs_context(
            task_arn=task_arn,
            cluster=ecs_context.get('cluster', 'hivecore-cluster'),
            region=ecs_context.get('region', 'ap-northeast-1'),
            container_name=ecs_context.get('container_name', 'sandbox'),
            workspace=ecs_context.get('workspace', '/workspace'),
        )
        set_sse_context(
            execution_round_id=execution_round_id,
            tenant_id=str(execution_round.tenant_id) if execution_round.tenant_id else None,
        )

        # Execute information gathering via Claude Code
        from agentscope.scripts._claude_code import claude_code_edit

        result = async_to_sync(claude_code_edit)(
            prompt=prompt,
            workspace='/workspace',
            timeout=420,  # 7 minutes for information gathering (web search needs more time)
        )

        # Parse result
        result_data = _serialize_tool_result(result)
        gathered_info = _parse_gathered_information(result_data)

        # Save gathered information
        execution_round.gathered_information = {
            'status': 'completed',
            'mcp_tools_used': mcp_tools,
            **gathered_info,
        }
        execution_round.save(update_fields=['gathered_information', 'updated_at'])

        logger.info(
            f"[information_gathering_task] Completed, collected {len(gathered_info.get('collected_items', []))} items"
        )

        # Update progress and trigger next phase
        _publish_progress(execution_round, 'executing', 'Information gathered, starting execution', 10)
        round_orchestrator_task.delay(execution_round_id, round_number=1)

        return {
            'status': 'completed',
            'items_collected': len(gathered_info.get('collected_items', [])),
        }

    except Exception as e:
        error_msg = f"{type(e).__name__}: {str(e)}"
        logger.error(f"[information_gathering_task] Failed: {error_msg}")

        # Save error but continue to next phase
        execution_round.gathered_information = {
            'status': 'error',
            'error': error_msg,
            'collected_items': [],
        }
        execution_round.save(update_fields=['gathered_information', 'updated_at'])

        # Still trigger next phase (information gathering failure shouldn't block execution)
        round_orchestrator_task.delay(execution_round_id, round_number=1)

        return {'status': 'error', 'error': error_msg}


@shared_task(bind=True, max_retries=0, time_limit=600, soft_time_limit=580)
def execute_project_task_v2(self, execution_round_id: str):
    """Per-Tool-Call version of execute_project_task.

    This is the new entry point for project execution using the
    Per-Tool-Call architecture. It:
    1. Starts ECS container
    2. Saves ecs_context to database
    3. Triggers round_orchestrator_task

    Note: Use this for new executions to benefit from improved concurrency.
    The original execute_project_task is still available for compatibility.

    Args:
        execution_round_id: UUID of the ExecutionRound to execute
    """
    from asgiref.sync import async_to_sync
    from execution.models import ExecutionRound, ExecutionProgress

    logger.info(f"[execute_project_task_v2] Starting execution {execution_round_id}")

    try:
        execution_round = ExecutionRound.objects.select_related(
            'project', 'tenant'
        ).get(id=execution_round_id)
    except ExecutionRound.DoesNotExist:
        logger.error(f"ExecutionRound {execution_round_id} not found")
        return {'status': 'error', 'error': 'ExecutionRound not found'}

    # Check wallet balance before starting
    if execution_round.tenant:
        from tenants.wallet import check_balance_for_new_task
        can_start, message = check_balance_for_new_task(execution_round.tenant)
        if not can_start:
            logger.warning(f"[execute_project_task_v2] Insufficient balance: {message}")
            execution_round.fail(f"Insufficient balance: {message}")
            _publish_status_change(execution_round, 'failed', message)
            return {
                'status': 'error',
                'error': 'insufficient_balance',
                'message': message,
            }

    # Mark as running
    execution_round.start()
    execution_round.execution_phase = 'ecs_starting'
    execution_round.save(update_fields=['execution_phase', 'updated_at'])

    # Publish started event
    _publish_status_change(execution_round, 'started', 'Execution started (v2)')

    # Create/update progress
    try:
        progress = execution_round.progress
    except ExecutionProgress.DoesNotExist:
        progress = ExecutionProgress.objects.create(execution_round=execution_round)

    progress.update_phase('initializing', '', 'Starting ECS container')
    _publish_progress(execution_round, 'initializing', 'Starting ECS container', 5)

    try:
        # Start ECS container
        from src.agentscope.scripts._aws_runtime import AWSRuntimeWorkspace
        from agentscope.scripts._claude_code import (
            set_ecs_context, clear_container_context, set_sse_context
        )

        clear_container_context()

        workspace = AWSRuntimeWorkspace(
            execution_id=f"exec-{execution_round_id[:8]}",
            tenant_id=str(execution_round.tenant_id) if execution_round.tenant_id else f"tenant-{execution_round.project_id}",
            project_id=str(execution_round.project_id),
            cluster_name="hivecore-cluster",
            task_definition="hivecore-sandbox",
            region="ap-northeast-1",
            timeout=1800,
        )

        success = async_to_sync(workspace.start)()
        if not success:
            raise RuntimeError("Failed to start ECS container")

        logger.info(f"[execute_project_task_v2] ECS started: {workspace.task_arn}")

        # Save ECS context
        logger.info(f"[execute_project_task_v2] Saving ECS context...")
        execution_round.ecs_context = {
            'task_arn': workspace.task_arn,
            'cluster': 'hivecore-cluster',
            'region': 'ap-northeast-1',
            'container_name': 'sandbox',
            'workspace': '/workspace',
            'parallel_execution': True,  # Enable git worktree isolation per agent
        }
        execution_round.execution_phase = 'ecs_started'
        execution_round.save(update_fields=['ecs_context', 'execution_phase', 'updated_at'])
        logger.info(f"[execute_project_task_v2] ECS context saved")

        # Initialize git repo for worktree support (parallel execution)
        logger.info(f"[execute_project_task_v2] Initializing git repo for worktree support...")
        git_init_success = async_to_sync(workspace.init_git_repo)()
        if git_init_success:
            logger.info(f"[execute_project_task_v2] Git repo initialized successfully")
        else:
            logger.warning(f"[execute_project_task_v2] Git repo init failed, worktree may not work")

        # ⭐ Collect and install MCP configs for all project Agents
        # This enables Claude Code in the ECS container to use MCP tools
        logger.info(f"[execute_project_task_v2] Collecting MCP configs for project agents...")
        mcp_config = _collect_project_mcp_configs(execution_round.project)
        if mcp_config.get('mcpServers'):
            mcp_install_success = _install_mcp_to_ecs_container(workspace, mcp_config)
            if mcp_install_success:
                logger.info(
                    f"[execute_project_task_v2] MCP configs installed: "
                    f"{list(mcp_config['mcpServers'].keys())}"
                )
            else:
                logger.warning(
                    f"[execute_project_task_v2] MCP installation failed, "
                    f"Claude Code may not have access to MCP tools"
                )
        else:
            logger.info(f"[execute_project_task_v2] No MCP configs found for project agents")

        # ⭐ Download user-uploaded assets to ECS container
        # This allows agents to reference files uploaded during conversation
        logger.info(f"[execute_project_task_v2] Collecting project assets...")
        assets = _collect_project_assets(execution_round.project)
        if assets:
            _publish_progress(execution_round, 'initializing', f'Downloading {len(assets)} assets', 8)
            assets_success = _download_assets_to_ecs(workspace, assets)
            if assets_success:
                logger.info(
                    f"[execute_project_task_v2] Assets downloaded: "
                    f"{[a['filename'] for a in assets]}"
                )
            else:
                logger.warning(
                    f"[execute_project_task_v2] Some assets failed to download, "
                    f"agents may not have access to all reference files"
                )
        else:
            logger.info(f"[execute_project_task_v2] No assets found for project")

        # ⭐ Save design state JSON to ECS container
        # This allows agents to reference the design when implementing frontend code
        design_filename = _save_design_state_to_ecs(workspace, execution_round.project)
        if design_filename:
            logger.info(
                f"[execute_project_task_v2] Design state saved to ECS: {design_filename}"
            )

        # Set global ECS context
        logger.info(f"[execute_project_task_v2] Setting global ECS context...")
        set_ecs_context(
            task_arn=workspace.task_arn,
            cluster="hivecore-cluster",
            region="ap-northeast-1",
            container_name="sandbox",
            workspace="/workspace",
        )
        set_sse_context(
            execution_round_id=execution_round_id,
            tenant_id=str(execution_round.tenant_id) if execution_round.tenant_id else None,
        )
        logger.info(f"[execute_project_task_v2] Global context set")

        progress.update_phase('executing', '', 'Triggering round orchestrator')
        _publish_progress(execution_round, 'executing', 'Starting execution', 10)

        # ============ 三阶段架构: 信息收集阶段 ============
        # P1 修复: 默认启用信息收集（除非显式禁用 enable_information_gathering=False）
        # 信息收集阶段让 Agent 能通过网络搜索获取真实数据，避免仅靠训练数据编造内容
        options = execution_round.options or {}
        enable_info_gathering = options.get('enable_information_gathering', True)

        if enable_info_gathering:
            logger.info(f"[execute_project_task_v2] Information gathering enabled, triggering...")
            _publish_progress(
                execution_round,
                'information_gathering',
                'Collecting relevant information via MCP',
                8
            )
            # 信息收集任务完成后会自动触发 round_orchestrator_task
            information_gathering_task.delay(execution_round_id)
            logger.info(f"[execute_project_task_v2] information_gathering_task triggered")
        else:
            # 直接触发 round orchestrator（跳过信息收集）
            logger.info(f"[execute_project_task_v2] Information gathering disabled, skipping...")
            logger.info(f"[execute_project_task_v2] Triggering round_orchestrator_task...")
            round_orchestrator_task.delay(execution_round_id, round_number=1)
            logger.info(f"[execute_project_task_v2] round_orchestrator_task triggered")

        return {
            'status': 'triggered',
            'execution_round_id': execution_round_id,
            'ecs_task_arn': workspace.task_arn,
        }

    except Exception as e:
        error_msg = f"{type(e).__name__}: {str(e)}"
        logger.error(f"[execute_project_task_v2] Failed to start: {error_msg}")

        execution_round.fail(error_msg)
        progress.update_phase('failed', '', str(e))

        _publish_status_change(
            execution_round,
            'failed',
            f'Failed to start execution: {str(e)}',
            extra_data={'error': str(e)}
        )

        return {'status': 'error', 'error': error_msg}
