# -*- coding: utf-8 -*-
"""Celery tasks for project execution."""
import logging
import os
import traceback
from celery import shared_task

from backend.celery import app

logger = logging.getLogger(__name__)


def _file_debug(msg: str) -> None:
    """Write debug message to file, bypassing Celery prefork pipe relay.

    Use this when Celery worker log pipe is broken and journald shows nothing.
    """
    import datetime
    try:
        with open('/tmp/agent_reasoning_debug.log', 'a') as f:
            ts = datetime.datetime.now().strftime('%H:%M:%S.%f')[:-3]
            f.write(f"[{ts}] [pid={os.getpid()}] {msg}\n")
            f.flush()
    except Exception:
        pass


def _is_cancelled(execution_round_id: str, task_name: str) -> bool:
    """Check if an ExecutionRound should no longer be processed.

    Used at the entry of each Celery task to short-circuit execution
    when the round has been cancelled, failed, or already completed.

    Args:
        execution_round_id: UUID of the ExecutionRound
        task_name: Name of the calling task (for logging)

    Returns:
        True if execution should abort
    """
    from execution.models import ExecutionRound

    try:
        status = ExecutionRound.objects.filter(
            id=execution_round_id,
        ).values_list('status', flat=True).first()
        if status in ('cancelled', 'failed', 'completed'):
            logger.info(f"[{task_name}] Execution {execution_round_id} status={status}, aborting")
            return True
    except Exception:
        pass
    return False


def _build_node_statuses(task_graph_state: dict) -> dict:
    """从 task_graph_state 构建每个节点的细分状态。

    Returns:
        dict: {node_id: status_string}
            status: 'pending' | 'coding' | 'code_complete' | 'merging' | 'merged'
    """
    if not task_graph_state:
        return {}
    nodes = task_graph_state.get('nodes', [])
    running = set(task_graph_state.get('running_nodes', []))
    code_complete = set(task_graph_state.get('code_complete_nodes', []))
    merge_queue = task_graph_state.get('merge_queue', {})
    completed = set(task_graph_state.get('completed_nodes', []))

    statuses = {}
    for node in nodes:
        nid = node if isinstance(node, str) else node.get('node_id', '')
        if not nid:
            continue
        if nid in completed:
            statuses[nid] = 'merged'
        elif merge_queue.get(nid) == 'merged':
            statuses[nid] = 'merged'
        elif nid in code_complete or nid in merge_queue:
            statuses[nid] = 'code_complete'
        elif nid in running:
            statuses[nid] = 'coding'
        else:
            statuses[nid] = 'pending'
    return statuses


# ============================================================================
# Topology State Management (Monitoring Flow Diagram)
# ============================================================================

# Fixed topology node IDs for non-dynamic stages
_FIXED_TOPOLOGY_NODES = [
    'env.ecs', 'env.mcp', 'env.llm', 'env.components',
    'plan.strategy', 'plan.taskgraph',
    'accept.run',
    'deliver.merge', 'deliver.sync', 'deliver.save',
]

# Node statuses considered "done" for progress calculation
_DONE_STATUSES = frozenset(('completed', 'merged', 'skipped'))


def _update_topology_node(execution_round_id: str, node_id: str, status: str) -> dict | None:
    """Update a single topology node status and recalculate progress.

    Args:
        execution_round_id (`str`):
            Execution round UUID.
        node_id (`str`):
            Node ID (e.g. 'env.ecs', 'req-1').
        status (`str`):
            New status string.

    Returns:
        `dict | None`:
            Change detail dict for SSE push, or None if unchanged.
    """
    from django.utils import timezone
    from execution.models import ExecutionProgress

    progress = ExecutionProgress.objects.filter(
        execution_round_id=execution_round_id,
    ).first()
    if not progress:
        return None

    topo = progress.topology_state or {'nodes': {}}
    nodes = topo.setdefault('nodes', {})
    node = nodes.get(node_id, {})
    old_status = node.get('status', 'waiting')

    if old_status == status:
        return None  # No change

    now = timezone.now().isoformat()
    node['status'] = status
    node['previous_status'] = old_status
    if status == 'running' and 'started_at' not in node:
        node['started_at'] = now
    if status in ('completed', 'merged', 'failed', 'skipped'):
        node['completed_at'] = now

    nodes[node_id] = node

    # Recalculate progress from node states
    total = len(nodes)
    done = sum(1 for n in nodes.values() if n.get('status') in _DONE_STATUSES)
    progress_percent = int(done / total * 100) if total > 0 else 0

    progress.topology_state = topo
    progress.progress_percent = progress_percent
    progress.save(update_fields=['topology_state', 'progress_percent', 'updated_at'])

    return {
        'node_id': node_id,
        'status': status,
        'previous_status': old_status,
        'started_at': node.get('started_at'),
        'completed_at': node.get('completed_at'),
    }


def _init_topology_state(execution_round_id: str, task_graph_state: dict):
    """Initialize full topology state from task_graph_state (fixed + dynamic nodes).

    Args:
        execution_round_id (`str`):
            Execution round UUID.
        task_graph_state (`dict`):
            TaskGraph state dict with 'nodes' list.
    """
    from execution.models import ExecutionProgress

    nodes = {}

    # Fixed nodes
    for nid in _FIXED_TOPOLOGY_NODES:
        nodes[nid] = {'status': 'waiting'}

    # Dynamic requirement nodes from task_graph_state
    for node in task_graph_state.get('nodes', []):
        nid = node.get('node_id', '')
        if nid:
            nodes[nid] = {'status': 'waiting'}

    progress, _ = ExecutionProgress.objects.get_or_create(
        execution_round_id=execution_round_id,
    )
    progress.topology_state = {'nodes': nodes}
    progress.save(update_fields=['topology_state', 'updated_at'])


def _calc_progress(node_states: dict) -> dict:
    """Calculate progress summary from node states dict.

    Args:
        node_states (`dict`):
            Mapping of node_id -> {status, ...}.

    Returns:
        `dict`:
            Progress dict with completed_nodes, total_nodes, percent.
    """
    total = len(node_states)
    done = sum(1 for n in node_states.values() if n.get('status') in _DONE_STATUSES)
    return {
        'completed_nodes': done,
        'total_nodes': total,
        'percent': int(done / total * 100) if total > 0 else 0,
    }


def _update_topology_nodes_and_publish(execution_round, updates_list: list[tuple[str, str]]):
    """Batch update topology nodes and publish SSE event.

    Args:
        execution_round: ExecutionRound instance.
        updates_list: List of (node_id, status) tuples.
    """
    from observability.pubsub import publish_topology_update
    from execution.models import ExecutionProgress

    results = []
    for node_id, status in updates_list:
        result = _update_topology_node(str(execution_round.id), node_id, status)
        if result:
            results.append(result)

    if not results:
        return

    # Get current progress
    progress = ExecutionProgress.objects.filter(
        execution_round_id=execution_round.id,
    ).first()
    topo = (progress.topology_state or {}) if progress else {}
    progress_info = _calc_progress(topo.get('nodes', {}))

    tenant_id = str(execution_round.tenant.id) if execution_round.tenant else ''
    if tenant_id:
        publish_topology_update(
            execution_round_id=str(execution_round.id),
            tenant_id=tenant_id,
            updates=results,
            progress=progress_info,
        )


def _build_pipeline(task_graph_state: dict, node_states: dict) -> list[dict]:
    """Build pipeline structure for topology REST API response.

    Args:
        task_graph_state (`dict`):
            TaskGraph state dict with 'nodes' list.
        node_states (`dict`):
            Mapping of node_id -> {status, started_at, completed_at, ...}.

    Returns:
        `list[dict]`:
            List of pipeline stage dicts.
    """
    def _node_info(nid: str, label: str, **extra) -> dict:
        state = node_states.get(nid, {})
        info = {'id': nid, 'label': label, 'status': state.get('status', 'waiting')}
        if state.get('started_at'):
            info['started_at'] = state['started_at']
        if state.get('completed_at'):
            info['completed_at'] = state['completed_at']
        info.update(extra)
        return info

    # Stage 1: Environment
    env_stage = {
        'id': 'env',
        'label': '环境准备',
        'nodes': [
            _node_info('env.ecs', '启动 ECS 容器'),
            _node_info('env.mcp', '安装 MCP 工具'),
            _node_info('env.llm', '初始化 LLM'),
            _node_info('env.components', '初始化 HiveCore 组件'),
        ],
    }

    # Stage 2: Planning
    plan_stage = {
        'id': 'plan',
        'label': '规划',
        'nodes': [
            _node_info('plan.strategy', '策略规划'),
            _node_info('plan.taskgraph', '构建任务图'),
        ],
    }

    # Stage 3: Execution (dynamic from task_graph_state)
    exec_nodes = []
    for node in task_graph_state.get('nodes', []):
        nid = node.get('node_id', '')
        if not nid:
            continue
        req = node.get('requirement', '')
        if isinstance(req, dict):
            label = req.get('notes', '') or req.get('content', '') or str(req)
        else:
            label = str(req) if req else nid
        # Truncate long labels
        if len(label) > 80:
            label = label[:77] + '...'

        exec_nodes.append(_node_info(
            nid, label,
            type='task',
            agent_id=node.get('agent_id', ''),
            agent_name=node.get('agent_name', ''),
            requirement_id=nid if nid.startswith('req') else None,
            requirement_content=label if nid.startswith('req') else None,
        ))

    exec_stage = {
        'id': 'exec',
        'label': '执行',
        'nodes': exec_nodes,
    }

    # Stage 4: Acceptance
    accept_stage = {
        'id': 'accept',
        'label': '验收',
        'nodes': [_node_info('accept.run', '验收 Agent 验证')],
    }

    # Stage 5: Delivery
    deliver_stage = {
        'id': 'deliver',
        'label': '交付',
        'nodes': [
            _node_info('deliver.merge', '合并主分支'),
            _node_info('deliver.sync', '同步文件'),
            _node_info('deliver.save', '保存结果'),
        ],
    }

    return [env_stage, plan_stage, exec_stage, accept_stage, deliver_stage]


def _build_all_edges(task_graph_state: dict) -> list[dict]:
    """Build all edges (fixed + dynamic) for topology.

    Args:
        task_graph_state (`dict`):
            TaskGraph state dict with 'nodes' and 'node_dependencies'.

    Returns:
        `list[dict]`:
            List of edge dicts with 'from' and 'to' keys.
    """
    edges = []

    # Stage 1 internal chain
    env_chain = ['env.ecs', 'env.mcp', 'env.llm', 'env.components']
    for i in range(len(env_chain) - 1):
        edges.append({'from': env_chain[i], 'to': env_chain[i + 1]})

    # Stage 1 → Stage 2
    edges.append({'from': 'env.components', 'to': 'plan.strategy'})
    edges.append({'from': 'plan.strategy', 'to': 'plan.taskgraph'})

    # Stage 2 → Stage 3 (connect to task graph entry nodes)
    nodes = task_graph_state.get('nodes', [])
    topo_order = task_graph_state.get('topological_order', [])
    node_deps = {}
    for node in nodes:
        nid = node.get('node_id', '')
        deps = node.get('dependencies', [])
        if nid:
            node_deps[nid] = deps

    # Find entry nodes (no dependencies within the task graph)
    all_node_ids = {n.get('node_id', '') for n in nodes if n.get('node_id')}
    entry_nodes = [nid for nid in all_node_ids if not node_deps.get(nid)]
    if not entry_nodes and topo_order:
        entry_nodes = [topo_order[0]]

    for entry_nid in entry_nodes:
        edges.append({'from': 'plan.taskgraph', 'to': entry_nid})

    # Stage 3 internal edges (from node dependencies)
    for nid, deps in node_deps.items():
        for dep in deps:
            if dep in all_node_ids:
                edges.append({'from': dep, 'to': nid})

    # Stage 3 → Stage 4 (exit nodes to acceptance)
    exit_nodes = [nid for nid in all_node_ids
                  if not any(nid in node_deps.get(other, []) for other in all_node_ids)]
    if not exit_nodes and topo_order:
        exit_nodes = [topo_order[-1]]

    for exit_nid in exit_nodes:
        edges.append({'from': exit_nid, 'to': 'accept.run'})

    # Stage 4 → Stage 5
    edges.append({'from': 'accept.run', 'to': 'deliver.merge'})
    edges.append({'from': 'deliver.merge', 'to': 'deliver.sync'})
    edges.append({'from': 'deliver.sync', 'to': 'deliver.save'})

    return edges


def _build_full_topology(execution_round) -> dict | None:
    """Build complete topology data for SSE init or REST API.

    Args:
        execution_round: ExecutionRound instance.

    Returns:
        `dict | None`:
            Full topology dict, or None if no topology state.
    """
    tgs = execution_round.task_graph_state or {}
    try:
        progress = execution_round.progress
        topo_state = (progress.topology_state or {}) if progress else {}
    except Exception:
        topo_state = {}

    node_states = topo_state.get('nodes', {})
    if not node_states:
        return None

    pipeline = _build_pipeline(tgs, node_states)
    edges = _build_all_edges(tgs)
    progress_info = _calc_progress(node_states)

    return {
        'execution_round_id': str(execution_round.id),
        'round_number': execution_round.round_number,
        'max_rounds': (execution_round.options or {}).get('max_rounds', 3),
        'status': execution_round.status,
        'pipeline': pipeline,
        'edges': edges,
        'retry_edge': {
            'from': 'accept.run',
            'to': 'plan.strategy',
            'label': '未通过(最多3轮)',
        },
        'progress': progress_info,
    }


def _sync_team_members_from_taskgraph(
    project_id: int,
    task_graph_state: dict,
) -> None:
    """Sync TeamMember records to match actual TaskGraph agents.

    Ensures the frontend monitoring page shows the correct agents.
    Creates missing TeamMembers and removes stale ones.

    Args:
        project_id: Project ID
        task_graph_state: TaskGraph state dict with 'nodes' list
    """
    from api.models import Agent, TeamMember

    nodes = task_graph_state.get('nodes', [])
    if not nodes:
        return

    # Collect unique agents from TaskGraph (skip scaffold)
    seen_agent_ids: set[str] = set()
    taskgraph_agents: list[dict] = []
    for node in nodes:
        agent_id = node.get('agent_id', '')
        if agent_id == 'scaffold' or agent_id in seen_agent_ids:
            continue
        seen_agent_ids.add(agent_id)
        taskgraph_agents.append({
            'agent_id': agent_id,
            'agent_name': node.get('agent_name', agent_id),
        })

    if not taskgraph_agents:
        return

    # Get existing team members
    existing_members = list(
        TeamMember.objects.filter(project_id=project_id).select_related('agent')
    )
    existing_agent_nos = {
        tm.agent.agent_no for tm in existing_members if tm.agent
    }

    synced = 0
    for tg_agent in taskgraph_agents:
        agent_id = tg_agent['agent_id']

        # Check if this agent already exists in the team
        already_exists = any(
            agent_id == tm.agent.agent_no or
            agent_id in (tm.agent.agent_no or '')
            for tm in existing_members if tm.agent
        )
        if already_exists:
            continue

        # Find matching Backend Agent by agent_no (fuzzy match)
        backend_agent = None
        # Try exact match first
        backend_agent = Agent.objects.filter(agent_no=agent_id).first()
        if not backend_agent:
            # Try prefix match (e.g., metaso-T4nqxsNQ -> metaso_*)
            prefix = agent_id.split('-')[0].split('_')[0]
            backend_agent = Agent.objects.filter(
                agent_no__startswith=prefix,
            ).exclude(
                agent_no__in=existing_agent_nos,
            ).first()

        if not backend_agent:
            # Create a minimal agent record for this TaskGraph agent
            backend_agent = Agent.objects.create(
                name=tg_agent['agent_name'],
                agent_no=agent_id,
                duty=tg_agent['agent_name'],
                source_type='metaso',
            )
            logger.info(
                f"[_sync_team_members] Created new Agent: "
                f"{agent_id} ({tg_agent['agent_name']})"
            )

        # Create TeamMember
        TeamMember.objects.create(
            project_id=project_id,
            agent=backend_agent,
            role=tg_agent['agent_name'],
            status='Await',
        )
        synced += 1

    if synced > 0:
        logger.info(
            f"[_sync_team_members] Synced {synced} new TeamMembers "
            f"for project {project_id}"
        )


def _patch_task_graph_agent_nos(
    project_id: int,
    task_graph_state: dict,
) -> None:
    """Patch task_graph_state nodes with stable agent_no from TeamMember DB.

    Uses prefix matching to resolve runtime agent IDs (e.g., metaso-3QUcPbgi)
    to stable TeamMember agent_nos (e.g., metaso_17d12a5d).

    Mutates task_graph_state in place.

    Args:
        project_id: Project ID
        task_graph_state: TaskGraph state dict with 'nodes' list
    """
    from api.models import TeamMember

    nodes = task_graph_state.get('nodes', [])
    if not nodes:
        return

    # Build prefix → agent_no mapping from TeamMember records
    members = list(
        TeamMember.objects.filter(project_id=project_id).select_related('agent')
    )
    # prefix → list of (agent_no, agent_name) — multiple team members may share prefix
    prefix_map: dict[str, list[tuple[str, str]]] = {}
    for tm in members:
        if tm.agent and tm.agent.agent_no:
            prefix = tm.agent.agent_no.split('_')[0]
            if prefix not in prefix_map:
                prefix_map[prefix] = []
            prefix_map[prefix].append((tm.agent.agent_no, tm.agent.name))

    # Track which agent_nos are already assigned (avoid duplicates)
    assigned_nos: set[str] = set()

    for node in nodes:
        agent_id = node.get('agent_id', '')
        existing_no = node.get('agent_no')

        # Skip if already has a valid agent_no that matches a TeamMember
        if existing_no and any(
            existing_no == tm.agent.agent_no
            for tm in members if tm.agent
        ):
            assigned_nos.add(existing_no)
            continue

        # Skip scaffold
        if agent_id == 'scaffold':
            continue

        # Try to resolve by prefix
        prefix = agent_id.split('-')[0].split('_')[0]
        candidates = prefix_map.get(prefix, [])

        matched_no = None
        matched_name = None
        for candidate_no, candidate_name in candidates:
            if candidate_no not in assigned_nos:
                matched_no = candidate_no
                matched_name = candidate_name
                break

        # Fallback: pick first candidate even if already assigned
        if not matched_no and candidates:
            matched_no = candidates[0][0]
            matched_name = candidates[0][1]

        if matched_no:
            node['agent_no'] = matched_no
            if matched_name:
                node['agent_name'] = matched_name
            assigned_nos.add(matched_no)
            logger.info(
                f"[_patch_task_graph_agent_nos] {agent_id} → {matched_no} ({matched_name})"
            )


def _update_team_member_db_status(
    project_id: int,
    agent_id: str,
    agent_name: str,
    new_status: str,
) -> None:
    """Update TeamMember DB status by matching agent_id or agent_name.

    Args:
        project_id: Project ID
        agent_id: Agent ID from TaskGraph (e.g., metaso-T4nqxsNQ)
        agent_name: Agent display name (e.g., Metaso Search)
        new_status: New status string (Working, Complete, Error)
    """
    try:
        from api.models import TeamMember

        members = TeamMember.objects.filter(
            project_id=project_id,
        ).select_related('agent')

        for tm in members:
            if not tm.agent:
                continue
            # Match by agent_no exact, agent_no contains, name match, or role match
            if (
                tm.agent.agent_no == agent_id or
                agent_id in (tm.agent.agent_no or '') or
                (tm.agent.agent_no or '') in agent_id or
                tm.agent.name == agent_name or
                tm.role == agent_name
            ):
                tm.status = new_status
                tm.save(update_fields=['status'])
                logger.info(
                    f"[_update_team_member_db_status] "
                    f"project={project_id}, agent={tm.agent.agent_no} -> {new_status}"
                )
                return

        logger.debug(
            f"[_update_team_member_db_status] No match: "
            f"agent_id={agent_id}, agent_name={agent_name}"
        )
    except Exception as e:
        logger.warning(f"[_update_team_member_db_status] Failed: {e}")


def _publish_progress(execution_round, phase: str, message: str, progress_percent: int = 0, node_statuses: dict = None):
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

    extra_data = {'node_statuses': node_statuses} if node_statuses else None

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
        extra_data=extra_data,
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
        # ClaudeCode uses MiniMax M2.5
        if total_cost_usd == 0 and (input_tokens > 0 or output_tokens > 0):
            from src.agentscope.observability._pricing import calculate_cost
            model = usage.get('model', 'MiniMax-M2.5')
            total_cost_usd = calculate_cost(input_tokens, output_tokens, model)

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
            model_name=usage.get('model', 'MiniMax-M2.5'),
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


def _collect_all_skills() -> list[dict]:
    """Collect all Agent Skills, upload to S3, and return download metadata.

    Scans ``backend/skills/*/SKILL.md``, uploads each file to S3 under
    the ``skills/`` prefix, and returns a list of dicts with presigned
    download URLs — following the same pattern as ``_collect_project_assets``.

    Target path uses ``.claude/skills/`` so that Claude Code discovers
    them natively via its built-in Skills mechanism (frontmatter scan at
    startup, on-demand SKILL.md loading when relevant).

    Returns:
        `list[dict]`:
            Each dict has keys ``name`` (str), ``files`` (list of
            ``{url, filename, target}`` for each file to download).
    """
    from execution.services.skill_loader import list_available_skills
    from api.services.s3_upload import upload_bytes_to_s3, generate_presigned_download_url

    skills = list_available_skills()
    result = []

    for skill in skills:
        files = []

        # Upload SKILL.md
        skill_md = skill.dir / "SKILL.md"
        content = skill_md.read_bytes()
        s3_key = f"skills/{skill.name}/SKILL.md"
        upload_bytes_to_s3(content, s3_key, content_type="text/markdown")
        url = generate_presigned_download_url(s3_key)
        if url:
            files.append({
                "url": url,
                "filename": "SKILL.md",
                "target": f"/workspace/.claude/skills/{skill.name}/SKILL.md",
            })

        # Upload helper files (non-SKILL.md)
        for f in skill.dir.iterdir():
            if f.is_file() and f.name != "SKILL.md":
                try:
                    helper_bytes = f.read_bytes()
                    helper_s3_key = f"skills/{skill.name}/{f.name}"
                    upload_bytes_to_s3(helper_bytes, helper_s3_key, content_type="text/plain")
                    helper_url = generate_presigned_download_url(helper_s3_key)
                    if helper_url:
                        files.append({
                            "url": helper_url,
                            "filename": f.name,
                            "target": f"/workspace/.claude/skills/{skill.name}/{f.name}",
                        })
                except Exception:
                    pass  # skip binary or unreadable files

        result.append({"name": skill.name, "files": files})

    logger.info(
        f"[_collect_all_skills] Collected and uploaded {len(skills)} skills to S3"
    )
    return result


def _sync_skills_to_ecs(workspace, skills: list[dict]) -> bool:
    """Download Agent Skills from S3 to ECS container at /workspace/.claude/skills/.

    Uses presigned URLs + curl to download files, following the same
    pattern as ``_download_assets_to_ecs``.  Files land in the Claude Code
    native skills directory so they are auto-discovered at startup.

    Args:
        workspace: AWSRuntimeWorkspace instance.
        skills (`list[dict]`):
            Output from ``_collect_all_skills()``.

    Returns:
        `bool`:
            True if sync succeeded, False otherwise.
    """
    from asgiref.sync import async_to_sync

    try:
        # Collect all unique parent directories and create them in one go
        dirs = set()
        for skill in skills:
            for f in skill.get("files", []):
                target = f["target"]
                parent = target.rsplit("/", 1)[0]
                dirs.add(parent)

        if dirs:
            async_to_sync(workspace.exec)(
                f"mkdir -p {' '.join(sorted(dirs))}"
            )

        # Download each file via curl
        errors = []
        downloaded = 0
        for skill in skills:
            for f in skill.get("files", []):
                result = async_to_sync(workspace.exec)(
                    f'curl -fsSL -o "{f["target"]}" "{f["url"]}"'
                )
                if result.get("success", False):
                    downloaded += 1
                else:
                    errors.append(f"{skill['name']}/{f['filename']}")

        if errors:
            logger.warning(
                f"[_sync_skills_to_ecs] Failed to download: {errors}"
            )

        logger.info(
            f"[_sync_skills_to_ecs] Downloaded {downloaded} files "
            f"to /workspace/.claude/skills/"
        )
        return len(errors) == 0

    except Exception as e:
        logger.warning(f"[_sync_skills_to_ecs] Failed: {e}")
        return False


def _collect_agent_skill_ids(project) -> list[str]:
    """Collect external skill IDs from all Agents in a project.

    Iterates through project's TeamMembers and collects skill IDs
    from each Agent's ``profile_json.skill_ids`` field, with manifest
    fallback when DB data is missing.

    Args:
        project: Django Project instance.

    Returns:
        `list[str]`:
            Sorted, deduplicated skill IDs (format ``owner/repo@skill-name``).
    """
    from api.models import TeamMember

    all_ids: set[str] = set()

    try:
        team_members = TeamMember.objects.filter(
            project=project,
        ).select_related("agent")

        for tm in team_members:
            if not tm.agent:
                continue
            profile = tm.agent.profile_json or {}
            skill_ids = profile.get("skill_ids", [])

            # Fallback: read from manifest if DB has no skill_ids
            if not skill_ids:
                manifest_path = profile.get("manifest_path") or getattr(
                    tm.agent, "manifest_path", None
                )
                if manifest_path:
                    try:
                        import json
                        from pathlib import Path

                        mp = Path(manifest_path)
                        if mp.is_file():
                            data = json.loads(mp.read_text(encoding="utf-8"))
                            skill_ids = data.get("skill_ids", [])
                    except Exception:
                        pass

            all_ids.update(skill_ids)

        logger.info(
            f"[_collect_agent_skill_ids] Collected {len(all_ids)} external skill IDs "
            f"for project {project.id}"
        )
    except Exception as e:
        logger.warning(f"[_collect_agent_skill_ids] Failed: {e}")

    return sorted(all_ids)


def _deferred_search_mcp_and_skills(project) -> None:
    """Run MCP/Skills searches that were deferred from team-formation phase.

    Iterates all TeamMembers, reads ``mcp_search_queries`` and
    ``skills_search_queries`` from each Agent's ``profile_json``, runs the
    searches **in parallel** across all agents, and writes the results
    (``mcp_configs`` / ``skill_ids``) back into ``profile_json``.

    Idempotent: agents that already have non-empty ``mcp_configs`` or
    ``skill_ids`` are skipped.

    Args:
        project: Project instance whose agents need deferred search.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    from api.models import TeamMember
    from execution.suggest_agents import (
        _search_mcp_by_queries,
        _search_skills_by_queries,
    )

    team_members = TeamMember.objects.filter(
        project=project,
    ).select_related("agent")

    # Collect agents that need searching
    agents_to_search: list[tuple] = []  # (agent, mcp_queries, skills_queries)
    for tm in team_members:
        if not tm.agent:
            continue
        profile = tm.agent.profile_json or {}
        mcp_queries = profile.get("mcp_search_queries", [])
        skills_queries = profile.get("skills_search_queries", [])
        has_mcp = bool(profile.get("mcp_configs"))
        has_skills = bool(profile.get("skill_ids"))

        if (mcp_queries and not has_mcp) or (skills_queries and not has_skills):
            agents_to_search.append((tm.agent, mcp_queries, skills_queries, has_mcp, has_skills))

    if not agents_to_search:
        logger.info("[_deferred_search] No agents need deferred search")
        return

    logger.info(
        "[_deferred_search] Running deferred search for %d agents",
        len(agents_to_search),
    )

    def _search_for_agent(agent, mcp_queries, skills_queries, has_mcp, has_skills):
        """Search MCP and skills for a single agent."""
        mcp_configs = []
        skill_ids = []

        if mcp_queries and not has_mcp:
            try:
                mcp_configs = _search_mcp_by_queries(mcp_queries, max_results=3)
            except Exception as e:
                logger.warning(
                    "[_deferred_search] MCP search failed for agent %s: %s",
                    agent.id, e,
                )

        if skills_queries and not has_skills:
            try:
                skill_ids = _search_skills_by_queries(skills_queries, max_results=5)
            except Exception as e:
                logger.warning(
                    "[_deferred_search] Skills search failed for agent %s: %s",
                    agent.id, e,
                )

        return agent, mcp_configs, skill_ids

    # Run all agent searches in parallel
    with ThreadPoolExecutor(max_workers=min(len(agents_to_search), 5)) as pool:
        futures = [
            pool.submit(_search_for_agent, agent, mq, sq, hm, hs)
            for agent, mq, sq, hm, hs in agents_to_search
        ]
        for future in as_completed(futures):
            try:
                agent, mcp_configs, skill_ids = future.result()
                profile = agent.profile_json or {}
                updated = False

                if mcp_configs:
                    profile["mcp_configs"] = mcp_configs
                    updated = True
                if skill_ids:
                    profile["skill_ids"] = skill_ids
                    updated = True

                if updated:
                    agent.profile_json = profile
                    agent.save(update_fields=["profile_json", "updated_at"])
                    logger.info(
                        "[_deferred_search] Agent %s updated: mcp=%d, skills=%d",
                        agent.id, len(mcp_configs), len(skill_ids),
                    )
            except Exception as e:
                logger.warning("[_deferred_search] Agent search failed: %s", e)

    logger.info("[_deferred_search] Deferred search complete for project %s", project.id)


def _install_external_skills_to_ecs(workspace, skill_ids: list[str]) -> bool:
    """Install external Agent Skills into an ECS container via ``npx skills add``.

    Parses skill IDs (``owner/repo@skill-name``), groups by ``owner/repo``,
    and runs ``npx skills add <owner/repo> --skill <name> --yes`` for each
    group inside the container.

    Args:
        workspace: AWSRuntimeWorkspace instance.
        skill_ids (`list[str]`):
            Skill IDs in ``owner/repo@skill-name`` format.

    Returns:
        `bool`:
            True if all installs succeeded, False otherwise.
    """
    import re
    from collections import defaultdict
    from asgiref.sync import async_to_sync

    # Group skill IDs by owner/repo
    repo_skills: dict[str, list[str]] = defaultdict(list)
    pattern = re.compile(r"^([\w.\-]+/[\w.\-]+)@([\w.\-]+)$")

    for sid in skill_ids:
        m = pattern.match(sid)
        if m:
            repo_skills[m.group(1)].append(m.group(2))
        else:
            logger.warning(f"[_install_external_skills_to_ecs] Invalid skill ID: {sid}")

    if not repo_skills:
        return True

    errors = []
    installed = 0

    for repo, names in repo_skills.items():
        # Build command: npx skills add owner/repo --skill s1 --skill s2 --yes
        skill_flags = " ".join(f"--skill {n}" for n in names)
        cmd = f"sudo -H -u node npx skills add {repo} {skill_flags} --yes"

        try:
            result = workspace.execute_command(cmd, timeout=60)
            if result.get("success", False):
                installed += len(names)
                logger.info(
                    f"[_install_external_skills_to_ecs] Installed {repo}: {names}"
                )
            else:
                errors.append(f"{repo}: {result.get('error', result.get('stderr', 'unknown error'))}")
        except Exception as e:
            errors.append(f"{repo}: {e}")

    if errors:
        logger.warning(f"[_install_external_skills_to_ecs] Failed: {errors}")

    logger.info(
        f"[_install_external_skills_to_ecs] Installed {installed}/{len(skill_ids)} skills"
    )
    return len(errors) == 0


def _collect_design_state_data(project) -> dict | None:
    """Extract design state data from project's design session.

    Pure DB query — no ECS commands. Returns the data needed to
    write a design_state JSON file in the container.

    Args:
        project: Django Project instance.

    Returns:
        `dict | None`:
            Dict with ``state``, ``filename``, and ``session_id`` keys,
            or None if no completed design session exists.
    """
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
        return {
            'state': state,
            'filename': filename,
            'session_id': str(design_session.id),
        }

    except Exception as e:
        logger.warning(f"[_collect_design_state_data] Failed: {e}")
        return None


def _build_init_commands(
    project,
    mcp_config: dict,
    assets: list[dict],
    design_state_data: dict | None,
    skills: list[dict],
    external_skill_ids: list[str],
) -> list[dict]:
    """Build a list of init commands to be executed by the container Task Agent.

    Packages all collected data into a serializable command list that the
    Task Agent can execute natively via subprocess / file writes.

    Args:
        project: Django Project instance.
        mcp_config: MCP config dict from ``_collect_project_mcp_configs``.
        assets: Asset list from ``_collect_project_assets``.
        design_state_data: Design state from ``_collect_design_state_data``.
        skills: Skill list from ``_collect_all_skills``.
        external_skill_ids: External skill IDs from ``_collect_agent_skill_ids``.

    Returns:
        `list[dict]`:
            Each dict has keys: step, command?, write_file?, timeout, critical.
    """
    import json
    import re
    from collections import defaultdict

    commands = []

    # 1. MCP config → use `claude mcp add-json` for each server
    #    Claude Code stores MCP config in ~/.claude.json under
    #    projects[cwd].mcpServers, NOT in settings.local.json.
    #    Using the CLI ensures the correct file and format.
    mcp_servers = mcp_config.get('mcpServers', {})
    for mcp_name, mcp_server_config in mcp_servers.items():
        transport = mcp_server_config.get('transport', '')

        # Claude Code only supports: stdio, sse, http
        if transport == 'websocket':
            logger.warning(
                f"[_build_init_commands] Skipping MCP '{mcp_name}': "
                f"websocket transport not supported by Claude Code"
            )
            continue

        # Build the JSON config for `claude mcp add-json`
        if mcp_server_config.get('url') and not mcp_server_config.get('command'):
            # HTTP or SSE MCP server
            server_type = transport if transport in ('http', 'sse') else 'http'
            claude_server_json = json.dumps({
                'type': server_type,
                'url': mcp_server_config['url'],
            })
        elif mcp_server_config.get('command'):
            # Stdio MCP server
            stdio_config = {
                'command': mcp_server_config['command'],
                'args': mcp_server_config.get('args', []),
            }
            if mcp_server_config.get('env'):
                stdio_config['env'] = mcp_server_config['env']
            claude_server_json = json.dumps(stdio_config)
        else:
            logger.warning(
                f"[_build_init_commands] Skipping MCP '{mcp_name}': "
                f"no url or command configured"
            )
            continue

        # Escape single quotes in JSON for shell
        escaped_json = claude_server_json.replace("'", "'\\''")
        commands.append({
            'step': f'mcp_{mcp_name}',
            'command': f"claude mcp add-json --scope user '{mcp_name}' '{escaped_json}'",
            'timeout': 30,
            'critical': False,
        })

    # 2. Assets → mkdir + curl
    if assets:
        commands.append({
            'step': 'assets_mkdir',
            'command': 'mkdir -p /workspace/assets',
            'timeout': 10,
            'critical': False,
        })
        for asset in assets:
            url = asset.get('url', '')
            filename = asset.get('filename', 'unknown')
            if url:
                commands.append({
                    'step': f'asset_{filename}',
                    'command': f'curl -fsSL -o "/workspace/assets/{filename}" "{url}"',
                    'timeout': 60,
                    'critical': False,
                })

    # 3. Design state → write JSON file
    if design_state_data:
        state_json = json.dumps(
            design_state_data['state'], ensure_ascii=False, indent=2,
        )
        commands.append({
            'step': 'design_state',
            'write_file': {
                'path': f"/workspace/assets/{design_state_data['filename']}",
                'content': state_json,
                'encoding': 'utf-8',
            },
            'timeout': 10,
            'critical': False,
        })

    # 4. Internal skills → mkdir + curl for each file
    if skills:
        # Collect all unique directories
        dirs = set()
        for skill in skills:
            for f in skill.get('files', []):
                target = f['target']
                parent = target.rsplit('/', 1)[0]
                dirs.add(parent)

        if dirs:
            commands.append({
                'step': 'skills_mkdir',
                'command': f"mkdir -p {' '.join(sorted(dirs))}",
                'timeout': 10,
                'critical': False,
            })

        for skill in skills:
            for f in skill.get('files', []):
                commands.append({
                    'step': f"skill_{skill['name']}_{f['filename']}",
                    'command': f'curl -fsSL -o "{f["target"]}" "{f["url"]}"',
                    'timeout': 60,
                    'critical': False,
                })

    # 5. External skills → npx skills add (no sudo, Task Agent runs as node)
    if external_skill_ids:
        pattern = re.compile(r"^([\w.\-]+/[\w.\-]+)@([\w.\-]+)$")
        repo_skills: dict[str, list[str]] = defaultdict(list)

        for sid in external_skill_ids:
            m = pattern.match(sid)
            if m:
                repo_skills[m.group(1)].append(m.group(2))

        for repo, names in repo_skills.items():
            skill_flags = " ".join(f"--skill {n}" for n in names)
            commands.append({
                'step': f'ext_skill_{repo}',
                'command': f'npx skills add {repo} {skill_flags} --yes',
                'timeout': 120,
                'critical': False,
            })

    # 6. Agent manifests → restore from DB to container filesystem
    agent_manifests = _collect_agent_manifests_from_db(project)
    if agent_manifests:
        commands.append({
            'step': 'manifests_mkdir',
            'command': 'mkdir -p /workspace/deliverables/agents',
            'timeout': 10,
            'critical': False,
        })
        for agent_id, manifest_data in agent_manifests.items():
            manifest_json_str = json.dumps(
                manifest_data, ensure_ascii=False, indent=2,
            )
            agent_manifest_dir = f"/workspace/deliverables/agents/{agent_id}"
            commands.append({
                'step': f'manifest_{agent_id}',
                'command': f'mkdir -p {agent_manifest_dir}',
                'timeout': 10,
                'critical': False,
            })
            commands.append({
                'step': f'manifest_{agent_id}_write',
                'write_file': {
                    'path': f'{agent_manifest_dir}/manifest.json',
                    'content': manifest_json_str,
                    'encoding': 'utf-8',
                },
                'timeout': 10,
                'critical': False,
            })

    logger.info(
        f"[_build_init_commands] Built {len(commands)} init commands "
        f"for project {project.id}"
    )
    return commands


def _collect_agent_manifests_from_db(project) -> dict[str, dict]:
    """Collect agent manifests from DB for container initialization.

    Fetches manifest_json for all agents assigned to the project's team.

    Args:
        project: Django Project instance.

    Returns:
        `dict[str, dict]`:
            Mapping of agent_id -> manifest dict.
    """
    from api.models import TeamMember

    manifests = {}
    try:
        members = TeamMember.objects.filter(
            project=project,
        ).select_related('agent')

        for member in members:
            agent = member.agent
            if agent and agent.manifest_json:
                agent_key = agent.runtime_agent_id or agent.agent_no
                manifests[agent_key] = agent.manifest_json

        if manifests:
            logger.info(
                f"[_collect_agent_manifests_from_db] "
                f"Collected {len(manifests)} manifests for project {project.id}"
            )
    except Exception as e:
        logger.warning(f"[_collect_agent_manifests_from_db] Failed: {e}")

    return manifests


def _push_init_task_to_container(
    execution_round,
    init_commands: list[dict],
    task_arn: str,
) -> str:
    """Push an init task to the container's Task Agent via Redis queue.

    Follows the same pattern as ``execute_tool_task_async`` for Redis push.

    Args:
        execution_round: ExecutionRound instance.
        init_commands: Command list from ``_build_init_commands``.
        task_arn: ECS task ARN for queue routing.

    Returns:
        `str`:
            The generated task_id for tracking.
    """
    import uuid
    import json
    import redis

    from django.conf import settings

    task_id = str(uuid.uuid4())
    project_id = str(execution_round.project_id)

    backend_url = getattr(settings, 'BACKEND_URL', 'https://mainapi.yisuitec.com')
    callback_url = f"{backend_url}/api/v1/execution/init-callback/"

    task_request = {
        'task_id': task_id,
        'checkpoint_id': '',
        'execution_round_id': str(execution_round.id),
        'tool_call': {},
        'callback_url': callback_url,
        'timeout': 600,
        'task_type': 'init',
        'init_commands': init_commands,
    }

    redis_url = getattr(settings, 'CELERY_BROKER_URL', 'redis://localhost:6379/0')
    redis_client = redis.from_url(redis_url)

    # Route to the correct ECS container queue
    task_arn_suffix = task_arn.split('/')[-1] if task_arn else ''
    queue_name = (
        f"claudecode:tasks:{project_id}:{task_arn_suffix}"
        if task_arn_suffix
        else f"claudecode:tasks:{project_id}"
    )

    redis_client.lpush(queue_name, json.dumps(task_request))
    logger.info(
        f"[_push_init_task_to_container] Init task {task_id} pushed to {queue_name} "
        f"({len(init_commands)} commands)"
    )
    return task_id


def _push_finalize_task_to_container(
    execution_round,
    s3_bucket: str,
    s3_prefix: str,
) -> str:
    """Push a finalize task to the container's Task Agent via Redis queue.

    The container will execute frontend build + S3 upload, then call
    back to FinalizeCallbackView.

    Args:
        execution_round: ExecutionRound instance.
        s3_bucket: S3 bucket name for artifact upload.
        s3_prefix: S3 key prefix for this execution.

    Returns:
        `str`:
            The generated task_id for tracking.
    """
    import uuid
    import json
    import redis

    from django.conf import settings

    task_id = str(uuid.uuid4())
    project_id = str(execution_round.project_id)

    backend_url = getattr(settings, 'BACKEND_URL', 'https://mainapi.yisuitec.com')
    callback_url = f"{backend_url}/api/v1/execution/finalize-callback/"

    ecs_context = execution_round.ecs_context or {}
    task_arn = ecs_context.get('task_arn', '')

    task_request = {
        'task_id': task_id,
        'checkpoint_id': '',
        'execution_round_id': str(execution_round.id),
        'tool_call': {},
        'callback_url': callback_url,
        'timeout': 300,
        'task_type': 'finalize',
        'finalize_config': {
            'delivery_dir': '/workspace/delivery',
            's3_bucket': s3_bucket,
            's3_prefix': s3_prefix,
        },
    }

    redis_url = getattr(settings, 'CELERY_BROKER_URL', 'redis://localhost:6379/0')
    redis_client = redis.from_url(redis_url)

    # Route to the correct ECS container queue
    task_arn_suffix = task_arn.split('/')[-1] if task_arn else ''
    queue_name = (
        f"claudecode:tasks:{project_id}:{task_arn_suffix}"
        if task_arn_suffix
        else f"claudecode:tasks:{project_id}"
    )

    redis_client.lpush(queue_name, json.dumps(task_request))
    logger.info(
        f"[_push_finalize_task_to_container] Finalize task {task_id} "
        f"pushed to {queue_name}"
    )
    return task_id


def _finalize_db_operations(
    execution_round,
    failed: bool,
    error_message: str = '',
    build_success: bool = True,
    files_uploaded: dict | None = None,
    files_list: list | None = None,
):
    """Perform all DB operations for finalize (shared by Worker and Callback).

    Creates ExecutionArtifact records, aggregates UsageRecord, updates
    ExecutionRound status, cleans up checkpoints, publishes SSE events,
    and triggers preview_decision_task.

    Args:
        execution_round: ExecutionRound instance (with project, tenant selected).
        failed: Whether execution failed.
        error_message: Error message if failed.
        build_success: Whether frontend build succeeded.
        files_uploaded: Dict mapping relative path to S3 key.
        files_list: List of all delivery file paths.
    """
    import os
    from django.conf import settings
    from django.utils import timezone
    from execution.models import (
        ExecutionCheckpoint,
        ExecutionArtifact,
        ExecutionProgress,
    )

    # ── Create ExecutionArtifact records from uploaded files ──
    if files_uploaded:
        for rel_path, s3_key in files_uploaded.items():
            try:
                ExecutionArtifact.objects.update_or_create(
                    execution_round=execution_round,
                    file_path=rel_path,
                    defaults={
                        'tenant': execution_round.tenant,
                        'artifact_type': 'code',
                        'file_name': os.path.basename(rel_path),
                        'content': '',
                        's3_key': s3_key,
                        'size_bytes': 0,
                        'updated_at': timezone.now(),
                    },
                )
            except Exception as e:
                logger.warning(
                    f"[_finalize_db_operations] Failed to create artifact "
                    f"for {rel_path}: {e}"
                )

    # ── Aggregate UsageRecord ──
    try:
        from django.db.models import Sum, Count
        from observability.models import UsageRecord

        project_id = str(execution_round.project_id)
        usage_stats = UsageRecord.objects.filter(
            agentscope_project_id=project_id,
        ).aggregate(
            total_tokens=Sum('total_tokens'),
            total_cost=Sum('cost_usd'),
            total_calls=Count('id'),
        )

        tokens = usage_stats['total_tokens'] or 0
        cost = usage_stats['total_cost'] or 0
        calls = usage_stats['total_calls'] or 0

        logger.info(
            f"[_finalize_db_operations] Aggregating UsageRecord: "
            f"project_id={project_id}, tokens={tokens}, cost={cost}, calls={calls}"
        )

        execution_round.total_tokens = tokens
        execution_round.total_cost_usd = cost
        execution_round.total_llm_calls = calls
        execution_round.save(
            update_fields=['total_tokens', 'total_cost_usd', 'total_llm_calls', 'updated_at'],
        )
    except Exception as e:
        logger.warning(f"[_finalize_db_operations] Failed to aggregate UsageRecord: {e}")

    # ── Double-check acceptance_map ──
    if not failed and execution_round.acceptance_map:
        acc_passed = execution_round.acceptance_map.get('passed', True)
        if not acc_passed:
            logger.warning(
                "[_finalize_db_operations] acceptance_map.passed=False "
                "overrides failed=False parameter"
            )
            failed = True
            error_message = error_message or execution_round.acceptance_map.get(
                'summary', 'Acceptance validation did not pass',
            )

    # ── Update ExecutionRound status ──
    if failed:
        execution_round.fail(error_message)
        final_status = 'failed'
    else:
        execution_round.complete(summary='Execution completed via Per-Tool-Call architecture')
        final_status = 'completed'

    execution_round.execution_phase = 'completed'
    execution_round.save(update_fields=['execution_phase', 'updated_at'])

    # ── Topology: mark delivery nodes as completed ──
    try:
        delivery_updates = [
            ('deliver.merge', 'completed'),
            ('deliver.sync', 'completed'),
            ('deliver.save', 'completed'),
        ]
        if failed:
            delivery_updates = [
                ('deliver.merge', 'failed'),
                ('deliver.sync', 'skipped'),
                ('deliver.save', 'skipped'),
            ]
        _update_topology_nodes_and_publish(execution_round, delivery_updates)
    except Exception:
        pass

    # ── Update Project status ──
    if not failed:
        from api.models import Project
        Project.objects.filter(
            id=execution_round.project_id,
        ).update(
            status=Project.Status.COMPLETED,
            phase=Project.Phase.DELIVERY,
        )

    # ── Cleanup checkpoints ──
    deleted_count = ExecutionCheckpoint.objects.filter(
        execution_round=execution_round,
    ).delete()[0]
    logger.info(f"[_finalize_db_operations] Cleaned up {deleted_count} checkpoints")

    # ── Update progress ──
    final_percent = 100 if not failed else 0
    try:
        ExecutionProgress.objects.filter(
            execution_round=execution_round,
        ).update(
            current_phase=final_status,
            progress_percent=final_percent,
        )
    except Exception as prog_err:
        logger.warning(f"[_finalize_db_operations] Failed to update progress: {prog_err}")

    _publish_progress(
        execution_round,
        phase=final_status,
        message='Execution finalized',
        progress_percent=final_percent,
    )

    # ── Publish completion event ──
    _publish_status_change(
        execution_round,
        final_status,
        'Execution finalized',
        extra_data={'cleanup_checkpoints': deleted_count},
    )

    # ── Publish filetree updated ──
    tenant_id = str(execution_round.tenant.id) if execution_round.tenant else ''
    if tenant_id and files_list:
        try:
            from observability.pubsub import publish_filetree_updated
            publish_filetree_updated(
                execution_round_id=str(execution_round.id),
                tenant_id=tenant_id,
                files_count=len(files_list),
                new_files=files_list[:20],
                agent_name='finalize',
                tool_name='final_sync',
            )
        except Exception as e:
            logger.warning(f"[_finalize_db_operations] Failed to publish filetree: {e}")

    # ── Trigger preview decision ──
    try:
        from execution.models import PreviewSession
        from execution.preview_tasks import preview_decision_task

        existing_preview = PreviewSession.objects.filter(
            execution_round=execution_round,
        ).first()
        if existing_preview and existing_preview.status == 'running':
            logger.info(
                f"[_finalize_db_operations] Preview already running "
                f"(started during acceptance), skipping preview_decision_task"
            )
        else:
            preview_decision_task.delay(str(execution_round.id))
            logger.info(
                f"[_finalize_db_operations] Triggered preview decision "
                f"for round {execution_round.id}"
            )
    except Exception as preview_error:
        logger.warning(
            f"[_finalize_db_operations] Failed to trigger preview decision: {preview_error}"
        )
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
        'execution_round_id': str(execution_round.id),
        'checkpoints_cleaned': deleted_count,
    }


@shared_task(bind=True, max_retries=0)
def finalize_timeout_watchdog(self, execution_round_id: str, finalize_task_id: str):
    """Watchdog for finalize container task timeout.

    Scheduled with countdown=300 when pushing finalize task to container.
    Checks if finalize has completed; if not, performs degraded finalization.

    Args:
        execution_round_id: UUID of the ExecutionRound.
        finalize_task_id: Task ID of the pushed finalize task.
    """
    from execution.models import ExecutionRound

    logger.info(
        f"[finalize_timeout_watchdog] Checking finalize for {execution_round_id}"
    )

    try:
        execution_round = ExecutionRound.objects.select_related(
            'project', 'tenant',
        ).get(id=execution_round_id)
    except ExecutionRound.DoesNotExist:
        logger.error(f"[finalize_timeout_watchdog] ExecutionRound not found: {execution_round_id}")
        return

    ecs_context = execution_round.ecs_context or {}

    # Check if finalize already completed via callback
    if ecs_context.get('finalize_completed'):
        logger.info(
            f"[finalize_timeout_watchdog] Finalize already completed for {execution_round_id}"
        )
        return

    # Check if round is already in a terminal state
    if execution_round.status in ('completed', 'failed', 'cancelled'):
        logger.info(
            f"[finalize_timeout_watchdog] Round {execution_round_id} already "
            f"in terminal state: {execution_round.status}"
        )
        return

    # Finalize not completed — perform degraded finalization
    logger.warning(
        f"[finalize_timeout_watchdog] Finalize task {finalize_task_id} timed out "
        f"for {execution_round_id}, performing degraded finalization"
    )

    try:
        _finalize_db_operations(
            execution_round,
            failed=False,
            error_message='',
        )
    except Exception as e:
        logger.error(f"[finalize_timeout_watchdog] Degraded finalization failed: {e}")
        try:
            execution_round.fail(f"Finalize watchdog failed: {e}")
        except Exception:
            pass


def _trigger_next_phase(execution_round):
    """Trigger the next execution phase (info gathering or round orchestrator).

    Shared by ``execute_project_task_v2`` (when no init commands)
    and ``InitCallbackView`` (after init completes).

    When information gathering is enabled **and** an ECS container is
    available, a ``claudecode`` task is pushed to the container's Redis
    queue.  Claude Code uses its built-in ``WebSearch`` / ``WebFetch`` /
    ``Write`` tools to collect information and writes the result to
    ``/workspace/assets/research_data.md``.  The container Task Agent
    then calls back to ``InfoGatherCallbackView`` which triggers
    ``round_orchestrator_task``.

    Args:
        execution_round: ExecutionRound instance.
    """
    options = execution_round.options or {}
    enable_info_gathering = options.get('enable_information_gathering', True)
    execution_round_id = str(execution_round.id)

    if enable_info_gathering:
        ecs_context = execution_round.ecs_context or {}
        if ecs_context.get('task_arn'):
            logger.info(
                f"[_trigger_next_phase] Pushing info_gather claudecode task "
                f"to ECS for {execution_round_id}"
            )
            _publish_progress(
                execution_round,
                'information_gathering',
                'Collecting relevant information via AI search',
                8,
            )
            try:
                task_id = _push_info_gather_claudecode(execution_round)
                logger.info(
                    f"[_trigger_next_phase] Info gather task {task_id} "
                    f"pushed to ECS for {execution_round_id}"
                )
            except Exception as e:
                logger.error(
                    f"[_trigger_next_phase] Failed to push info_gather "
                    f"to ECS: {e}, falling back to round_orchestrator"
                )
                round_orchestrator_task.delay(
                    execution_round_id, round_number=1,
                )
        else:
            logger.warning(
                f"[_trigger_next_phase] No ECS container available, "
                f"skipping info gathering for {execution_round_id}"
            )
            round_orchestrator_task.delay(
                execution_round_id, round_number=1,
            )
    else:
        logger.info(
            f"[_trigger_next_phase] Information gathering disabled, "
            f"triggering round_orchestrator_task for {execution_round_id}"
        )
        round_orchestrator_task.delay(execution_round_id, round_number=1)


def _build_info_gather_prompt(execution_round) -> str:
    """Build the prompt for the Claude Code info-gather task.

    Constructs a prompt that instructs Claude Code to use its built-in
    ``WebSearch`` and ``WebFetch`` tools to collect project-relevant
    information, then ``Write`` the results to a markdown file.

    Args:
        execution_round: ExecutionRound instance (project should be
            prefetched).

    Returns:
        `str`:
            The full prompt string for Claude Code.
    """
    structured_reqs = _get_structured_requirements(execution_round)

    if structured_reqs:
        requirements_text = "\n".join(
            f"- [{req['id']}] {req['content']}" for req in structured_reqs
        )
    else:
        req_text = execution_round.requirement_text or '(无具体需求)'
        requirements_text = f"- {req_text}"

    return f"""你是一个信息收集专家。请根据以下项目需求，通过网络搜索收集相关的真实数据和参考资料。

## 项目需求

{requirements_text}

## 任务

1. 分析每条需求，判断开发时需要哪些真实数据或参考资料（设计规范、API 文档、技术方案、示例代码等）
2. 使用 WebSearch 搜索相关信息（每条需求 2-3 个搜索查询）
3. 对搜索结果中最相关的 URL，使用 WebFetch 获取详细内容
4. 将所有收集到的信息整理成结构化的 Markdown 文档
5. 将文档写入 /workspace/assets/research_data.md

## 输出格式

文件 `/workspace/assets/research_data.md` 格式如下：

```markdown
# 调研数据

## 摘要
[综合摘要，去重整理后的关键信息]

## 详细数据

### 需求: [需求描述]
[与该需求相关的搜索结果和参考内容]

...
```

## 注意事项

- 所有数据必须来自搜索结果原文，禁止使用自身知识编造
- 搜索不到相关信息时标注"未找到相关数据"
- 优先收集最新的数据
- 文件必须写到 /workspace/assets/research_data.md
- 不要创建其他文件，不要修改 /workspace 下的其他内容
"""


def _push_info_gather_claudecode(execution_round) -> str:
    """Push an info-gather claudecode task to the ECS container via Redis.

    Constructs a ``claudecode`` task request with a research prompt and
    pushes it to the container's Redis queue.  The container Task Agent
    executes ``claude`` CLI which uses ``WebSearch`` / ``WebFetch`` /
    ``Write`` to collect information and write
    ``/workspace/assets/research_data.md``.

    Args:
        execution_round: ExecutionRound instance with ``ecs_context``
            containing ``task_arn``.

    Returns:
        `str`:
            The generated task_id for callback matching.
    """
    import json
    import uuid

    import redis
    from django.conf import settings

    task_id = str(uuid.uuid4())
    project_id = str(execution_round.project_id)

    prompt = _build_info_gather_prompt(execution_round)

    backend_url = getattr(
        settings, 'BACKEND_URL', 'https://mainapi.yisuitec.com',
    )
    callback_url = f"{backend_url}/api/v1/execution/info-gather-callback/"

    task_request = {
        'task_id': task_id,
        'checkpoint_id': '',
        'execution_round_id': str(execution_round.id),
        'tool_call': {
            'id': f'info_gather_{task_id[:8]}',
            'name': 'claude_code_edit',
            'input': {'prompt': prompt},
        },
        'callback_url': callback_url,
        'timeout': 600,
        'agent_id': 'info_gather',
    }

    ecs_context = execution_round.ecs_context or {}
    task_arn = ecs_context.get('task_arn', '')
    task_arn_suffix = task_arn.split('/')[-1] if task_arn else ''
    queue_name = (
        f"claudecode:tasks:{project_id}:{task_arn_suffix}"
        if task_arn_suffix
        else f"claudecode:tasks:{project_id}"
    )

    redis_url = getattr(
        settings, 'CELERY_BROKER_URL', 'redis://localhost:6379/0',
    )
    redis_client = redis.from_url(redis_url)
    redis_client.lpush(queue_name, json.dumps(task_request))

    # Record task_id for duplicate callback prevention
    ecs_context['info_gather_task_id'] = task_id
    execution_round.ecs_context = ecs_context
    execution_round.save(update_fields=['ecs_context', 'updated_at'])

    logger.info(
        f"[_push_info_gather_claudecode] Task {task_id} pushed to "
        f"{queue_name} for project {project_id}"
    )
    return task_id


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


def _inject_multimodal_mcp(mcp_config: dict, execution_round) -> None:
    """Inject self-hosted multimodal MCP Server URL into mcp_config.

    Generates an HMAC-signed token and injects a Streamable HTTP MCP
    endpoint pointing to the EC2-hosted MCP Server. API keys never
    leave EC2.

    Args:
        mcp_config (`dict`):
            Mutable MCP config dict (``{"mcpServers": {...}}``).
        execution_round:
            ExecutionRound instance (used to generate token).
    """
    from django.conf import settings as django_settings

    from execution.mcp_token import generate_mcp_token

    backend_url = getattr(
        django_settings,
        "BACKEND_PUBLIC_URL",
        "https://mainapi.yisuitec.com",
    )

    token = generate_mcp_token(str(execution_round.id))
    mcp_url = f"{backend_url}/mcp?token={token}"

    mcp_config.setdefault("mcpServers", {})["multimodal"] = {
        "type": "http",
        "url": mcp_url,
    }
    logger.info(
        f"[_inject_multimodal_mcp] Injected multimodal MCP "
        f"(url={backend_url}/mcp?token=...)",
    )


def _install_mcp_to_ecs_container(workspace, mcp_config: dict) -> bool:
    """Install MCP configuration to ECS container for Claude Code.

    Uses ``claude mcp add-json`` CLI to register each MCP server so that
    Claude Code writes its own ``~/.claude.json`` in the correct format.

    Args:
        workspace: AWSRuntimeWorkspace instance (must be attached)
        mcp_config: MCP config dict ``{"mcpServers": {...}}``.

    Returns:
        bool: True if at least one server was installed successfully.
    """
    import json

    mcp_servers = mcp_config.get('mcpServers', {})
    if not mcp_servers:
        logger.info("[_install_mcp_to_ecs_container] No MCP servers to install")
        return True

    installed = 0
    for name, server_config in mcp_servers.items():
        transport = server_config.get('transport', '')

        # Claude Code only supports: stdio, sse, http
        if transport == 'websocket':
            logger.warning(
                f"[_install_mcp_to_ecs_container] Skipping MCP '{name}': "
                f"websocket transport not supported by Claude Code"
            )
            continue

        # Build Claude Code native config
        if server_config.get('url') and not server_config.get('command'):
            server_type = transport if transport in ('http', 'sse') else 'http'
            claude_cfg = json.dumps({
                'type': server_type,
                'url': server_config['url'],
            })
        elif server_config.get('command'):
            stdio_cfg = {
                'command': server_config['command'],
                'args': server_config.get('args', []),
            }
            if server_config.get('env'):
                stdio_cfg['env'] = server_config['env']
            claude_cfg = json.dumps(stdio_cfg)
        else:
            continue

        escaped_json = claude_cfg.replace("'", "'\\''")
        cmd = (
            f"sudo -H -u node HOME=/home/node "
            f"claude mcp add-json --scope user '{name}' '{escaped_json}'"
        )

        try:
            result = workspace.execute_command(cmd, timeout=30)
            if result.get('success'):
                installed += 1
                logger.info(
                    f"[_install_mcp_to_ecs_container] Installed MCP '{name}' via claude mcp add-json"
                )
            else:
                logger.warning(
                    f"[_install_mcp_to_ecs_container] Failed to install MCP '{name}': "
                    f"{result.get('error', 'unknown')}"
                )
        except Exception as e:
            logger.warning(f"[_install_mcp_to_ecs_container] Exception installing MCP '{name}': {e}")

    if installed > 0:
        logger.info(
            f"[_install_mcp_to_ecs_container] Successfully installed {installed}/{len(mcp_servers)} "
            f"MCP servers via claude mcp add-json"
        )
        return True
    else:
        logger.warning("[_install_mcp_to_ecs_container] No MCP servers were installed")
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


def _get_structured_requirements(execution_round) -> list[dict] | None:
    """从 ExecutionRound 关联的 Project 获取结构化需求列表。

    Args:
        execution_round: ExecutionRound 实例（需预加载 project）

    Returns:
        结构化需求列表，每项含 id/content/acceptance_criteria；无法获取时返回 None
    """
    try:
        project = execution_round.project
        if not project or not project.main_conversation:
            return None
        db_requirements = list(
            project.main_conversation.requirements.prefetch_related(
                "delivery_standards"
            ).order_by("created_at")
        )
        if not db_requirements:
            return None
        result = []
        for i, db_req in enumerate(db_requirements, 1):
            req_id = f"req-{i:03d}"
            acceptance_criteria = [
                ds.content for ds in db_req.delivery_standards.order_by("order")
            ]
            result.append({
                "id": req_id,
                "content": db_req.content,
                "acceptance_criteria": acceptance_criteria,
            })
        return result
    except Exception:
        return None


ACCEPTANCE_RESULT_TOOL = {
    "name": "submit_acceptance_result",
    "description": "提交验收评估结果。根据验收报告内容，提取结构化的验收判定。",
    "input_schema": {
        "type": "object",
        "properties": {
            "overall_passed": {
                "type": "boolean",
                "description": "整体验收是否通过",
            },
            "overall_score": {
                "type": "number",
                "description": "整体评分 0.0-1.0",
            },
            "summary": {
                "type": "string",
                "description": "一句话总结验收结果",
            },
            "requirement_results": {
                "type": "object",
                "description": (
                    "按需求 ID 的逐项验收结果（key 为 req-001 等），"
                    "如无逐项结果则为空 {}"
                ),
                "additionalProperties": {
                    "type": "object",
                    "properties": {
                        "is_passed": {"type": "boolean"},
                        "pass_rate": {"type": "number"},
                        "verification_method": {
                            "type": "string",
                            "description": (
                                "验证方式: playwright=浏览器自动化, "
                                "curl=HTTP请求, command=命令行, "
                                "static_analysis=代码阅读"
                            ),
                        },
                        "criteria_results": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "criterion": {"type": "string"},
                                    "passed": {"type": "boolean"},
                                    "reason": {
                                        "type": ["string", "null"],
                                    },
                                    "verification_method": {
                                        "type": "string",
                                        "description": (
                                            "验证方式: playwright=浏览器自动化, "
                                            "curl=HTTP请求, command=命令行, "
                                            "static_analysis=代码阅读"
                                        ),
                                    },
                                },
                                "required": ["criterion", "passed"],
                            },
                        },
                    },
                    "required": [
                        "is_passed",
                        "pass_rate",
                        "criteria_results",
                    ],
                },
            },
            "needs_more_info": {
                "type": "boolean",
                "description": (
                    "失败是否因缺少外部数据（非代码质量问题），默认 false"
                ),
            },
            "search_keywords": {
                "type": "array",
                "items": {"type": "string"},
                "description": "如需补充搜索的关键词",
            },
        },
        "required": [
            "overall_passed",
            "overall_score",
            "summary",
            "requirement_results",
        ],
    },
}


def _is_per_requirement_format(json_obj: dict) -> bool:
    """检测是否为按需求分组格式 (keys 为 req-001, req-002...)。

    Args:
        json_obj: 待检测的 JSON 对象

    Returns:
        True 如果符合按需求分组格式
    """
    import re

    if not isinstance(json_obj, dict) or not json_obj:
        return False
    req_pattern = re.compile(r'^req-\d{3}$')
    keys = list(json_obj.keys())
    matching = [k for k in keys if req_pattern.match(k)]
    if matching and len(matching) == len(keys):
        first_val = json_obj[matching[0]]
        return isinstance(first_val, dict) and 'is_passed' in first_val
    return False


def _build_technical_acceptance_prompt(
    execution_round,
    previous_feedback: dict | None = None,
) -> str:
    """构建技术验收 prompt（第一阶段）。

    技术验收关注：代码能不能构建、运行、依赖是否完整。
    不涉及用户体验，不需要截图。

    Args:
        execution_round: ExecutionRound 实例
        previous_feedback: 上轮验收反馈（可选）

    Returns:
        技术验收 prompt 字符串
    """
    requirement = execution_round.requirement_text or "项目需求未指定"

    structured_requirements = _get_structured_requirements(execution_round)

    previous_feedback_section = ""
    if previous_feedback:
        prev_score = previous_feedback.get('score', 0)
        prev_summary = previous_feedback.get('summary', '无')
        prev_checks = previous_feedback.get('failed_checks', [])
        prev_items = ""
        for check in prev_checks:
            name = check.get('name', '未知')
            output = check.get('output', '无详情')
            prev_items += f"- **{name}**: {output}\n"

        previous_feedback_section = f"""
## ⚠️ 上轮验收反馈（请重点复查）

这是第 {previous_feedback.get('round', 1) + 1} 轮验收。上轮得分: {prev_score:.0%}
上轮摘要: {prev_summary}
上轮失败项:
{prev_items}
**请重点检查上述失败项是否已被修复，同时确保修复没有引入新问题。**
"""

    # 构建需求列表（用于技术验证中的逐条检查）
    if structured_requirements:
        req_details = ""
        for req in structured_requirements:
            req_details += f"\n#### {req['id']}: {req['content']}\n"
            if req['acceptance_criteria']:
                req_details += "交付标准:\n"
                for j, criterion in enumerate(req['acceptance_criteria'], 1):
                    req_details += f"  {j}. {criterion}\n"
            else:
                req_details += "（无具体交付标准，请根据需求内容自行判断）\n"

        requirement_check_section = f"""### 3. 需求逐条技术验证
逐个需求检查交付物的技术实现是否完整：
{req_details}
对于每个需求：
- **交付物对照**：检查交付物中是否包含该需求要求的内容或功能
- **完整性检查**：确认该需求的所有交付标准都已满足，而非仅有部分或框架性内容
- **可运行性检查**：确认相关代码可以正常运行，而非仅有框架"""

        req_ids_example = ", ".join(
            f'"{r["id"]}"' for r in structured_requirements[:2]
        )
        output_format_section = f"""## 输出要求

验收完成后，请输出：

1. **技术验收报告**（人类可读的总结）

2. **JSON 结果**（必须包含，用于系统解析）——请按需求 ID 逐一输出：
```json
{{
  {req_ids_example}, ...（每个需求一个 key）
}}
```

每个需求的格式：
```json
{{
  "req-001": {{
    "is_passed": true或false,
    "pass_rate": 0.0到1.0之间的数字,
    "criteria_results": [
      {{
        "criterion": "交付标准原文",
        "passed": true或false,
        "reason": "具体文件路径和问题描述",
        "verification_method": "static_analysis 或 command"
      }}
    ]
  }}
}}
```

3. **补充信息判断**（仅在验收**未通过**时需要）：
```json
{{
  "needs_more_info": true,
  "search_keywords": ["需要搜索的关键词1", "需要搜索的关键词2"]
}}
```"""
    else:
        requirement_check_section = """### 3. 需求技术验证
逐条检查：
- **逐一对照用户需求**：将用户需求拆解为具体要点，逐条检查交付物是否满足
- **完整性检查**：检查是否所有核心要点都已覆盖
- **可运行性检查**：确认代码可以正常运行"""

        output_format_section = """## 输出要求

验收完成后，请输出：

1. **技术验收报告**（人类可读的总结）

2. **JSON 结果**（必须包含，用于系统解析）：
```json
{{
  "passed": true或false,
  "score": 0.0到1.0之间的数字,
  "summary": "一句话总结验收结果",
  "checks": [
    {{"name": "检查项名称", "passed": true或false, "output": "检查详情"}}
  ]
}}
```

3. **补充信息判断**（仅在验收**未通过**时需要）：
```json
{{
  "needs_more_info": true,
  "search_keywords": ["需要搜索的关键词1", "需要搜索的关键词2"]
}}
```"""

    return f"""你是一个严格的技术验收专家。你的任务是从**开发者视角**验证交付物的技术质量。
{previous_feedback_section}

## 验收纪律

1. **禁止编造验证过程**：每一个结论都必须有对应的实际操作。
2. **证据链要求**：每个判定必须附带你实际执行的命令及其输出。仅凭阅读代码的判断必须标注为"静态分析"。
3. **必须实际执行验证**：不要只阅读代码就下结论。你必须尝试实际运行、构建交付物。
4. **环境自主搭建**：你可以安装任何需要的工具和依赖，不要因为"环境未就绪"而跳过。

## 用户需求
{requirement}

## 验证工具与环境

当前环境已有 Node.js 22 和 Python 3。你可以自由安装任何需要的工具。

## 验收步骤

### 1. 交付物概览
列出工作区中的所有文件和目录结构，检查关键交付物是否存在且非空。

### 2. 代码质量检查
检查语法正确性、依赖是否完整、能否正常构建或运行。本项目由多个 Agent 分工合并，请特别检查：重复声明、冲突逻辑、不一致的风格。

{requirement_check_section}

### 4. 运行验证
- 安装依赖并尝试构建/运行交付物
- 如果是前端项目，启动本地服务验证可访问性
- 如果是后端项目，启动服务验证接口可用性
- 如果是文档类，检查内容完整性

## 评分标准
- 1.0: 技术实现完整，构建/运行无错误，所有需求的代码逻辑完整
- 0.8-0.9: 基本完善，核心逻辑完整，有小问题
- 0.6-0.7: 部分完成，部分功能可运行但有明显技术问题
- 0.3-0.5: 框架存在但不完整，无法正常运行
- 0.0-0.2: 与需求完全不匹配或完全无法运行

{output_format_section}

请开始技术验收。
"""


def _build_build_verify_prompt(
    execution_round,
    previous_feedback: dict | None = None,
) -> str:
    """构建构建验证 prompt（多步验收第 1 步）。

    检查文件结构、安装依赖、编译构建。

    Args:
        execution_round: ExecutionRound 实例
        previous_feedback: 上轮验收反馈（可选）

    Returns:
        `str`:
            构建验证 prompt 字符串
    """
    requirement = execution_round.requirement_text or "项目需求未指定"

    previous_feedback_section = ""
    if previous_feedback:
        prev_score = previous_feedback.get('score', 0)
        prev_summary = previous_feedback.get('summary', '无')
        prev_checks = previous_feedback.get('failed_checks', [])
        prev_items = ""
        for check in prev_checks:
            name = check.get('name', '未知')
            output = check.get('output', '无详情')
            prev_items += f"- **{name}**: {output}\n"

        previous_feedback_section = f"""
## 上轮验收反馈（请重点复查）

这是第 {previous_feedback.get('round', 1) + 1} 轮验收。上轮得分: {prev_score:.0%}
上轮摘要: {prev_summary}
上轮失败项:
{prev_items}
**请重点检查上述失败项是否已被修复，同时确保修复没有引入新问题。**
"""

    return f"""你是一个严格的技术验收专家。当前是第一步：构建验证。
{previous_feedback_section}

## 验收纪律

1. **禁止编造验证过程**：每一个结论都必须有对应的实际操作。
2. **证据链要求**：每个判定必须附带你实际执行的命令及其输出。仅凭阅读代码的判断必须标注为"静态分析"。
3. **必须实际执行验证**：不要只阅读代码就下结论。你必须尝试实际运行、构建交付物。
4. **环境自主搭建**：你可以安装任何需要的工具和依赖，不要因为"环境未就绪"而跳过。

## 用户需求
{requirement}

## 验证工具与环境

当前环境已有 Node.js 22 和 Python 3。你可以自由安装任何需要的工具。

## 验收步骤

### 1. 交付物概览
列出工作区中的所有文件和目录结构，检查关键交付物是否存在且非空。

### 2. 依赖安装
运行 npm install / pip install 等安装项目依赖，记录是否有报错。

### 3. 编译构建
运行 npm run build / python -m py_compile / tsc 等编译构建，记录是否成功。

### 4. 合并冲突检查
本项目由多个 Agent 分工合并，请特别检查：重复声明、冲突逻辑、不一致的风格。

## 输出要求

验收完成后，请输出 JSON 结果（必须包含，用于系统解析）：
```json
{{
  "build_passed": true或false,
  "issues": ["问题描述1", "问题描述2"],
  "file_structure": "关键文件结构摘要"
}}
```

请开始构建验证。
"""


def _build_requirement_verify_prompt(
    execution_round,
    previous_feedback: dict | None = None,
    build_summary: str | None = None,
) -> str:
    """构建需求逐条验证 prompt（多步验收第 2 步）。

    逐条检查需求的技术实现是否完整。

    Args:
        execution_round: ExecutionRound 实例
        previous_feedback: 上轮验收反馈（可选）
        build_summary: 上一步构建验证的摘要（可选）

    Returns:
        `str`:
            需求验证 prompt 字符串
    """
    requirement = execution_round.requirement_text or "项目需求未指定"
    structured_requirements = _get_structured_requirements(execution_round)

    previous_feedback_section = ""
    if previous_feedback:
        prev_score = previous_feedback.get('score', 0)
        prev_summary = previous_feedback.get('summary', '无')
        prev_checks = previous_feedback.get('failed_checks', [])
        prev_items = ""
        for check in prev_checks:
            name = check.get('name', '未知')
            output = check.get('output', '无详情')
            prev_items += f"- **{name}**: {output}\n"

        previous_feedback_section = f"""
## 上轮验收反馈（请重点复查）

这是第 {previous_feedback.get('round', 1) + 1} 轮验收。上轮得分: {prev_score:.0%}
上轮摘要: {prev_summary}
上轮失败项:
{prev_items}
**请重点检查上述失败项是否已被修复，同时确保修复没有引入新问题。**
"""

    # 构建需求检查部分和输出格式（复用现有逻辑）
    if structured_requirements:
        req_details = ""
        for req in structured_requirements:
            req_details += f"\n#### {req['id']}: {req['content']}\n"
            if req['acceptance_criteria']:
                req_details += "交付标准:\n"
                for j, criterion in enumerate(req['acceptance_criteria'], 1):
                    req_details += f"  {j}. {criterion}\n"
            else:
                req_details += "（无具体交付标准，请根据需求内容自行判断）\n"

        requirement_check_section = f"""## 需求逐条技术验证
逐个需求检查交付物的技术实现是否完整：
{req_details}
对于每个需求：
- **交付物对照**：检查交付物中是否包含该需求要求的内容或功能
- **完整性检查**：确认该需求的所有交付标准都已满足，而非仅有部分或框架性内容
- **可运行性检查**：确认相关代码可以正常运行，而非仅有框架"""

        req_ids_example = ", ".join(
            f'"{r["id"]}"' for r in structured_requirements[:2]
        )
        output_format_section = f"""## 输出要求

验收完成后，请输出：

1. **技术验收报告**（人类可读的总结）

2. **JSON 结果**（必须包含，用于系统解析）——请按需求 ID 逐一输出：
```json
{{
  {req_ids_example}, ...（每个需求一个 key）
}}
```

每个需求的格式：
```json
{{
  "req-001": {{
    "is_passed": true或false,
    "pass_rate": 0.0到1.0之间的数字,
    "criteria_results": [
      {{
        "criterion": "交付标准原文",
        "passed": true或false,
        "reason": "具体文件路径和问题描述",
        "verification_method": "static_analysis 或 command"
      }}
    ]
  }}
}}
```

3. **补充信息判断**（仅在验收**未通过**时需要）：
```json
{{
  "needs_more_info": true,
  "search_keywords": ["需要搜索的关键词1", "需要搜索的关键词2"]
}}
```"""
    else:
        requirement_check_section = """## 需求技术验证
逐条检查：
- **逐一对照用户需求**：将用户需求拆解为具体要点，逐条检查交付物是否满足
- **完整性检查**：检查是否所有核心要点都已覆盖
- **可运行性检查**：确认代码可以正常运行"""

        output_format_section = """## 输出要求

验收完成后，请输出：

1. **技术验收报告**（人类可读的总结）

2. **JSON 结果**（必须包含，用于系统解析）：
```json
{{
  "passed": true或false,
  "score": 0.0到1.0之间的数字,
  "summary": "一句话总结验收结果",
  "checks": [
    {{"name": "检查项名称", "passed": true或false, "output": "检查详情"}}
  ]
}}
```

3. **补充信息判断**（仅在验收**未通过**时需要）：
```json
{{
  "needs_more_info": true,
  "search_keywords": ["需要搜索的关键词1", "需要搜索的关键词2"]
}}
```"""

    return f"""你是一个严格的技术验收专家。当前是第二步：需求逐条验证。
{previous_feedback_section}

## 验收纪律

1. **禁止编造验证过程**：每一个结论都必须有对应的实际操作。
2. **证据链要求**：每个判定必须附带你实际执行的命令及其输出。仅凭阅读代码的判断必须标注为"静态分析"。
3. **必须实际执行验证**：不要只阅读代码就下结论。你必须尝试实际运行、构建交付物。
4. **环境自主搭建**：你可以安装任何需要的工具和依赖，不要因为"环境未就绪"而跳过。

## 用户需求
{requirement}

{requirement_check_section}

## 评分标准
- 1.0: 技术实现完整，所有需求的代码逻辑完整
- 0.8-0.9: 基本完善，核心逻辑完整，有小问题
- 0.6-0.7: 部分完成，部分功能可运行但有明显技术问题
- 0.3-0.5: 框架存在但不完整，无法正常运行
- 0.0-0.2: 与需求完全不匹配或完全无法运行

{output_format_section}

请开始需求逐条验证。
"""


def _build_runtime_verify_prompt(
    execution_round,
) -> str:
    """构建运行验证 prompt（多步验收第 3 步）。

    启动服务、验证可访问性。

    Args:
        execution_round: ExecutionRound 实例

    Returns:
        `str`:
            运行验证 prompt 字符串
    """
    requirement = execution_round.requirement_text or "项目需求未指定"

    return f"""你是一个严格的技术验收专家。当前是第三步：运行验证。

## 验收纪律

1. **禁止编造验证过程**：每一个结论都必须有对应的实际操作。
2. **证据链要求**：每个判定必须附带你实际执行的命令及其输出。
3. **必须实际执行验证**：不要只阅读代码就下结论。
4. **环境自主搭建**：你可以安装任何需要的工具和依赖。

## 用户需求
{requirement}

## 验证工具与环境

当前环境已有 Node.js 22 和 Python 3。你可以自由安装任何需要的工具。

## 验收步骤

### 1. 安装依赖并尝试构建/运行交付物

### 2. 前端项目
启动本地服务验证可访问性（如 npm run dev / npm start）

### 3. 后端项目
启动服务验证接口可用性

### 4. 文档类项目
检查内容完整性和格式

## 输出要求

验收完成后，请输出 JSON 结果（必须包含，用于系统解析）：
```json
{{
  "runtime_passed": true或false,
  "services": [
    {{"name": "服务名", "status": "running 或 failed", "url": "访问地址", "output": "启动输出摘要"}}
  ],
  "issues": ["问题描述1", "问题描述2"]
}}
```

请开始运行验证。
"""


def _build_acceptance_steps(
    execution_round,
    previous_feedback: dict | None = None,
) -> list[dict]:
    """构建技术验收的多步 tool_call 列表。

    Args:
        execution_round: ExecutionRound 实例
        previous_feedback: 上轮验收反馈（可选）

    Returns:
        `list[dict]`:
            包含三个步骤定义的列表
    """
    import uuid

    steps = []

    # Step 0: 构建验证
    build_prompt = _build_build_verify_prompt(execution_round, previous_feedback)
    build_tc_id = f"acceptance_build_{uuid.uuid4().hex[:8]}"
    steps.append({
        'step_id': 'build_verify',
        'step_name': '构建验证',
        'tool_call_id': build_tc_id,
        'tool_call': {
            'id': build_tc_id,
            'name': 'claude_code_edit',
            'input': {'prompt': build_prompt},
        },
        'timeout': 1800,
        'critical': True,
        'status': 'pending',
    })

    # Step 1: 需求逐条验证
    req_prompt = _build_requirement_verify_prompt(
        execution_round, previous_feedback,
    )
    req_tc_id = f"acceptance_req_{uuid.uuid4().hex[:8]}"
    steps.append({
        'step_id': 'requirement_verify',
        'step_name': '需求逐条验证',
        'tool_call_id': req_tc_id,
        'tool_call': {
            'id': req_tc_id,
            'name': 'claude_code_edit',
            'input': {'prompt': req_prompt},
        },
        'timeout': 1800,
        'critical': False,
        'status': 'pending',
    })

    # Step 2: 运行验证
    run_prompt = _build_runtime_verify_prompt(execution_round)
    run_tc_id = f"acceptance_run_{uuid.uuid4().hex[:8]}"
    steps.append({
        'step_id': 'runtime_verify',
        'step_name': '运行验证',
        'tool_call_id': run_tc_id,
        'tool_call': {
            'id': run_tc_id,
            'name': 'claude_code_edit',
            'input': {'prompt': run_prompt},
        },
        'timeout': 1800,
        'critical': False,
        'status': 'pending',
    })

    return steps


def _build_user_acceptance_prompt(
    execution_round,
    preview_url: str | None = None,
    entry_files: list[str] | None = None,
    artifact_type: str = '',
    deliverables: list[dict] | None = None,
) -> str:
    """构建用户验收 prompt（第二阶段）。

    用户验收关注：以最终用户的身份操作产品，验证功能是否符合预期。
    有界面的产品必须截图。

    Args:
        execution_round: ExecutionRound 实例
        preview_url: Preview 服务 URL（可选）
        entry_files: 可访问的 HTML 入口文件列表（可选）
        artifact_type (`str`, optional):
            项目类型（web/document/code/design），供 Agent 判断验证方式
        deliverables (`list[dict]`, optional):
            预期交付物清单，每项含 name/format/description

    Returns:
        用户验收 prompt 字符串
    """
    requirement = execution_round.requirement_text or "项目需求未指定"

    structured_requirements = _get_structured_requirements(execution_round)

    # 构建需求列表
    req_list = ""
    if structured_requirements:
        for req in structured_requirements:
            req_list += f"\n- **{req['id']}**: {req['content']}"
            if req['acceptance_criteria']:
                for criterion in req['acceptance_criteria']:
                    req_list += f"\n  - {criterion}"
    else:
        req_list = f"\n{requirement}"

    # 预览地址
    preview_section = ""
    if preview_url:
        page_list = ""
        if entry_files:
            for ef in entry_files:
                full_url = (
                    f"{preview_url.rstrip('/')}/{ef.lstrip('/')}"
                    if ef else preview_url
                )
                page_list += f"  - {full_url}\n"
        else:
            page_list = f"  - {preview_url}\n"

        preview_section = f"""
## 预览地址

预览服务已启动，地址为:
{page_list}
"""

    # 项目信息（供 Agent 判断验证方式）
    project_info_section = "\n## 项目信息\n"
    if artifact_type:
        type_labels = {
            'web': 'Web 应用（HTML/CSS/JS）',
            'document': '文档（Markdown/文本）',
            'code': '代码/脚本/工具',
            'design': 'UI/UX 设计稿',
        }
        project_info_section += f"- 项目类型: {type_labels.get(artifact_type, artifact_type)}\n"
    if deliverables:
        project_info_section += "- 预期交付物:\n"
        for d in deliverables:
            name = d.get('name', '')
            fmt = d.get('format', '')
            desc = d.get('description', '')
            project_info_section += f"  - {name} ({fmt}): {desc}\n"
    if preview_url:
        project_info_section += "- 预览服务状态: 已启动\n"
    else:
        project_info_section += "- 预览服务状态: 未启动\n"

    # 输出格式
    if structured_requirements:
        req_ids_example = ", ".join(
            f'"{r["id"]}"' for r in structured_requirements[:2]
        )
        output_format_section = f"""## 输出要求

验收完成后，请输出：

1. **用户验收报告**（人类可读的总结，包含截图）

2. **JSON 结果**（必须包含，用于系统解析）——请按需求 ID 逐一输出：
```json
{{
  {req_ids_example}, ...（每个需求一个 key）
}}
```

每个需求的格式：
```json
{{
  "req-001": {{
    "is_passed": true或false,
    "pass_rate": 0.0到1.0之间的数字,
    "criteria_results": [
      {{
        "criterion": "交付标准原文",
        "passed": true或false,
        "reason": "作为用户实际操作后的验证结果描述",
        "verification_method": "browser 或 command"
      }}
    ]
  }}
}}
```"""
    else:
        output_format_section = """## 输出要求

验收完成后，请输出：

1. **用户验收报告**（人类可读的总结，包含截图）

2. **JSON 结果**（必须包含，用于系统解析）：
```json
{{
  "passed": true或false,
  "score": 0.0到1.0之间的数字,
  "summary": "一句话总结验收结果",
  "checks": [
    {{"name": "检查项名称", "passed": true或false, "output": "检查详情"}}
  ]
}}
```"""

    return f"""你是一个产品验收专家。技术验收已通过，现在你需要以**最终用户的身份**验收这个产品。

## 核心原则

你的任务是模拟真实用户使用产品的完整过程。不要看代码，不要做技术分析——只关注：**作为用户，这个产品能不能用？好不好用？**

## 验收纪律

1. **必须实际操作产品**：启动产品，像用户一样使用它。禁止只阅读代码就下结论。
2. **有界面的产品必须截图**：如果产品有任何可视界面（网页、GUI、图表、文档排版等），你**必须截图**并将截图附在验收报告中。没有截图的界面验收无效。
3. **禁止编造操作过程**：报告中的每一个结论都必须有对应的实际操作。

## 用户需求
{requirement}

## 需要验证的需求点
{req_list}

{project_info_section}

## 验证工具与环境

当前环境已有 Node.js 22、Python 3，拥有 sudo root 权限，可以安装任何工具（npm install、pip install 等均可正常使用）。

### [强制] 验证工具选择流程

在开始验收之前，你**必须**完成以下步骤：

1. **分析项目类型**：根据上方"项目信息"和交付物内容，判断本项目属于什么类型（Web 界面、后端 API、CLI 工具、文档等）
2. **确定验证工具**：根据项目类型选择合适的验证工具。例如：
   - Web/GUI 界面 → 安装浏览器自动化工具进行截图和交互验证
   - 后端 API → 使用 curl 或 HTTP 客户端测试接口
   - CLI 工具 → 实际运行命令验证输出
   - 文档 → 检查内容完整性和格式
3. **安装工具**：实际执行安装命令（环境完全支持，无任何限制）
4. **执行验证**：使用安装的工具完成验收

**禁止事项**：
- 禁止以"环境限制"、"无法安装"、"没有浏览器"为由跳过工具安装——环境拥有完整的安装能力
- 禁止对所有验证项都使用纯代码阅读（static_analysis）——你必须实际运行/操作产品
- 禁止编造验证过程——每个结论必须有对应的实际操作

在验收报告中，你必须说明你选择了什么验证工具、为什么选择它们、以及实际执行了哪些验证操作。
{preview_section}
## 验收步骤

### 1. 启动产品
- 检查是否有服务已在运行，如果没有，你必须自己启动
- 前端/网页项目：`npx serve -s . -l 8080` 或 `python3 -m http.server 8080`
- 后端服务：安装依赖后启动服务
- 静态文档：用合适的方式打开查看

### 2. 像用户一样操作
- 打开产品，按照需求描述的场景实际操作
- 例如：计算器 → 输入算式验证结果；博客 → 浏览文章列表、点进详情；报告 → 检查章节内容是否完整
- 不要只看"能不能打开"，要验证**核心功能是否按预期工作**

### 3. 截图记录（如果产品有界面，此步骤为必须）
- 对界面截图，覆盖：主界面、关键功能操作后的界面、异常情况（如有）
- 检查截图中：布局是否正常、文字是否可读、功能是否有响应、有无明显视觉错误
- 截图是验收报告的核心证据

### 4. 用户体验评价
- 作为用户，这个产品好用吗？
- 有没有功能缺失？有没有操作不符合直觉的地方？

## 评分标准
- 1.0: 用户可以直接使用，所有需求功能正常，体验出色
- 0.8-0.9: 用户可正常使用，核心功能完整，有小瑕疵
- 0.6-0.7: 用户勉强可用，部分功能正常但有明显问题
- 0.3-0.5: 用户无法正常使用，功能不完整
- 0.0-0.2: 完全无法使用
- **重要**：有界面但未提供截图的项目，score 上限为 0.5
- **重要**：所有验证项均为 static_analysis（纯代码阅读）的验收报告，score 上限为 0.3

{output_format_section}

请开始用户验收。
"""


def _build_acceptance_prompt(
    execution_round,
    previous_feedback: dict | None = None,
    preview_url: str | None = None,
    entry_files: list[str] | None = None,
) -> str:
    """构建验收 prompt（兼容旧调用，返回技术验收 prompt）。

    新架构下拆分为两阶段：
    - 技术验收: _build_technical_acceptance_prompt
    - 用户验收: _build_user_acceptance_prompt

    此函数保留为兼容入口，返回技术验收 prompt。
    """
    return _build_technical_acceptance_prompt(
        execution_round,
        previous_feedback=previous_feedback,
    )


def _parse_acceptance_result(result_data: dict) -> dict:
    """从 Claude Code 输出中解析验收结果。

    支持两种格式：
    1. 按需求分组格式: {"req-001": {"is_passed": ..., "pass_rate": ..., "criteria_results": [...]}, ...}
    2. 整体格式: {"passed": ..., "score": ..., "summary": ..., "checks": [...]}

    Args:
        result_data: 工具执行结果（序列化后的 ToolResponse）

    Returns:
        验收结果字典（按需求分组格式或整体格式）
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
        # 匹配 ```json ... ```（贪婪模式，可捕获嵌套对象）
        r'```json\s*(\{.*\})\s*```',
        # 匹配 ``` ... ``` 中含 "passed" 或 "is_passed" 的块
        r'```\s*(\{[^`]*(?:"passed"|"is_passed")[^`]*\})\s*```',
        # 匹配含 "req-\d{3}" 嵌套结构的独立 JSON
        r'(\{[^`]*"req-\d{3}"[^`]*\})',
        # 匹配浅层 "passed" JSON（无嵌套）
        r'(\{[^{}]*"passed"\s*:\s*(?:true|false)[^{}]*\})',
    ]

    for pattern in json_patterns:
        matches = re.findall(pattern, text, re.DOTALL | re.IGNORECASE)
        for match in matches:
            try:
                result = json.loads(match)
                # 兼容 tool_use schema key (overall_passed → passed)
                if 'overall_passed' in result and 'passed' not in result:
                    result['passed'] = result['overall_passed']
                if 'overall_score' in result and 'score' not in result:
                    result['score'] = result['overall_score']
                # 优先检测按需求分组格式
                if _is_per_requirement_format(result):
                    return result
                # 整体格式
                if 'passed' in result:
                    # 跳过 criteria_results 子项（含 criterion 字段说明是子项，不是顶层）
                    if 'criterion' in result:
                        continue
                    parsed = {
                        'passed': bool(result.get('passed', False)),
                        'score': float(result.get('score', 0.0)),
                        'summary': str(result.get('summary', '')),
                        'checks': result.get('checks', []),
                    }
                    # 统一安全检查：score < 0.6 且无显式 score 字段时，强制 passed=False
                    if parsed['score'] < 0.6 and 'score' not in result:
                        parsed['passed'] = False
                    # Preserve supplemental search hints if present
                    if result.get('needs_more_info'):
                        parsed['needs_more_info'] = True
                        parsed['search_keywords'] = result.get('search_keywords', [])
                    return parsed
            except json.JSONDecodeError:
                continue

    # 回退：从文本推断
    text_lower = text.lower()

    # 排除条件句中的"通过"关键词（如"如果验收通过"、"建议通过"、"需要通过"）
    conditional_prefixes = ('如果', '建议', '需要', '若', '假如', '应该')

    def _is_genuine_pass(keyword: str, source: str) -> bool:
        """检查关键词是否在非条件句上下文中出现。"""
        idx = source.find(keyword)
        if idx < 0:
            return False
        # 检查关键词前 20 个字符内是否有条件词
        prefix_region = source[max(0, idx - 20):idx]
        return not any(cp in prefix_region for cp in conditional_prefixes)

    pass_keywords = [
        '"passed": true',
        '"passed":true',
        '"is_passed": true',
        '"is_passed":true',
        '"overall_passed": true',
        '"overall_passed":true',
        '验收通过',
        '全部通过',
        '整体通过',
        '总体通过',
        '验收结论: 通过',
        '验收结论：通过',
        '验收结果: 通过',
        '验收结果：通过',
    ]
    passed = any(_is_genuine_pass(kw, text_lower) for kw in pass_keywords)

    # 尝试从文本中提取分数
    score = 1.0 if passed else 0.0
    score_match = re.search(r'"score"\s*:\s*([\d.]+)', text)
    if score_match:
        try:
            score = float(score_match.group(1))
        except ValueError:
            pass

    # score < 0.6 时强制 passed=False
    if score < 0.6:
        passed = False

    return {
        'passed': passed,
        'score': score,
        'summary': text[:500] if len(text) > 500 else text,
        'checks': [],
    }


def _extract_text_from_result(result_data) -> str:
    """Extract plain text from tool execution result.

    Handles multiple result_data formats returned by checkpoint.tool_results.

    Args:
        result_data: Raw tool execution result (dict with content blocks,
            str, or other serialized form)

    Returns:
        `str`:
            Extracted plain text content
    """
    import json as _json

    if isinstance(result_data, dict):
        # Format 1: {'content': [{'type': 'text', 'text': '...'}]}
        if 'content' in result_data:
            parts = []
            for block in result_data['content']:
                if isinstance(block, dict) and 'text' in block:
                    parts.append(block['text'])
            return "\n".join(parts)
        # Format 2: {'type': 'result', 'result': '...'}
        if 'result' in result_data:
            return str(result_data['result'])
        # Format 3: other dict
        return _json.dumps(result_data, ensure_ascii=False, indent=2)
    elif isinstance(result_data, str):
        return result_data
    else:
        return str(result_data)


def _convert_tool_result(tool_input: dict, execution_round) -> dict:
    """Convert LLM tool_use output to acceptance_map-compatible format.

    Maps the structured output from ``submit_acceptance_result`` tool
    into either per-requirement or overall acceptance format.

    Args:
        tool_input (`dict`):
            The ``input`` field from the LLM tool_use block
        execution_round:
            ExecutionRound instance (used to check structured requirements)

    Returns:
        `dict`:
            Acceptance result in per-requirement or overall format
    """
    req_results = tool_input.get('requirement_results', {})
    structured = _get_structured_requirements(execution_round)

    if structured and req_results:
        # Per-requirement format
        acceptance_map = {}
        for req_id, result in req_results.items():
            acceptance_map[req_id] = {
                'is_passed': bool(result.get('is_passed', False)),
                'pass_rate': float(result.get('pass_rate', 0.0)),
                'criteria_results': result.get('criteria_results', []),
            }
        return _normalize_acceptance_keys(acceptance_map, execution_round)
    else:
        # Overall format
        return {
            'passed': bool(tool_input.get('overall_passed', False)),
            'score': float(tool_input.get('overall_score', 0.0)),
            'summary': tool_input.get('summary', ''),
            'checks': [],
            'needs_more_info': tool_input.get('needs_more_info', False),
            'search_keywords': tool_input.get('search_keywords', []),
        }


def _normalize_acceptance_keys(acceptance_result: dict, execution_round) -> dict:
    """Normalize acceptance_map keys to req-001 format.

    When LLM returns semantic keys (e.g. ``req-article-management``) instead
    of positional keys (``req-001``), this function maps them back using
    positional or fuzzy matching against structured requirements.

    Args:
        acceptance_result (`dict`):
            The acceptance result dict (may have semantic or correct keys)
        execution_round:
            ExecutionRound instance

    Returns:
        `dict`:
            Acceptance result with normalized keys
    """
    import re
    import difflib

    if not isinstance(acceptance_result, dict) or not acceptance_result:
        return acceptance_result

    # Already in correct format → no-op
    if _is_per_requirement_format(acceptance_result):
        return acceptance_result

    # Check if keys look like semantic req- keys with is_passed
    req_semantic_pattern = re.compile(r'^req-(?!\d{3}$)')
    semantic_keys = [
        k for k in acceptance_result
        if req_semantic_pattern.match(k)
        and isinstance(acceptance_result[k], dict)
        and 'is_passed' in acceptance_result[k]
    ]
    if not semantic_keys:
        return acceptance_result

    structured = _get_structured_requirements(execution_round)
    if not structured:
        logger.warning(
            "[_normalize_acceptance_keys] No structured requirements, "
            "cannot normalize"
        )
        return acceptance_result

    normalized = {}

    # Strategy 1: positional matching (same count)
    if len(semantic_keys) == len(structured):
        for i, key in enumerate(semantic_keys):
            canonical_id = structured[i]['id']  # req-001, req-002, ...
            normalized[canonical_id] = acceptance_result[key]
            logger.info(
                f"[_normalize_acceptance_keys] Mapped '{key}' -> "
                f"'{canonical_id}' (positional)"
            )
        return normalized

    # Strategy 2: fuzzy matching
    for key in semantic_keys:
        # Extract slug from key (e.g. 'req-article-management' → 'article management')
        slug = key.replace('req-', '').replace('-', ' ').replace('_', ' ').lower()
        best_match = None
        best_ratio = 0.0
        for sr in structured:
            content_lower = sr['content'].lower()
            ratio = difflib.SequenceMatcher(
                None, slug, content_lower,
            ).ratio()
            if ratio > best_ratio:
                best_ratio = ratio
                best_match = sr
        if best_match and best_ratio > 0.3:
            normalized[best_match['id']] = acceptance_result[key]
            logger.info(
                f"[_normalize_acceptance_keys] Mapped '{key}' -> "
                f"'{best_match['id']}' (fuzzy, ratio={best_ratio:.2f})"
            )
        else:
            # Keep original key if no match
            normalized[key] = acceptance_result[key]
            logger.warning(
                f"[_normalize_acceptance_keys] Could not match '{key}', "
                f"keeping original"
            )

    return normalized


def _parse_acceptance_via_llm(result_data, execution_round) -> dict:
    """Parse acceptance report via LLM function call.

    Sends the acceptance report text to an LLM with tool_use to extract
    structured results, replacing fragile regex parsing.

    Falls back to ``_parse_acceptance_result`` on failure.

    Args:
        result_data:
            Tool execution result (from checkpoint.tool_results)
        execution_round:
            ExecutionRound instance

    Returns:
        `dict`:
            Acceptance result (per-requirement or overall format)
    """
    # 1. Extract report text
    text = _extract_text_from_result(result_data)
    if not text or len(text) < 50:
        logger.warning(
            "[_parse_acceptance_via_llm] Report text too short, "
            "falling back to regex"
        )
        return _parse_acceptance_result(result_data)

    # 1.5 Detect garbage output (e.g. MiniMax XML tool call format)
    import re as _re
    _GARBAGE_PATTERNS = [
        r'</minimax:tool_call>',       # MiniMax XML tool call
        r'<invoke\s+name=',            # XML tool invocation
        r'</?tool_call>',              # Generic XML tool call
        r'<parameter\s+name=.*</parameter>',  # XML parameters
    ]
    _garbage_found = any(
        _re.search(pat, text) for pat in _GARBAGE_PATTERNS
    )
    if _garbage_found or len(text) < 200:
        reason = (
            "malformed XML tool call output detected"
            if _garbage_found
            else f"report too short ({len(text)} chars)"
        )
        logger.warning(
            "[_parse_acceptance_via_llm] Garbage acceptance output: %s. "
            "Text preview: %s",
            reason, text[:200],
        )
        return {
            'passed': False,
            'score': 0.0,
            '_garbage_retry': True,
            'summary': f'验收执行异常：{reason}',
            'checks': [{
                'name': '验收报告完整性',
                'passed': False,
                'output': f'验收 Agent 未能生成有效的验收报告（{reason}）',
            }],
        }

    # 2. Get LLM config
    from agentscope.scripts._llm_config import get_agent_llm_config

    cfg = get_agent_llm_config()
    provider = cfg["provider"]

    # 3. Call LLM with tool_use
    try:
        # 来源: backend/execution/suggest_agents.py:724-740
        if provider in ('zhipu-anthropic', 'minimax', 'anthropic', 'siliconflow'):
            from anthropic import Anthropic

            extra_kwargs = {}
            if provider == "zhipu-anthropic":
                extra_kwargs["default_headers"] = {
                    "Authorization": f"Bearer {cfg['api_key']}",
                }

            if provider == "minimax":
                client = Anthropic(
                    auth_token=cfg["api_key"],
                    base_url=cfg["base_url"],
                    **extra_kwargs,
                )
            else:
                client = Anthropic(
                    api_key=cfg["api_key"],
                    base_url=cfg["base_url"],
                    **extra_kwargs,
                )

            response = client.messages.create(
                model=cfg["model"],
                system=(
                    "你是一个验收报告解析器。请仔细阅读验收报告内容，"
                    "提取结构化的验收结果，调用 submit_acceptance_result "
                    "工具返回。注意区分整体验收结论和单个验收项的结论，"
                    "以整体验收结论为准。"
                ),
                messages=[{
                    "role": "user",
                    "content": (
                        "请从以下验收报告中提取结构化结果：\n\n"
                        f"{text[:50000]}"
                    ),
                }],
                max_tokens=4096,
                tools=[ACCEPTANCE_RESULT_TOOL],
                tool_choice={"type": "any"},
            )

            # --- Attempt 1: 从 tool_use block 提取 ---
            for block in response.content:
                if (
                    block.type == "tool_use"
                    and block.name == "submit_acceptance_result"
                ):
                    tool_input = block.input
                    logger.info(
                        "[_parse_acceptance_via_llm] LLM extracted: "
                        "passed=%s, score=%s",
                        tool_input.get('overall_passed'),
                        tool_input.get('overall_score'),
                    )
                    return _convert_tool_result(
                        tool_input, execution_round,
                    )

            # --- Attempt 2: 从 LLM text 响应中提取 ---
            llm_text_parts = []
            for block in response.content:
                if hasattr(block, "text") and block.text:
                    llm_text_parts.append(block.text)

            if llm_text_parts:
                llm_text = "\n".join(llm_text_parts)
                logger.info(
                    "[_parse_acceptance_via_llm] No tool_use, "
                    "trying LLM text (%d chars)", len(llm_text),
                )
                text_result = _parse_acceptance_result(
                    {"content": [{"text": llm_text}]}
                )
                if (
                    _is_per_requirement_format(text_result)
                    or text_result.get("passed")
                    or text_result.get("score", 0.0) > 0.0
                ):
                    logger.info(
                        "[_parse_acceptance_via_llm] Parsed from LLM text: "
                        "passed=%s, score=%s",
                        text_result.get("passed"), text_result.get("score"),
                    )
                    return text_result

            # --- Attempt 3: 不用 tool_use 重试 LLM，要求返回 JSON ---
            logger.info(
                "[_parse_acceptance_via_llm] Retrying without tool_use"
            )
            try:
                retry_response = client.messages.create(
                    model=cfg["model"],
                    system=(
                        "你是一个验收报告解析器。请仔细阅读验收报告，"
                        "返回一个 JSON 对象，格式如下：\n"
                        '{"passed": true/false, "score": 0.0~1.0, '
                        '"summary": "一句话总结"}\n'
                        "只返回 JSON，不要其他内容。"
                    ),
                    messages=[{
                        "role": "user",
                        "content": (
                            "请从以下验收报告中判断是否通过，"
                            "并返回 JSON：\n\n"
                            f"{text[:30000]}"
                        ),
                    }],
                    max_tokens=1024,
                )
                retry_text = ""
                for block in retry_response.content:
                    if hasattr(block, "text") and block.text:
                        retry_text += block.text

                if retry_text:
                    retry_result = _parse_acceptance_result(
                        {"content": [{"text": retry_text}]}
                    )
                    if (
                        _is_per_requirement_format(retry_result)
                        or retry_result.get("passed")
                        or retry_result.get("score", 0.0) > 0.0
                    ):
                        logger.info(
                            "[_parse_acceptance_via_llm] "
                            "Retry parsed: passed=%s, score=%s",
                            retry_result.get("passed"),
                            retry_result.get("score"),
                        )
                        return retry_result
            except Exception as retry_err:
                logger.warning(
                    "[_parse_acceptance_via_llm] Retry failed: %s",
                    retry_err,
                )

            logger.warning(
                "[_parse_acceptance_via_llm] No tool_use in response"
            )

        else:
            logger.info(
                f"[_parse_acceptance_via_llm] Provider {provider} "
                "not supported for tool_use"
            )

    except Exception as e:
        logger.error(f"[_parse_acceptance_via_llm] LLM call failed: {e}")

    # Fallback: regex parser
    logger.warning(
        "[_parse_acceptance_via_llm] Falling back to regex parser"
    )
    return _parse_acceptance_result(result_data)


def _extract_report_text(result_data) -> str:
    """Extract MD report text from tool execution result (removing JSON blocks).

    Args:
        result_data: Raw tool execution result (dict with content blocks, str, etc.)

    Returns:
        `str`:
            Cleaned markdown report text with JSON blocks removed
    """
    import re

    text = ""
    if isinstance(result_data, dict) and 'content' in result_data:
        for block in result_data['content']:
            if isinstance(block, dict) and 'text' in block:
                text += block['text']
    elif isinstance(result_data, str):
        text = result_data
    else:
        text = str(result_data)

    # Remove JSON code blocks
    text = re.sub(r'```json\s*\{.*?\}\s*```', '', text, flags=re.DOTALL)
    text = re.sub(
        r'```\s*\{[^`]*(?:"passed"|"is_passed"|"req-\d{3}")[^`]*\}\s*```',
        '', text, flags=re.DOTALL,
    )
    return text.strip()


def _save_acceptance_report(execution_round, report_text: str, round_number: int) -> str | None:
    """Save acceptance report as ExecutionArtifact and upload to S3.

    Args:
        execution_round: ExecutionRound instance
        report_text (`str`):
            Markdown report content
        round_number (`int`):
            Current execution round number

    Returns:
        `str | None`:
            Artifact ID string if saved successfully, None otherwise
    """
    # 来源: execution/models.py:396 (ExecutionArtifact)
    from execution.models import ExecutionArtifact
    # 来源: execution/storage.py:390 (store_artifact_content)
    from execution.storage import store_artifact_content

    if not report_text or len(report_text) < 20:
        return None

    file_path = f'reports/acceptance_report_round_{round_number}.md'
    file_name = f'acceptance_report_round_{round_number}.md'

    try:
        content_for_db, content_hash, size_bytes, s3_key = store_artifact_content(
            execution_round_id=str(execution_round.id),
            file_path=file_path,
            content=report_text,
            content_type='text/markdown',
            tenant_id=str(execution_round.tenant_id) if execution_round.tenant_id else None,
            project_id=execution_round.project_id,
        )

        artifact, _created = ExecutionArtifact.objects.update_or_create(
            execution_round=execution_round,
            file_path=file_path,
            defaults={
                'tenant': execution_round.tenant,
                'artifact_type': 'document',
                'file_name': file_name,
                'language': 'markdown',
                'content': content_for_db,
                'content_hash': content_hash,
                'size_bytes': size_bytes,
                's3_key': s3_key,
            },
        )
        return str(artifact.id)
    except Exception as e:
        logger.warning(f"[_save_acceptance_report] Failed to save report: {e}")
        return None


@shared_task(bind=True, max_retries=0, time_limit=3600, soft_time_limit=3500)
def execute_project_task(self, execution_round_id: str):
    """[DEPRECATED] Legacy v1 execution - use execute_project_task_v2 instead.

    This task ran the entire execution (LLM + tools) in a single Worker process,
    which could block a Worker for up to 1 hour. Replaced by the Per-Tool-Call
    architecture (execute_project_task_v2 → round_orchestrator_task chain).

    Kept as a stub to avoid Celery "unregistered task" errors for any in-flight
    references. Will be fully removed in a future cleanup.
    """
    logger.warning(
        f"[execute_project_task] DEPRECATED v1 task called for {execution_round_id}. "
        f"Use execute_project_task_v2 instead."
    )
    return {
        'status': 'error',
        'error': 'execute_project_task (v1) is deprecated. Use execute_project_task_v2.',
        'execution_round_id': execution_round_id,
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


@shared_task(name='execution.tasks.recover_stuck_checkpoints')
def recover_stuck_checkpoints(max_age_minutes: int = 90):
    """Recover execution rounds stuck due to lost callbacks.

    Finds ExecutionCheckpoints in 'suspended' status that have not been
    updated for longer than max_age_minutes.  For each stuck checkpoint,
    marks it as failed and — if no other checkpoints for the same round
    are still in-flight — marks the execution round as failed too.

    Also recovers 'completed' checkpoints whose post-completion steps
    (commit + merge + completion handler) were interrupted by OOM or
    other crashes.

    This handles the case where the container-side Task Agent crashes,
    the HTTP callback is lost, or the ClaudeCode subprocess hangs past
    its timeout.

    Args:
        max_age_minutes: Minutes after which a suspended checkpoint is
            considered stuck.  Default 90 (1.5x the 1-hour task timeout).

    Returns:
        dict: Summary with counts of recovered checkpoints and rounds.
    """
    from datetime import timedelta

    from django.utils import timezone as tz

    from execution.models import ExecutionCheckpoint, ExecutionRound

    cutoff = tz.now() - timedelta(minutes=max_age_minutes)

    # --- Phase 0: Fail stale 'running' rounds ---
    # Rounds stuck in 'running' beyond 2x max_age are not recoverable
    # (ECS container is long gone).  Mark them failed so Phase 1/2 skip
    # their checkpoints instead of retrying every 30 minutes forever.
    # NOTE: 使用 updated_at 而非 created_at，因为多轮验收修复场景下
    # created_at 是首轮创建时间，Round 2 修复时 updated_at 会刷新，
    # 避免正常执行中的 round 被误判为卡死。
    stale_cutoff = tz.now() - timedelta(minutes=max_age_minutes * 2)
    stale_rounds = ExecutionRound.objects.filter(
        status='running',
        updated_at__lt=stale_cutoff,
    )
    stale_count = stale_rounds.update(status='failed')
    if stale_count:
        logger.warning(
            f"[RecoverCheckpoints] Marked {stale_count} stale running "
            f"round(s) as failed (older than {max_age_minutes * 2}min)"
        )

    # --- Phase 1: Recover 'completed' checkpoints with interrupted post-completion ---
    # Only load lightweight fields to avoid OOM on large llm_messages/tool_results.
    # Restrict to checkpoints whose execution_round is still 'running'.
    running_round_ids = list(
        ExecutionRound.objects.filter(status='running')
        .values_list('id', flat=True)
    )

    recovered_completed = 0
    if running_round_ids:
        # Load task_graph_state once per round (not per checkpoint)
        round_tgs = {}
        for er in ExecutionRound.objects.filter(id__in=running_round_ids):
            tgs = er.task_graph_state or {}
            round_tgs[er.id] = tgs.get('completed_nodes', [])

        completed_orphans = list(
            ExecutionCheckpoint.objects.filter(
                status='completed',
                updated_at__lt=cutoff,
                execution_round_id__in=running_round_ids,
            ).only(
                'id', 'execution_round_id', 'node_id', 'agent_id',
                'status', 'updated_at',
            )[:100]
        )

        for cp in completed_orphans:
            completed_nodes = round_tgs.get(cp.execution_round_id, [])

            if cp.node_id and cp.node_id not in completed_nodes:
                age_min = (tz.now() - cp.updated_at).total_seconds() / 60
                logger.warning(
                    f"[RecoverCheckpoints] Found completed checkpoint {cp.id} "
                    f"with unfinished node {cp.node_id} (agent={cp.agent_id}, "
                    f"age={age_min:.0f}min). Triggering agent_completion_handler."
                )
                try:
                    agent_completion_handler.delay(
                        str(cp.execution_round_id), cp.agent_id, cp.node_id,
                    )
                    recovered_completed += 1
                except Exception as e:
                    logger.error(
                        f"[RecoverCheckpoints] Failed to trigger completion "
                        f"for checkpoint {cp.id}: {e}"
                    )

            # Mark as failed to prevent re-triggering on next cycle.
            # The agent_completion_handler has already been dispatched
            # (fire-and-forget); keeping status='completed' would cause
            # infinite retries every 30 minutes.
            cp.status = 'failed'
            cp.save(update_fields=['status', 'updated_at'])

    # --- Phase 2: Recover stuck 'suspended' checkpoints ---
    # Split into two sub-phases to avoid loading thousands of orphan
    # checkpoints from already-terminated rounds (the previous approach
    # loaded ALL suspended checkpoints regardless of round status, causing
    # OOM when checkpoint count grew large).

    recovered_cps = 0
    recovered_rounds = set()

    # Phase 2a: Bulk-clean orphan checkpoints whose round is no longer
    # running.  These don't need per-row logic — just mark them failed
    # in a single UPDATE statement (no Python object instantiation).
    orphan_cleaned = ExecutionCheckpoint.objects.filter(
        status='suspended',
        updated_at__lt=cutoff,
    ).exclude(
        execution_round__status='running',
    ).update(status='failed')

    if orphan_cleaned:
        logger.info(
            f"[RecoverCheckpoints] Bulk-cleaned {orphan_cleaned} orphan "
            f"checkpoints from terminated rounds"
        )
    recovered_cps += orphan_cleaned

    # Phase 2b: Handle stuck checkpoints from still-running rounds.
    # This should be a very small set (typically 0-10).
    stuck = ExecutionCheckpoint.objects.filter(
        status='suspended',
        updated_at__lt=cutoff,
        execution_round_id__in=running_round_ids,
    ).only(
        'id', 'execution_round_id', 'node_id', 'agent_id',
        'status', 'updated_at',
    )

    if not stuck.exists() and recovered_completed == 0 and orphan_cleaned == 0:
        logger.info("[RecoverCheckpoints] No stuck checkpoints found")
        return {'status': 'ok', 'recovered_checkpoints': 0, 'recovered_rounds': 0}

    for cp in stuck:
        age_min = (tz.now() - cp.updated_at).total_seconds() / 60
        logger.warning(
            f"[RecoverCheckpoints] Recovering stuck checkpoint {cp.id} "
            f"(node={cp.node_id}, agent={cp.agent_id}, "
            f"age={age_min:.0f}min, round={cp.execution_round_id})"
        )

        cp.status = 'failed'
        cp.save(update_fields=['status', 'updated_at'])
        recovered_cps += 1

        # Check if this was the last in-flight checkpoint for the round
        still_pending = ExecutionCheckpoint.objects.filter(
            execution_round_id=cp.execution_round_id,
            status__in=('suspended', 'resuming'),
        ).exclude(id=cp.id).exists()

        if not still_pending:
            ExecutionRound.objects.filter(
                id=cp.execution_round_id, status='running',
            ).update(status='failed')
            recovered_rounds.add(str(cp.execution_round_id))
            logger.warning(
                f"[RecoverCheckpoints] Marked execution round "
                f"{cp.execution_round_id} as failed "
                f"(no more in-flight checkpoints)"
            )

    result = {
        'status': 'ok',
        'recovered_checkpoints': recovered_cps,
        'recovered_completed': recovered_completed,
        'recovered_rounds': len(recovered_rounds),
        'round_ids': list(recovered_rounds),
    }
    logger.info(f"[RecoverCheckpoints] Done: {result}")
    return result


# ============================================================================
# Per-Tool-Call Architecture: New Celery Tasks
# ============================================================================
# These tasks implement the suspend-resume mechanism for Worker efficiency.
# Key design:
#   - Worker is released BEFORE slow ClaudeCode tool execution
#   - Worker is reclaimed AFTER tool completion via callback
#   - ECS container stays running for the entire project execution
# ============================================================================


def _build_delivery_project(workspace) -> bool:
    """Build frontend project in delivery directory if applicable.

    Detects package.json with a build script, runs npm install + build,
    then replaces delivery root with built output so the delivered
    index.html contains bundled assets instead of dev-mode references.

    Args:
        workspace: AWSRuntimeWorkspace attached to the ECS container.

    Returns:
        True if build was executed and succeeded, False otherwise.
    """
    delivery_dir = workspace.delivery_dir

    # Step 1: Check if package.json exists with a build script
    check = workspace.execute_command(
        f"cat {delivery_dir}/package.json 2>/dev/null",
        timeout=5,
    )
    if not check.get("success") or not check.get("output"):
        logger.info("[build_delivery] No package.json found, skipping build")
        return False

    pkg_content = check["output"]
    if '"build"' not in pkg_content:
        logger.info("[build_delivery] No build script in package.json, skipping")
        return False

    logger.info("[build_delivery] Frontend project detected, running build...")

    # Step 2: npm install
    install_result = workspace.execute_command(
        f"cd {delivery_dir} && npm install --prefer-offline 2>&1",
        timeout=120,
    )
    if not install_result.get("success"):
        logger.warning(
            f"[build_delivery] npm install failed: "
            f"{install_result.get('output', '')[:300]}"
        )
        return False

    logger.info("[build_delivery] npm install completed")

    # Step 3: npm run build
    build_result = workspace.execute_command(
        f"cd {delivery_dir} && npm run build 2>&1",
        timeout=120,
    )
    if not build_result.get("success"):
        logger.warning(
            f"[build_delivery] npm run build failed: "
            f"{build_result.get('output', '')[:500]}"
        )
        return False

    logger.info("[build_delivery] npm run build completed")

    # Step 4: Check if dist/ was produced
    dist_check = workspace.execute_command(
        f"test -d {delivery_dir}/dist && echo EXISTS",
        timeout=5,
    )
    if "EXISTS" not in (dist_check.get("output") or ""):
        logger.warning("[build_delivery] dist/ not found after build")
        return False

    # Step 5: Replace delivery root with built output
    # Keep source files for reference but make built files the primary delivery
    workspace.execute_command(
        f"cd {delivery_dir} && "
        # Move source dirs out of the way
        f"rm -rf node_modules .vite .next .nuxt __pycache__ 2>/dev/null; "
        # Copy dist/ contents to delivery root (overwrite index.html etc.)
        f"cp -rf dist/* . 2>/dev/null; "
        # Remove dist/ to avoid duplication
        f"rm -rf dist 2>/dev/null; "
        # Clean up source directories that are now redundant
        f"rm -rf src/ public/ 2>/dev/null || true",
        timeout=30,
    )

    logger.info("[build_delivery] Replaced delivery with built output")
    return True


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

    # Quick RSS check
    try:
        with open('/proc/self/status') as _f:
            for _line in _f:
                if _line.startswith('VmRSS:'):
                    _rss_mb = int(_line.split()[1]) // 1024
                    logger.info(f"[MEM] execute_tool_task_async_start: RSS={_rss_mb}MB (pid={os.getpid()})")
                    break
    except Exception:
        pass

    def _record_tool_failure(cp, tc, err_msg, er_id, is_acc):
        """Record tool failure in checkpoint and trigger next step if all tools done."""
        tool_call_id = tc.get('id', 'unknown')
        cp.add_tool_error(tool_call_id, err_msg)
        logger.warning(
            f"[execute_tool_task_async] Recorded error for tool {tool_call_id} "
            f"in checkpoint {cp.id}: {err_msg}"
        )
        if cp.all_tools_completed():
            logger.info(
                f"[execute_tool_task_async] All tools completed (with errors), "
                f"triggering next step for checkpoint {cp.id}"
            )
            if is_acc:
                cp_state = cp.agent_state or {}
                if cp_state.get('acceptance_steps'):
                    acceptance_step_handler.delay(er_id, str(cp.id))
                else:
                    acceptance_completion_task.delay(er_id, str(cp.id))
            elif cp.agent_id and cp.agent_id.startswith('merge_agent_'):
                merge_completion_task.delay(er_id, str(cp.id))
            else:
                agent_reasoning_task.delay(er_id, cp.agent_id, cp.node_id, str(cp.id))

    # Early exit if cancelled
    if _is_cancelled(execution_round_id, 'execute_tool_task_async'):
        return {'status': 'cancelled'}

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
        error_msg = 'ECS container not running'
        logger.error(f"[execute_tool_task_async] No ECS container for round {execution_round_id}")
        _record_tool_failure(checkpoint, tool_call, error_msg, execution_round_id, is_acceptance)
        return {'status': 'error', 'error': error_msg}

    # 获取 agent_id 和 node_id
    agent_id = checkpoint.agent_id
    node_id = checkpoint.node_id

    # 构建 worktree 唯一标识: {agent_id}_{node_id}，确保每个 task node 有独立 worktree
    worktree_id = f"{agent_id}_{node_id}" if agent_id and node_id else agent_id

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
    elif agent_id and agent_id.startswith('merge_agent_'):
        # Merge agent: 在 /workspace/delivery 上合并
        worktree_dir = "/workspace/delivery"
        logger.info(
            f"[execute_tool_task_async] Merge agent task, "
            f"using delivery directory: {worktree_dir}"
        )
    elif parallel_enabled and agent_id:
        worktree_dir = f"/workspace/working/{worktree_id}"
        logger.info(
            f"[execute_tool_task_async] Parallel mode enabled (STRICT), "
            f"creating worktree: {worktree_dir} (node: {node_id})"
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
                _record_tool_failure(checkpoint, tool_call, error_msg, execution_round_id, is_acceptance)
                return {'status': 'error', 'error': error_msg}

            # Create worktree for this agent+node (REQUIRED)
            worktree_success = async_to_sync(workspace.create_agent_worktree)(worktree_id)
            if not worktree_success:
                error_msg = (
                    f"Failed to create worktree for {worktree_id}. "
                    f"Multi-agent isolation requires successful worktree creation."
                )
                logger.error(f"[execute_tool_task_async] {error_msg}")
                _record_tool_failure(checkpoint, tool_call, error_msg, execution_round_id, is_acceptance)
                return {'status': 'error', 'error': error_msg}

            logger.info(f"[execute_tool_task_async] Successfully created worktree for {worktree_id}")

        except Exception as e:
            error_msg = f"Worktree creation failed with exception for {worktree_id}: {e}"
            logger.error(f"[execute_tool_task_async] {error_msg}")
            _record_tool_failure(checkpoint, tool_call, error_msg, execution_round_id, is_acceptance)
            return {'status': 'error', 'error': error_msg}
    else:
        worktree_dir = None  # 使用默认 /workspace（单 agent 模式）
        logger.info(f"[execute_tool_task_async] Single agent mode, using default /workspace")

    # 生成唯一任务 ID
    task_id = str(uuid.uuid4())

    # 构建回调 URL
    backend_url = getattr(settings, 'BACKEND_URL', 'https://mainapi.yisuitec.com')
    callback_url = f"{backend_url}/api/v1/execution/tool-callback/"

    # 计算 agent display name 和稳定 agent_no（供 SSE 事件和下方 publish_tool_event 使用）
    try:
        from execution.hivecore_runner import get_node_agent_name, get_node_agent_no
        task_graph_state = execution_round.task_graph_state
        display_name = get_node_agent_name(task_graph_state, checkpoint.node_id) if task_graph_state else checkpoint.agent_id
        display_name = display_name or checkpoint.agent_id
        agent_no = get_node_agent_no(task_graph_state, checkpoint.node_id) if task_graph_state else checkpoint.agent_id
        agent_no = agent_no or checkpoint.agent_id
    except Exception:
        display_name = checkpoint.agent_id or agent_id
        agent_no = checkpoint.agent_id or agent_id

    # 构建任务请求
    task_request = {
        'task_id': task_id,
        'checkpoint_id': str(checkpoint_id),
        'execution_round_id': str(execution_round_id),
        'tool_call': tool_call,
        'callback_url': callback_url,
        'timeout': tool_call.get('_timeout', 1800 if is_acceptance else 600),  # 验收任务默认 30 分钟，普通任务 10 分钟
        'is_acceptance': is_acceptance,
        'worktree_dir': worktree_dir,
        'agent_id': agent_id,
        # SSE 实时事件上下文（供 ECS task_agent 发布中间进度）
        'tenant_id': str(execution_round.tenant_id) if execution_round.tenant_id else '',
        'agent_display_name': display_name or '',
        'agent_no': agent_no or '',  # 稳定 agent_no（用于 SSE 事件的 agentscope_agent_id）
    }

    # 验收任务注入独立 LLM 配置（支持图片理解的模型）
    if is_acceptance:
        try:
            from agentscope.scripts._llm_config import get_acceptance_llm_config
            acceptance_llm = get_acceptance_llm_config()
            if acceptance_llm.get('ANTHROPIC_BASE_URL') or acceptance_llm.get('CLAUDE_CODE_MODEL'):
                task_request['llm_overrides'] = {
                    k: v for k, v in acceptance_llm.items() if v
                }
                logger.info(
                    "[execute_tool_task_async] Acceptance LLM override: "
                    "model=%s, base_url=%s",
                    acceptance_llm.get('CLAUDE_CODE_MODEL', 'default'),
                    acceptance_llm.get('ANTHROPIC_BASE_URL', 'default')[:30],
                )
        except Exception as e:
            logger.warning(f"[execute_tool_task_async] Failed to load acceptance LLM config: {e}")

    # 发送到 Redis 队列（使用 task_arn_suffix 确保路由到正确的 ECS 容器）
    redis_client = None
    try:
        redis_url = getattr(settings, 'CELERY_BROKER_URL', 'redis://localhost:6379/0')
        redis_client = redis.from_url(redis_url)

        # 从 ecs_context 获取 task_arn 并提取后缀
        task_arn = ecs_context.get('task_arn', '')
        # task_arn 格式: arn:aws:ecs:ap-northeast-1:123456789:task/hivecore-cluster/abc123def456
        task_arn_suffix = task_arn.split('/')[-1] if task_arn else ''

        # Merge 任务使用专用队列（强制串行）
        is_merge = agent_id and agent_id.startswith('merge_agent_')
        queue_prefix = "claudecode:merge" if is_merge else "claudecode:tasks"
        queue_name = f"{queue_prefix}:{project_id}:{task_arn_suffix}" if task_arn_suffix else f"{queue_prefix}:{project_id}"

        redis_client.lpush(queue_name, json.dumps(task_request))
        logger.info(
            f"[execute_tool_task_async] Task {task_id} submitted to queue {queue_name}"
        )
    except Exception as e:
        error_msg = f"Failed to submit task to Redis: {e}"
        logger.error(f"[execute_tool_task_async] {error_msg}")
        _record_tool_failure(checkpoint, tool_call, error_msg, execution_round_id, is_acceptance)
        return {'status': 'error', 'error': error_msg}
    finally:
        if redis_client is not None:
            try:
                redis_client.close()
            except Exception:
                pass

    # 发布 SSE 事件（工具开始执行）
    try:
        from observability.pubsub import publish_tool_event

        publish_tool_event(
            execution_round_id=execution_round_id,
            tenant_id=str(execution_round.tenant_id) if execution_round.tenant_id else None,
            tool_name=tool_call.get('name', 'claude_code_edit'),
            agent_id=agent_no,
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
# Sync Tool Execution (DEPRECATED - kept as stub)
# ============================================================================

@shared_task(bind=True, max_retries=0, time_limit=30, soft_time_limit=25)
def execute_tool_task(
    self,
    execution_round_id: str,
    checkpoint_id: str,
    tool_call: dict,
    is_acceptance: bool = False,
):
    """[DEPRECATED] Sync tool execution - use execute_tool_task_async instead.

    This task used to block a Worker for up to 2 hours waiting for ECS tool
    results. Replaced by execute_tool_task_async which submits to Redis queue
    and returns immediately.

    Kept as a stub to avoid Celery "unregistered task" errors.
    """
    logger.warning(
        f"[execute_tool_task] DEPRECATED sync task called for {execution_round_id}. "
        f"Use execute_tool_task_async instead."
    )
    return {
        'status': 'error',
        'error': 'execute_tool_task (sync) is deprecated. Use execute_tool_task_async.',
        'execution_round_id': execution_round_id,
    }


@shared_task(bind=True, max_retries=20, time_limit=600, soft_time_limit=540,
             acks_late=True, reject_on_worker_lost=True)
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

    # Memory profiling helper
    def _log_rss(tag: str) -> int:
        """Log current VmRSS in MB for memory leak diagnosis."""
        rss_mb = 0
        try:
            with open('/proc/self/status') as f:
                for line in f:
                    if line.startswith('VmRSS:'):
                        rss_mb = int(line.split()[1]) // 1024  # kB -> MB
                        break
        except Exception:
            import resource
            rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            import sys
            rss_mb = rss_kb // 1024 if sys.platform == 'linux' else rss_kb // (1024 * 1024)
        logger.info(f"[MEM] {tag}: RSS={rss_mb}MB (pid={os.getpid()})")
        return rss_mb

    _log_rss("task_start")
    _file_debug(f">>> agent_reasoning_task ENTER: agent={agent_id}, node={node_id}, round={execution_round_id}, ckpt={checkpoint_id}")

    # Early exit if cancelled
    if _is_cancelled(execution_round_id, 'agent_reasoning_task'):
        _file_debug(f"EARLY EXIT: _is_cancelled=True for round={execution_round_id}")
        return {'status': 'cancelled'}

    _file_debug(f"_is_cancelled=False, proceeding")
    logger.info(
        f"[agent_reasoning_task] Agent {agent_id} "
        f"{'resuming from checkpoint' if checkpoint_id else 'starting fresh'}"
    )

    try:
        execution_round = ExecutionRound.objects.select_related(
            'project', 'tenant'
        ).get(id=execution_round_id)
    except ExecutionRound.DoesNotExist:
        _file_debug(f"ERROR: ExecutionRound {execution_round_id} not found")
        logger.error(f"ExecutionRound {execution_round_id} not found")
        return {'status': 'error', 'error': 'ExecutionRound not found'}

    _file_debug(f"ExecutionRound loaded: status={execution_round.status}, project={execution_round.project_id}")

    # Check if ECS context is available
    if not execution_round.ecs_context:
        _file_debug(f"ERROR: No ECS context for round {execution_round_id}")
        logger.error(f"No ECS context for round {execution_round_id}")
        return {'status': 'error', 'error': 'No ECS context'}

    try:
        # Import and attach to ECS workspace
        from src.agentscope.scripts._aws_runtime import AWSRuntimeWorkspace

        task_arn = execution_round.ecs_context.get('task_arn')
        workspace_path = execution_round.ecs_context.get('workspace', '/workspace')
        cluster = execution_round.ecs_context.get('cluster', 'hivecore-cluster')
        region = execution_round.ecs_context.get('region', 'ap-northeast-1')
        _file_debug(f"ECS context: task_arn={task_arn}, cluster={cluster}")

        # Create workspace instance and attach to existing ECS task
        workspace = AWSRuntimeWorkspace(
            execution_id=f"exec-{execution_round_id[:8]}",
            tenant_id=str(execution_round.tenant_id) if execution_round.tenant_id else f"tenant-{execution_round.project_id}",
            project_id=str(execution_round.project_id) if execution_round.project_id else None,
            cluster_name=cluster,
            region=region,
        )
        _file_debug(f"Attaching to ECS task_arn={task_arn}...")
        async_to_sync(workspace.attach)(task_arn)
        _file_debug(f"ECS attach OK")
        _log_rss("after_attach")

        # 为 Agent 创建独立的 worktree 工作目录
        # /workspace 目录 node 用户没有写权限，必须使用 /workspace/working/{id}
        worktree_id = f"{agent_id}_{node_id}" if agent_id and node_id else agent_id
        agent_working_dir = f"/workspace/working/{worktree_id}"

        parallel_enabled = execution_round.ecs_context.get('parallel_execution', False)
        if parallel_enabled:
            try:
                wt_ok = async_to_sync(workspace.create_agent_worktree)(worktree_id)
                if wt_ok:
                    logger.info(
                        f"[agent_reasoning_task] Created worktree: {agent_working_dir}"
                    )
                else:
                    # Fallback: 直接创建目录
                    async_to_sync(workspace.exec)(f"mkdir -p {agent_working_dir} && chown -R node:node {agent_working_dir}")
                    logger.warning(
                        f"[agent_reasoning_task] Worktree failed, created plain dir: {agent_working_dir}"
                    )
            except Exception as e:
                logger.warning(f"[agent_reasoning_task] Worktree creation error: {e}, creating plain dir")
                try:
                    async_to_sync(workspace.exec)(f"mkdir -p {agent_working_dir} && chown -R node:node {agent_working_dir}")
                except Exception:
                    pass
        else:
            # 单 agent 模式也需要独立目录（/workspace 无写权限）
            try:
                async_to_sync(workspace.exec)(f"mkdir -p {agent_working_dir} && chown -R node:node {agent_working_dir}")
                logger.info(f"[agent_reasoning_task] Created agent dir: {agent_working_dir}")
            except Exception as e:
                logger.warning(f"[agent_reasoning_task] Failed to create agent dir: {e}")

        # 用 agent 独立目录替代 /workspace
        workspace_path = agent_working_dir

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
        # 默认 20 轮，与 Celery max_retries=20 对齐。
        # 不应设置过低的硬上限，否则会截断 Agent 执行，影响交付质量。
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

        _log_rss("before_create_agent")
        _file_debug(f"Creating agent: agent_id={agent_id}, node_id={node_id}")
        agent = create_agent_for_task(
            agent_id=agent_id,
            node_id=node_id,
            task_graph_state=task_graph_state,
            workspace_dir=workspace_path,
            gathered_information=gathered_information,
            agent_context=agent_context,
            design_context=design_context,
            has_multimodal_mcp=True,
        )
        _log_rss("after_create_agent")
        _file_debug(f"Agent created OK: {type(agent).__name__}")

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

            # Guard: only proceed if checkpoint is in 'resuming' state
            # (set atomically by ToolCallbackView via try_mark_resuming).
            # If another worker already picked it up, skip.
            if checkpoint.status not in ('resuming', 'suspended'):
                # Special case: checkpoint completed but post-completion steps
                # (commit + merge + completion handler) were interrupted (e.g. OOM).
                # Detect this by checking if the node is still not in completed_nodes.
                if checkpoint.status == 'completed':
                    try:
                        er = ExecutionRound.objects.get(id=execution_round_id)
                        tgs = er.task_graph_state or {}
                        completed_nodes = tgs.get('completed_nodes', [])
                        if node_id not in completed_nodes:
                            logger.warning(
                                f"[agent_reasoning_task] Checkpoint {checkpoint_id} "
                                f"status=completed but node {node_id} not in "
                                f"completed_nodes — post-completion was interrupted. "
                                f"Triggering agent_completion_handler to resume."
                            )
                            agent_completion_handler.delay(
                                execution_round_id, agent_id, node_id,
                            )
                            return {
                                'status': 'recovered',
                                'reason': 'post_completion_interrupted',
                                'node_id': node_id,
                            }
                    except Exception as recover_err:
                        logger.error(
                            f"[agent_reasoning_task] Failed recovery check "
                            f"for completed checkpoint {checkpoint_id}: {recover_err}"
                        )

                logger.warning(
                    f"[agent_reasoning_task] Checkpoint {checkpoint_id} "
                    f"status={checkpoint.status}, expected resuming/suspended, "
                    f"skipping duplicate execution"
                )
                return {
                    'status': 'skipped',
                    'reason': f'checkpoint_status_{checkpoint.status}',
                }

            # If still suspended (e.g. first call or legacy path),
            # try atomic transition
            if checkpoint.status == 'suspended':
                if not checkpoint.try_mark_resuming():
                    logger.warning(
                        f"[agent_reasoning_task] Checkpoint {checkpoint_id} "
                        f"lost race to another worker, skipping"
                    )
                    return {
                        'status': 'skipped',
                        'reason': 'lost_race',
                    }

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
            # Topology: mark node as coding
            try:
                _update_topology_nodes_and_publish(execution_round, [(node_id, 'coding')])
            except Exception:
                pass
            try:
                from observability.pubsub import publish_agent_event
                from execution.hivecore_runner import get_node_agent_name, get_node_agent_no
                tenant_id = str(execution_round.tenant.id) if execution_round.tenant else ''
                # Use requirement object (dict or string) for SSE event
                task_for_sse = node_requirement_obj if 'node_requirement_obj' in locals() else (
                    task_content if 'task_content' in locals() else f"执行任务: {agent_id}"
                )
                # 获取 agent 友好名称（用于前端显示）
                display_name = get_node_agent_name(task_graph_state, node_id) or agent_id
                # 获取稳定 agent_no（用于前端事件匹配）
                agent_no = get_node_agent_no(task_graph_state, node_id) or agent_id
                logger.info(f"[agent_reasoning_task] Publishing agent_started event for {agent_id} (display: {display_name}, agent_no: {agent_no})")
                publish_agent_event(
                    execution_round_id=execution_round_id,
                    tenant_id=tenant_id,
                    event_type='agent_started',
                    agent_name=display_name,
                    task=task_for_sse,
                    current_requirement_id=node_id,  # node_id 就是 requirement_id
                    agent_id=agent_no,
                )
                logger.info(f"[agent_reasoning_task] agent_started event published for {agent_id}")
                # Also update TeamMember DB status
                _update_team_member_db_status(execution_round.project_id, agent_id, display_name, 'Working')
            except Exception as pub_err:
                logger.warning(f"[agent_reasoning_task] Failed to publish agent_started: {pub_err}")

        # Execute single step
        _log_rss("before_llm_step")
        _file_debug(f"Executing step: initial_msg={'YES' if initial_msg else 'NO'}, tool_results={bool(tool_results)}")
        step_result = async_to_sync(executor.step)(
            input_msg=initial_msg,
            tool_results=tool_results,
        )
        _log_rss("after_llm_step")
        _file_debug(f"Step result: status={step_result.status.value}, iteration={step_result.current_iteration}, tool_calls={len(step_result.tool_calls)}")

        logger.info(
            f"[agent_reasoning_task] Step result: status={step_result.status.value}, "
            f"iteration={step_result.current_iteration}, tool_calls={len(step_result.tool_calls)}"
        )

        # 发布 Agent thinking 事件（LLM 推理响应）
        if step_result.response_text:
            try:
                from observability.pubsub import publish_thinking_event
                from execution.hivecore_runner import get_node_agent_name, get_node_agent_no
                tenant_id = str(execution_round.tenant.id) if execution_round.tenant else ''
                display_name = get_node_agent_name(task_graph_state, node_id) or agent_id
                agent_no = get_node_agent_no(task_graph_state, node_id) or agent_id
                publish_thinking_event(
                    execution_round_id=execution_round_id,
                    tenant_id=tenant_id,
                    agent_name=display_name,
                    thinking_content=step_result.response_text,
                    agent_id=agent_no,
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
            # Auto-inject agent_context into claude_code tool calls
            # so _build_agent_context_prompt() receives gathered_info
            _agent_ctx = getattr(agent, '_agent_context', None)
            for tool_call in step_result.tool_calls:
                if _agent_ctx and tool_call.name in (
                    'claude_code_edit', 'claude_code_chat',
                ) and 'agent_context' not in tool_call.input:
                    tool_call.input['agent_context'] = _agent_ctx
                    logger.info(
                        f"[agent_reasoning_task] Injected agent_context "
                        f"into {tool_call.name} for {agent_id}"
                    )
                logger.info(
                    f"[agent_reasoning_task] Scheduling execute_tool_task_async: {tool_call.name}"
                )
                execute_tool_task_async.delay(
                    execution_round_id,
                    str(checkpoint.id),
                    tool_call.to_dict(),
                )

            _log_rss("task_end_suspended_before_gc")
            # Force GC and check if memory is reclaimed
            import gc
            gc.collect()
            _log_rss("task_end_suspended_after_gc")
            return {
                'status': 'suspended',
                'agent_id': agent_id,
                'node_id': node_id,
                'iteration': step_result.current_iteration,
                'tool_calls_count': len(step_result.tool_calls),
            }

        elif step_result.status in (StepStatus.COMPLETED, StepStatus.MAX_ITERATIONS):
            # Agent 完成或达到最大轮次
            if step_result.status == StepStatus.MAX_ITERATIONS:
                logger.warning(
                    f"[agent_reasoning_task] Agent {agent_id} hit iteration limit "
                    f"({step_result.current_iteration}/{max_iterations}). "
                    f"Task may be incomplete — consider raising max_iterations."
                )
            logger.info(
                f"[agent_reasoning_task] Agent {agent_id} finished: "
                f"status={step_result.status.value}, iterations={step_result.current_iteration}"
            )

            if checkpoint:
                checkpoint.mark_completed()

            # Commit agent changes (for worktree mode)
            # 使用 {agent_id}_{node_id} 作为 worktree 标识，与创建时一致
            # 注意：不再自动 merge，合并由 merge_agent_task 统一处理
            parallel_enabled = execution_round.ecs_context.get('parallel_execution', False)
            if parallel_enabled:
                worktree_id = f"{agent_id}_{node_id}"
                try:
                    commit_success = async_to_sync(workspace.commit_agent_changes)(
                        worktree_id,
                        f"Agent {agent_id} completed task (node: {node_id})"
                    )
                    if commit_success:
                        logger.info(f"[agent_reasoning_task] Committed changes for {worktree_id}")
                    else:
                        logger.warning(f"[agent_reasoning_task] No changes to commit for {worktree_id}")

                    # Merge deferred to merge_agent_task (triggered by agent_completion_handler)
                    logger.info(f"[agent_reasoning_task] Merge deferred to merge_agent_task for {worktree_id}")
                except Exception as commit_err:
                    logger.warning(f"[agent_reasoning_task] Commit failed for {worktree_id}: {commit_err}")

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
                from execution.hivecore_runner import get_node_agent_name, get_node_agent_no
                tenant_id = str(execution_round.tenant.id) if execution_round.tenant else ''
                # 获取 agent 友好名称（用于前端显示）
                display_name = get_node_agent_name(task_graph_state, node_id) or agent_id
                agent_no = get_node_agent_no(task_graph_state, node_id) or agent_id
                logger.info(f"[agent_reasoning_task] Publishing agent_completed event for {agent_id} (display: {display_name}, agent_no: {agent_no})")
                publish_agent_event(
                    execution_round_id=execution_round_id,
                    tenant_id=tenant_id,
                    event_type='agent_completed',
                    agent_name=display_name,
                    output=step_result.response_text[:500] if step_result.response_text else '',
                    current_requirement_id=node_id,  # node_id 就是 requirement_id
                    agent_id=agent_no,
                )
                logger.info(f"[agent_reasoning_task] agent_completed event published for {agent_id}")
                # Also update TeamMember DB status
                _update_team_member_db_status(execution_round.project_id, agent_id, display_name, 'Complete')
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
                from execution.hivecore_runner import get_node_agent_name, get_node_agent_no
                tenant_id = str(execution_round.tenant.id) if execution_round.tenant else ''
                # 获取 agent 友好名称（用于前端显示）
                display_name = get_node_agent_name(task_graph_state, node_id) or agent_id
                agent_no = get_node_agent_no(task_graph_state, node_id) or agent_id
                logger.info(f"[agent_reasoning_task] Publishing agent_error event for {agent_id} (display: {display_name}, agent_no: {agent_no})")
                publish_agent_event(
                    execution_round_id=execution_round_id,
                    tenant_id=tenant_id,
                    event_type='agent_error',
                    agent_name=display_name,
                    error=error_msg,
                    current_requirement_id=node_id,  # node_id 就是 requirement_id
                    agent_id=agent_no,
                )
                logger.info(f"[agent_reasoning_task] agent_error event published for {agent_id}")
            except Exception as pub_err:
                logger.warning(f"[agent_reasoning_task] Failed to publish agent_error: {pub_err}")

            if checkpoint:
                checkpoint.status = 'failed'
                checkpoint.save()

            # 触发 completion handler 以标记 node 为 failed 并推进编排
            logger.info(f"[agent_reasoning_task] Triggering completion handler for failed agent {agent_id}")
            agent_completion_handler.delay(execution_round_id, agent_id, node_id)

            return {
                'status': 'error',
                'agent_id': agent_id,
                'node_id': node_id,
                'error': error_msg,
            }

    except Exception as e:
        error_msg = f"{type(e).__name__}: {str(e)}"
        _file_debug(f"EXCEPTION: {error_msg}")
        _file_debug(f"TRACEBACK: {traceback.format_exc()}")
        logger.error(f"[agent_reasoning_task] Failed: {error_msg}")
        logger.error(f"[agent_reasoning_task] Traceback: {traceback.format_exc()}")

        # 触发 completion handler 防止 node 永远卡在 running_nodes
        try:
            agent_completion_handler.delay(execution_round_id, agent_id, node_id)
        except Exception:
            logger.error(f"[agent_reasoning_task] Failed to trigger completion handler for {agent_id}")

        return {'status': 'error', 'error': error_msg}

    finally:
        _file_debug(f"<<< agent_reasoning_task FINALLY: agent={agent_id}, node={node_id}")
        # ============ 内存泄漏防治：清理进程级单例和资源 ============
        # Celery prefork 模式下，子进程复用多次，必须在每个任务结束后
        # 清理进程级单例的累积数据，防止 OOM。
        try:
            # 1. 清理 ObservabilityHub 累积的 usage_records / executions
            from agentscope.observability import ObservabilityHub
            hub = ObservabilityHub()
            old_webhook = getattr(hub, '_webhook', None)
            hub.clear()
            # 2. 关闭旧的 WebhookExporter（ThreadPoolExecutor + requests.Session）
            if old_webhook and hasattr(old_webhook, 'close'):
                old_webhook.close()
            hub.clear_webhook()
            # 3. 重置 ObservabilityContext（TokenTracker / TimingTracker）
            from agentscope.scripts._observability import ObservabilityContext
            ObservabilityContext.reset()
            # 4. 强制 GC 回收循环引用
            import gc
            gc.collect()
            _log_rss("task_cleanup_done")
        except Exception as cleanup_err:
            logger.warning(f"[agent_reasoning_task] Cleanup error: {cleanup_err}")


@shared_task(bind=True, max_retries=0, time_limit=60, soft_time_limit=55, acks_late=True, reject_on_worker_lost=True)
def agent_completion_handler(
    self,
    execution_round_id: str,
    agent_id: str,
    node_id: str,
):
    """Handle Agent completion and trigger next steps.

    Called when an Agent completes (no more tool calls).
    Uses select_for_update to prevent race conditions on task_graph_state,
    and tracks running_nodes to avoid duplicate agent triggering.

    Args:
        execution_round_id: UUID of the ExecutionRound
        agent_id: Agent identifier
        node_id: Node ID in TaskGraph
    """
    from django.db import transaction
    from execution.models import ExecutionRound, ExecutionProgress
    from execution.hivecore_runner import (
        get_ready_nodes_from_state,
        get_node_agent_id,
        all_nodes_completed,
    )

    tag = "[agent_completion_handler]"

    # Early exit if cancelled
    if _is_cancelled(execution_round_id, 'agent_completion_handler'):
        return {'status': 'cancelled'}

    logger.info(f"{tag} Agent {agent_id} (node {node_id}) completed")

    # 使用 select_for_update 锁定行，防止并发 handler 同时修改 task_graph_state
    nodes_to_trigger = []
    completed_count = 0
    total_nodes = 0
    all_done = False

    try:
        with transaction.atomic():
            try:
                execution_round = ExecutionRound.objects.select_for_update().select_related(
                    'project', 'tenant'
                ).get(id=execution_round_id)
            except ExecutionRound.DoesNotExist:
                logger.error(f"ExecutionRound {execution_round_id} not found")
                return {'status': 'error', 'error': 'ExecutionRound not found'}

            task_graph_state = execution_round.task_graph_state
            if not task_graph_state:
                logger.error(f"{tag} No task_graph_state for {execution_round_id}")
                return {'status': 'error', 'error': 'No task_graph_state'}

            # 防止在 acceptance 阶段重复触发
            if execution_round.execution_phase in ('acceptance', 'finalizing', 'completed'):
                logger.info(
                    f"{tag} Already in {execution_round.execution_phase} phase, skipping"
                )
                return {
                    'status': 'skipped',
                    'reason': f'Already in {execution_round.execution_phase} phase',
                }

            # Determine execution mode
            parallel_enabled = (execution_round.ecs_context or {}).get(
                'parallel_execution', False
            )

            completed_nodes = task_graph_state.get('completed_nodes', [])
            running_nodes = task_graph_state.get('running_nodes', [])

            if parallel_enabled:
                # 并行模式：标记 code_complete（不算 completed，下游不启动）
                # 合并由 merge_agent_task 处理，合并成功后才标记 completed
                code_complete = task_graph_state.get('code_complete_nodes', [])
                if node_id not in code_complete:
                    code_complete.append(node_id)
                task_graph_state['code_complete_nodes'] = code_complete

                # 幂等保护：只有 node 不在 merge_queue 时才设 pending
                # 防止 acks_late 重入时覆盖已推进的状态（merging/merged）
                merge_queue = task_graph_state.get('merge_queue', {})
                if node_id not in merge_queue:
                    merge_queue[node_id] = 'pending'
                task_graph_state['merge_queue'] = merge_queue

                # 从 running 移除
                if node_id in running_nodes:
                    running_nodes.remove(node_id)
                task_graph_state['running_nodes'] = running_nodes
            else:
                # 单 Agent 模式：原有逻辑，直接标记 completed
                if node_id not in completed_nodes:
                    completed_nodes.append(node_id)
                if node_id in running_nodes:
                    running_nodes.remove(node_id)

                task_graph_state['completed_nodes'] = completed_nodes
                task_graph_state['running_nodes'] = running_nodes

            total_nodes = len(task_graph_state.get('nodes', []))
            completed_count = len(completed_nodes)

            logger.info(
                f"{tag} Completed: {completed_count}/{total_nodes}, "
                f"running: {running_nodes}, "
                f"parallel={parallel_enabled}"
            )

            if not parallel_enabled:
                # 单 Agent 模式：检查是否全部完成，找下游 ready nodes
                all_done = all_nodes_completed(task_graph_state)

                if not all_done:
                    ready_nodes = get_ready_nodes_from_state(task_graph_state)
                    excluded = set(completed_nodes) | set(running_nodes)
                    new_ready_nodes = [n for n in ready_nodes if n not in excluded]

                    for next_node_id in new_ready_nodes:
                        next_agent_id = get_node_agent_id(task_graph_state, next_node_id)
                        if next_agent_id:
                            nodes_to_trigger.append((next_node_id, next_agent_id))
                            running_nodes.append(next_node_id)

                    task_graph_state['running_nodes'] = running_nodes

            # Save all state changes atomically
            execution_round.task_graph_state = task_graph_state
            execution_round.save(update_fields=['task_graph_state', 'updated_at'])

    except Exception as e:
        logger.error(f"{tag} Transaction failed: {e}")
        import traceback
        logger.error(f"{tag} Traceback: {traceback.format_exc()}")
        return {'status': 'error', 'error': str(e)}

    # 更新进度（事务外，避免长时间持锁）
    progress_percent = int((completed_count / total_nodes * 100)) if total_nodes > 0 else 0
    try:
        ExecutionProgress.objects.filter(
            execution_round_id=execution_round_id
        ).update(
            progress_percent=progress_percent,
            completed_tasks=completed_count,
            total_tasks=total_nodes,
        )
        logger.info(f"{tag} Updated progress: {progress_percent}% ({completed_count}/{total_nodes})")
    except Exception as progress_err:
        logger.warning(f"{tag} Failed to update progress: {progress_err}")

    # 发布进度 SSE 事件（事务外），带上节点状态
    try:
        node_statuses = _build_node_statuses(task_graph_state)
        _publish_progress(
            execution_round,
            phase='executing',
            message=f'Agent {agent_id} completed ({completed_count}/{total_nodes})',
            progress_percent=progress_percent,
            node_statuses=node_statuses,
        )
    except Exception as pub_err:
        logger.warning(f"{tag} Failed to publish progress: {pub_err}")

    # Topology: mark node code_complete (parallel) or merged (serial)
    try:
        _parallel = (execution_round.ecs_context or {}).get('parallel_execution', False)
        topo_status = 'code_complete' if _parallel else 'merged'
        _update_topology_nodes_and_publish(execution_round, [(node_id, topo_status)])
    except Exception:
        pass

    # 触发后续任务（事务外，避免在锁内发送 Celery 消息）
    parallel_enabled = (execution_round.ecs_context or {}).get('parallel_execution', False)

    if parallel_enabled:
        # 并行模式：触发 merge_agent_task（不触发下游，下游由 _on_merge_success 触发）
        # 幂等保护：只在 merge_queue 为 'pending' 时触发，防止重入时重复发起 merge
        merge_status = task_graph_state.get('merge_queue', {}).get(node_id)
        if merge_status != 'pending':
            logger.info(
                f"{tag} Node {node_id} merge_queue={merge_status}, "
                f"merge already in progress, skipping"
            )
            return {
                'status': 'skipped_merge_already_started',
                'merge_status': merge_status,
            }
        worktree_id = f"{agent_id}_{node_id}"
        # Read retry_count from node metadata (set by _send_conflict_to_agent)
        merge_retry_count = 0
        for nd in task_graph_state.get('nodes', []):
            if nd.get('node_id') == node_id:
                mc = (nd.get('metadata') or {}).get('merge_conflict')
                if mc:
                    merge_retry_count = mc.get('retry_count', 0)
                break
        logger.info(
            f"{tag} Parallel mode: triggering merge_agent_task for {worktree_id} "
            f"(retry_count={merge_retry_count})"
        )
        # Topology: mark node as merging
        try:
            _update_topology_nodes_and_publish(execution_round, [(node_id, 'merging')])
        except Exception:
            pass
        merge_agent_task.delay(
            execution_round_id, agent_id, node_id, worktree_id, merge_retry_count,
        )
        return {
            'status': 'merge_triggered',
            'completed_count': completed_count,
            'worktree_id': worktree_id,
        }

    if all_done:
        logger.info(f"{tag} All agents completed, triggering acceptance")
        acceptance_task.delay(execution_round_id)
        return {'status': 'all_completed', 'completed_count': completed_count}

    for next_node_id, next_agent_id in nodes_to_trigger:
        logger.info(f"{tag} Triggering: node={next_node_id}, agent={next_agent_id}")
        agent_reasoning_task.delay(execution_round_id, next_agent_id, next_node_id)

    return {
        'status': 'triggered_next',
        'completed_count': completed_count,
        'triggered_count': len(nodes_to_trigger),
    }


# ============ Merge Agent Tasks ============


def _publish_merge_event(execution_round, event_type, node_id, worktree_id,
                          message='', method='', conflicts=None):
    """Publish merge-related observability events.

    Args:
        execution_round: ExecutionRound instance
        event_type (`str`): Event type (merge_started, merge_success, merge_conflict,
                            merge_resolved, merge_retry, merge_fallback)
        node_id (`str`): Node ID being merged
        worktree_id (`str`): Worktree identifier
        message (`str`): Human-readable event message
        method (`str`): Merge method used
        conflicts (`list[str] | None`): Conflicting file paths
    """
    try:
        from observability.pubsub import publish_event
        tenant_id = str(execution_round.tenant.id) if execution_round.tenant else ''
        if not tenant_id:
            return
        data = {
            'node_id': node_id,
            'worktree_id': worktree_id,
            'message': message,
        }
        if method:
            data['method'] = method
        if conflicts:
            data['conflicts'] = conflicts[:10]  # Limit for payload size
            data['conflict_count'] = len(conflicts)
        publish_event(
            tenant_id=tenant_id,
            event_type=event_type,
            data=data,
            project_id=str(execution_round.project_id) if execution_round.project_id else None,
            execution_round_id=str(execution_round.id),
        )
    except Exception as e:
        logger.debug(f"[_publish_merge_event] Failed to publish {event_type}: {e}")


def _build_merge_prompt(worktree_id, agent_id, node_id):
    """Build Claude Code prompt for merging an agent branch to delivery/main.

    The prompt handles both no-conflict and conflict cases in a single call.
    Claude Code runs locally inside the ECS container — no SSM needed.

    Args:
        worktree_id (`str`): Worktree identifier (agent_id_node_id)
        agent_id (`str`): The agent that produced the code
        node_id (`str`): The node ID

    Returns:
        `str`: Merge prompt for Claude Code
    """
    return f"""你是一个代码合并专家。将 Agent 分支合并到 delivery/main。

## 任务
将分支 `{worktree_id}` 合并到 `/workspace/delivery` 的 main 分支。

## 执行步骤

1. 切换到 delivery 目录：
   ```bash
   cd /workspace/delivery
   ```

2. 尝试合并：
   ```bash
   git merge {worktree_id} -m "Merge {worktree_id}"
   ```

3. **如果合并成功（无冲突）**：任务完成，输出 "MERGE_SUCCESS_NO_CONFLICT"

4. **如果出现冲突**：
   a. 查看冲突文件：`git diff --name-only --diff-filter=U`
   b. 对每个冲突文件，查看双方版本：
      - `git show HEAD:<file>` (main 版本)
      - `git show {worktree_id}:<file>` (agent 版本)
   c. 编辑文件解决冲突，**保留双方所有功能**
   d. `git add .` 然后 `git commit -m "Merge {worktree_id}: resolve conflicts"`

## 合并原则
- **不丢失任何一方的功能代码**
- 两边修改同一函数 → 合并改动
- 两边添加不同函数/组件 → 保留所有
- 保持代码可运行（语法正确、导入完整）
- 确保没有冲突标记残留（`<<<<<<<`, `=======`, `>>>>>>>>`）
- 如果逻辑完全矛盾，优先保留 main（已合并的代码）

## 合并完成后验证（必须执行）

```bash
cd /workspace/delivery
# 检查冲突标记残留
CONFLICTS=$(grep -rn '<<<<<<< \|=======$\|>>>>>>> ' --include='*.js' --include='*.ts' --include='*.css' --include='*.html' --include='*.json' --include='*.py' --include='*.jsx' --include='*.tsx' . 2>/dev/null || true)
if [ -n "$CONFLICTS" ]; then
    echo "CONFLICT_MARKERS_FOUND"
    echo "$CONFLICTS"
    # 必须手动修复这些文件中的冲突标记，然后 git add && git commit --amend
fi
```

## 注意
- 工作目录：`/workspace/delivery`
- 不要创建新分支
- 完成后输出合并结果摘要
- **禁止**从 `/workspace/working/` 复制文件到 delivery，所有文件必须通过 git merge 引入
- **禁止**在 delivery 中创建 `working/` 子目录
"""


def _on_merge_success(execution_round_id, node_id, worktree_id, method='programmatic'):
    """Handle successful merge: mark completed, trigger downstream or acceptance.

    Args:
        execution_round_id (`str`): ExecutionRound UUID
        node_id (`str`): The node that was merged
        worktree_id (`str`): Worktree identifier
        method (`str`): Merge method used ('programmatic', 'claude_code', 'theirs_fallback')
    """
    from django.db import transaction
    from execution.models import ExecutionRound
    from execution.hivecore_runner import (
        get_ready_nodes_from_state,
        get_node_agent_id,
        all_nodes_completed,
    )

    tag = "[_on_merge_success]"
    nodes_to_trigger = []

    try:
        with transaction.atomic():
            er = ExecutionRound.objects.select_for_update().select_related(
                'project', 'tenant'
            ).get(id=execution_round_id)
            tgs = er.task_graph_state
            if not tgs:
                logger.error(f"{tag} No task_graph_state for {execution_round_id}")
                return

            # Guard 1: 检查 node 是否属于当前 task graph（防止 stale 回调）
            all_node_ids = {n['node_id'] for n in tgs.get('nodes', [])}
            if node_id not in all_node_ids:
                logger.warning(
                    f"{tag} Node {node_id} not in current task graph "
                    f"(nodes={all_node_ids}), skipping stale callback"
                )
                return

            # Guard 2: 检查 execution_phase（防止在 acceptance/finalizing 后继续处理）
            if er.execution_phase in ('acceptance', 'finalizing', 'completed'):
                logger.info(f"{tag} Already in {er.execution_phase} phase, skipping")
                return

            # 1. Update merge_queue
            merge_queue = tgs.get('merge_queue', {})
            merge_queue[node_id] = 'merged'
            tgs['merge_queue'] = merge_queue

            # 2. Mark completed (downstream can now start)
            completed = tgs.get('completed_nodes', [])
            if node_id not in completed:
                completed.append(node_id)
            tgs['completed_nodes'] = completed

            # 3. Find ready downstream nodes
            running = tgs.get('running_nodes', [])
            ready = get_ready_nodes_from_state(tgs)
            code_complete = set(tgs.get('code_complete_nodes', []))
            merge_in_progress = set(tgs.get('merge_queue', {}).keys())
            excluded = set(completed) | set(running) | code_complete | merge_in_progress
            new_ready = [n for n in ready if n not in excluded]
            for nid in new_ready:
                running.append(nid)
            tgs['running_nodes'] = running

            er.task_graph_state = tgs
            er.save(update_fields=['task_graph_state', 'updated_at'])

            all_done = all_nodes_completed(tgs)

        total_nodes = len(tgs.get('nodes', []))
        completed_count = len(completed)

        logger.info(
            f"{tag} Merge success: node={node_id}, worktree={worktree_id}, "
            f"method={method}, completed={completed_count}/{total_nodes}, "
            f"new_ready={new_ready}, all_done={all_done}"
        )

        # 可观测：merge_success + progress 更新
        try:
            _publish_merge_event(er, 'merge_success', node_id, worktree_id,
                                 message=f'{worktree_id} 合并完成', method=method)
            progress_percent = int(completed_count / total_nodes * 100) if total_nodes else 0
            node_statuses = _build_node_statuses(tgs)
            _publish_progress(
                er,
                phase='merging',
                message=f'已合并 {completed_count}/{total_nodes}',
                progress_percent=progress_percent,
                node_statuses=node_statuses,
            )
        except Exception:
            pass  # Non-critical

        # Topology: mark node as merged
        try:
            _update_topology_nodes_and_publish(er, [(node_id, 'merged')])
        except Exception:
            pass

        # Trigger downstream (outside transaction)
        if all_done:
            logger.info(f"{tag} All nodes completed, triggering acceptance")
            acceptance_task.delay(execution_round_id)
        else:
            for nid in new_ready:
                aid = get_node_agent_id(tgs, nid)
                if aid:
                    logger.info(f"{tag} Triggering downstream: node={nid}, agent={aid}")
                    agent_reasoning_task.delay(execution_round_id, aid, nid)

    except Exception as e:
        logger.error(f"{tag} Failed: {e}")
        import traceback
        logger.error(f"{tag} Traceback: {traceback.format_exc()}")


def _send_conflict_to_agent(execution_round_id, agent_id, node_id, worktree_id,
                             conflicts, retry_count):
    """Send merge conflict back to the original agent for fixing.

    Updates task_graph_state with conflict info and re-triggers the agent.
    The agent's worktree sync (delivery → agent worktree) will happen when
    the agent's next claude_code_edit runs via execute_tool_task_async,
    which creates the worktree from the latest delivery/main HEAD.

    Args:
        execution_round_id (`str`): ExecutionRound UUID
        agent_id (`str`): The agent to fix the conflict
        node_id (`str`): The node ID
        worktree_id (`str`): Worktree identifier
        conflicts (`list[str]`): Conflicting file paths
        retry_count (`int`): Current retry count
    """
    from django.db import transaction
    from execution.models import ExecutionRound

    tag = "[_send_conflict_to_agent]"

    try:
        # Update task_graph_state: move node back to running, record conflict info
        with transaction.atomic():
            er = ExecutionRound.objects.select_for_update().get(id=execution_round_id)
            tgs = er.task_graph_state or {}

            # Remove from code_complete, add back to running
            code_complete = tgs.get('code_complete_nodes', [])
            if node_id in code_complete:
                code_complete.remove(node_id)
            tgs['code_complete_nodes'] = code_complete

            running = tgs.get('running_nodes', [])
            if node_id not in running:
                running.append(node_id)
            tgs['running_nodes'] = running

            # Update merge_queue — reset to 'pending' so agent_completion_handler
            # will re-trigger merge_agent_task when the agent completes.
            # The retry_count is stored in node metadata['merge_conflict'].
            merge_queue = tgs.get('merge_queue', {})
            merge_queue[node_id] = 'pending'
            tgs['merge_queue'] = merge_queue

            # Store conflict info in node metadata for agent prompt injection
            for nd in tgs.get('nodes', []):
                if nd.get('node_id') == node_id:
                    metadata = nd.get('metadata', {}) or {}
                    metadata['merge_conflict'] = {
                        'conflicts': conflicts,
                        'retry_count': retry_count,
                        'instruction': (
                            "你的工作目录已同步为最新的合并后代码。"
                            "请在此基础上重新实现你负责的功能，确保不破坏已有功能。"
                        ),
                    }
                    nd['metadata'] = metadata
                    break

            er.task_graph_state = tgs
            er.save(update_fields=['task_graph_state', 'updated_at'])

        # 可观测：merge_retry
        try:
            _publish_merge_event(er, 'merge_retry', node_id, worktree_id,
                                 message=f'冲突需要 Agent 修复（第 {retry_count} 次重试）',
                                 conflicts=conflicts)
        except Exception:
            pass

        # Re-trigger agent
        logger.info(
            f"{tag} Sending conflict back to agent {agent_id} (node {node_id}), "
            f"retry={retry_count}, conflicts={conflicts}"
        )
        agent_reasoning_task.delay(execution_round_id, agent_id, node_id)

    except Exception as e:
        logger.error(f"{tag} Failed: {e}")
        import traceback
        logger.error(f"{tag} Traceback: {traceback.format_exc()}")


@shared_task(bind=True, max_retries=0, time_limit=60, soft_time_limit=55, acks_late=True, reject_on_worker_lost=True)
def merge_agent_task(
    self,
    execution_round_id: str,
    agent_id: str,
    node_id: str,
    worktree_id: str,
    retry_count: int = 0,
):
    """Merge an agent's branch to delivery/main via Per-Tool-Call architecture.

    Creates a checkpoint with a merge prompt and dispatches to the ECS task_agent
    via execute_tool_task_async. The task_agent runs Claude Code locally in the
    container (no SSM needed). Merges are naturally serialized because the Redis
    task queue for each ECS container is processed sequentially.

    Args:
        execution_round_id: UUID of the ExecutionRound
        agent_id: Agent identifier
        node_id: Node ID in TaskGraph
        worktree_id: Git worktree identifier
        retry_count: Current merge retry count
    """
    import uuid
    from execution.models import ExecutionRound, ExecutionCheckpoint

    tag = "[merge_agent_task]"

    # Early exit if cancelled
    if _is_cancelled(execution_round_id, 'merge_agent_task'):
        return {'status': 'cancelled'}

    logger.info(
        f"{tag} Starting merge for {worktree_id} "
        f"(agent={agent_id}, node={node_id}, retry={retry_count})"
    )

    try:
        execution_round = ExecutionRound.objects.select_related(
            'project', 'tenant'
        ).get(id=execution_round_id)
    except ExecutionRound.DoesNotExist:
        logger.error(f"{tag} ExecutionRound {execution_round_id} not found")
        return {'status': 'error', 'error': 'ExecutionRound not found'}

    # 幂等保护：如果 merge 已在进行或已完成，跳过
    # 防止 acks_late 重入时重复发起 merge
    tgs_check = execution_round.task_graph_state or {}
    current_merge_status = tgs_check.get('merge_queue', {}).get(node_id)
    if current_merge_status in ('merging', 'merged'):
        logger.info(
            f"{tag} Node {node_id} already {current_merge_status}, "
            f"skipping duplicate merge"
        )
        return {'status': 'skipped', 'reason': f'already_{current_merge_status}'}

    ecs_context = execution_round.ecs_context or {}
    if not ecs_context.get('task_arn'):
        logger.error(f"{tag} No ECS container for {execution_round_id}")
        return {'status': 'error', 'error': 'No ECS container'}

    dispatch_success = False

    try:
        # 可观测：merge_started
        _publish_merge_event(execution_round, 'merge_started', node_id, worktree_id,
                             message=f'开始合并 {worktree_id}')

        # Build merge prompt — handles both no-conflict and conflict cases
        merge_prompt = _build_merge_prompt(worktree_id, agent_id, node_id)
        tool_call_id = f"merge_{uuid.uuid4().hex[:8]}"
        tool_call = {
            'id': tool_call_id,
            'name': 'claude_code_edit',
            'input': {
                'prompt': merge_prompt,
            },
        }

        merge_agent_id = f"merge_agent_{worktree_id}"
        checkpoint = ExecutionCheckpoint.objects.create(
            execution_round=execution_round,
            tenant=execution_round.tenant,
            agent_id=merge_agent_id,
            node_id=node_id,
            agent_state={
                'merge_context': {
                    'worktree_id': worktree_id,
                    'agent_id': agent_id,
                    'node_id': node_id,
                    'retry_count': retry_count,
                },
            },
            llm_messages=[],
            current_iteration=0,
            pending_tool_calls=[tool_call],
            tool_results={},
            status='suspended',
        )

        logger.info(
            f"{tag} Created merge checkpoint {checkpoint.id}, "
            f"dispatching to ECS task_agent via execute_tool_task_async"
        )

        # Update merge_queue status
        try:
            from django.db import transaction
            with transaction.atomic():
                er = ExecutionRound.objects.select_for_update().get(id=execution_round_id)
                tgs = er.task_graph_state or {}
                merge_queue = tgs.get('merge_queue', {})
                merge_queue[node_id] = 'merging'
                tgs['merge_queue'] = merge_queue
                er.task_graph_state = tgs
                er.save(update_fields=['task_graph_state', 'updated_at'])
        except Exception:
            pass  # Non-critical status update

        # Dispatch to ECS via Redis queue (Per-Tool-Call architecture)
        # task_agent runs Claude Code locally — no SSM overhead
        execute_tool_task_async.delay(
            execution_round_id,
            str(checkpoint.id),
            tool_call,
            is_acceptance=False,
        )
        dispatch_success = True

        return {
            'status': 'dispatched',
            'checkpoint_id': str(checkpoint.id),
        }

    except Exception as e:
        logger.error(f"{tag} Error: {e}")
        import traceback
        logger.error(f"{tag} Traceback: {traceback.format_exc()}")

        if not dispatch_success:
            # ECS 任务未派发，force-complete 避免死锁
            logger.warning(f"{tag} Force-completing node {node_id} (task not dispatched)")
            _on_merge_success(execution_round_id, node_id, worktree_id, method='error_force_complete')
        else:
            # ECS 任务已派发，等待 callback 处理
            logger.warning(f"{tag} Post-dispatch error, waiting for ECS callback for {worktree_id}")

        return {'status': 'error_with_fallback', 'error': str(e)}


@shared_task(bind=True, max_retries=0, time_limit=60, soft_time_limit=55, acks_late=True, reject_on_worker_lost=True)
def merge_completion_task(
    self,
    execution_round_id: str,
    checkpoint_id: str,
):
    """Handle merge agent completion callback from ECS task_agent.

    Claude Code ran the merge locally in the ECS container. The merge prompt
    instructs it to handle both no-conflict and conflict cases. We trust
    Claude Code's execution result and mark the node as completed.

    If Claude Code failed (tool error), we send the conflict back to the
    original agent or force-complete to avoid deadlock.

    Args:
        execution_round_id: UUID of the ExecutionRound
        checkpoint_id: UUID of the merge checkpoint
    """
    from execution.models import ExecutionRound, ExecutionCheckpoint

    tag = "[merge_completion_task]"

    if _is_cancelled(execution_round_id, 'merge_completion_task'):
        return {'status': 'cancelled'}

    try:
        checkpoint = ExecutionCheckpoint.objects.get(id=checkpoint_id)
    except ExecutionCheckpoint.DoesNotExist:
        logger.error(f"{tag} Checkpoint {checkpoint_id} not found")
        return {'status': 'error', 'error': 'Checkpoint not found'}

    merge_context = (checkpoint.agent_state or {}).get('merge_context', {})
    worktree_id = merge_context.get('worktree_id', '')
    agent_id = merge_context.get('agent_id', '')
    node_id = merge_context.get('node_id', '')
    retry_count = merge_context.get('retry_count', 0)

    logger.info(
        f"{tag} Processing merge completion for {worktree_id} "
        f"(agent={agent_id}, node={node_id}, retry={retry_count})"
    )

    try:
        execution_round = ExecutionRound.objects.select_related(
            'project', 'tenant'
        ).get(id=execution_round_id)
    except ExecutionRound.DoesNotExist:
        logger.error(f"{tag} ExecutionRound {execution_round_id} not found")
        return {'status': 'error'}

    # Check if Claude Code execution succeeded or failed
    tool_results = checkpoint.tool_results or {}
    has_error = False
    for tool_id, result in tool_results.items():
        if isinstance(result, dict) and result.get('error'):
            has_error = True
            logger.warning(f"{tag} Tool {tool_id} had error: {result.get('error')}")

    if not has_error:
        # 检查 Claude Code 输出中是否有冲突标记残留
        tool_output = ''
        for tool_id, result in tool_results.items():
            if isinstance(result, dict):
                tool_output += str(result.get('result', ''))

        conflict_markers = ['<<<<<<<', '>>>>>>>', 'CONFLICT']
        has_conflict_residue = any(marker in tool_output for marker in conflict_markers)

        if has_conflict_residue and 'resolve' not in tool_output.lower():
            logger.warning(f"{tag} Possible conflict markers in merge output for {worktree_id}")

        # Claude Code completed the merge successfully
        logger.info(f"{tag} Merge completed successfully by Claude Code")

        # 可观测：merge_resolved
        _publish_merge_event(execution_round, 'merge_resolved', node_id, worktree_id,
                             message=f'合并完成')

        _on_merge_success(execution_round_id, node_id, worktree_id, method='claude_code')
        return {'status': 'merged', 'method': 'claude_code'}

    # Claude Code had an error — try retry or force-complete
    max_merge_retries = 2
    if retry_count < max_merge_retries:
        logger.info(
            f"{tag} Merge failed, sending conflict to agent {agent_id} "
            f"(retry {retry_count + 1}/{max_merge_retries})"
        )
        _send_conflict_to_agent(
            execution_round_id, agent_id, node_id, worktree_id,
            [], retry_count + 1,
        )
        return {
            'status': 'conflict_retry',
            'retry_count': retry_count + 1,
        }
    else:
        # Max retries exceeded, force-complete to avoid deadlock
        logger.warning(
            f"{tag} Max merge retries exceeded, force-completing {worktree_id}"
        )

        # 可观测：merge_fallback
        _publish_merge_event(execution_round, 'merge_fallback', node_id, worktree_id,
                             message=f'超过重试限制，强制完成')

        _on_merge_success(execution_round_id, node_id, worktree_id, method='force_complete')
        return {'status': 'force_complete', 'reason': 'max_retries_exceeded'}


def _check_preview_health(preview_url: str, timeout: int = 10) -> bool:
    """Check if preview URL is accessible.

    Args:
        preview_url (`str`):
            The URL to check
        timeout (`int`, optional):
            Request timeout in seconds

    Returns:
        `bool`:
            True if preview responds with 2xx/3xx status
    """
    import urllib.request
    import urllib.error

    try:
        req = urllib.request.Request(preview_url, method='GET')
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 400
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError):
        return False


def _push_restart_preview_to_container(
    execution_round,
    session,
) -> str:
    """Push a lightweight restart_preview task to the container's Task Agent.

    Unlike start_preview_in_container which invokes Claude CLI (taking minutes),
    this directly re-executes the existing start.sh script (taking seconds).

    Args:
        execution_round:
            ExecutionRound instance
        session:
            PreviewSession instance with preview_config

    Returns:
        `str`:
            The generated task_id
    """
    import uuid
    import json
    import redis

    from django.conf import settings

    task_id = str(uuid.uuid4())
    project_id = str(execution_round.project_id)

    backend_url = getattr(
        settings, 'BACKEND_URL', 'https://mainapi.yisuitec.com',
    )
    callback_url = f"{backend_url}/api/v1/execution/preview/callback/"

    ecs_context = execution_round.ecs_context or {}
    task_arn = ecs_context.get('task_arn', '')
    task_arn_suffix = task_arn.split('/')[-1] if task_arn else ''

    port = session.exposed_port or 8081

    task_request = {
        'task_id': task_id,
        'checkpoint_id': str(session.id),
        'execution_round_id': str(execution_round.id),
        'tool_call': {},
        'callback_url': callback_url,
        'timeout': 60,
        'task_type': 'restart_preview',
        'is_preview': True,
        'session_id': str(session.id),
        'worktree_dir': '/workspace/delivery',
        'preview_port': port,
    }

    redis_url = getattr(
        settings, 'CELERY_BROKER_URL', 'redis://localhost:6379/0',
    )
    redis_client = redis.from_url(redis_url)

    queue_name = (
        f"claudecode:tasks:{project_id}:{task_arn_suffix}"
        if task_arn_suffix
        else f"claudecode:tasks:{project_id}"
    )

    redis_client.lpush(queue_name, json.dumps(task_request))
    logger.info(
        f"[_push_restart_preview] Task {task_id} pushed to {queue_name} "
        f"(port={port})"
    )
    return task_id


def _ensure_preview_for_acceptance(execution_round) -> dict:
    """Submit preview startup/restart and return expected URL immediately.

    This function is **non-blocking**: it fires off the preview task and
    returns the expected URL without waiting for it to become healthy.
    The acceptance Agent running in the container will wait for the
    preview itself (as instructed in the prompt).

    Logic:
    1. If PreviewSession already running + healthy → return URL (status=running)
    2. If existing session unhealthy/stopped but has config → lightweight restart
       (fire-and-forget) and return expected URL (status=starting)
    3. If no session, check PreviewDecisionService:
       a. Not needed → return not_applicable
       b. Needed → submit full preview task (fire-and-forget), return
          expected URL (status=starting)

    Args:
        execution_round:
            ExecutionRound instance (with project/tenant preloaded)

    Returns:
        `dict`:
            Keys: preview_url (str|None), entry_files (list|None),
            status ('running'|'starting'|'not_applicable'|'unavailable')
    """
    tag = "[_ensure_preview]"

    # 1. Check existing preview session
    existing = None
    try:
        from execution.models import PreviewSession

        existing = PreviewSession.objects.filter(
            execution_round=execution_round,
        ).first()
        if existing and existing.status == 'running':
            url = existing.preview_url
            if url and _check_preview_health(url):
                entry_files = (existing.preview_config or {}).get(
                    'entry_files', [],
                )
                logger.info(f"{tag} Preview already running: {url}")
                return {
                    'preview_url': url,
                    'entry_files': entry_files,
                    'status': 'running',
                }
            else:
                # DB says running but health check failed → mark stopped
                existing.status = 'stopped'
                existing.status_message = (
                    'Health check failed during acceptance'
                )
                existing.save(
                    update_fields=['status', 'status_message'],
                )
                logger.warning(
                    f"{tag} Existing preview unhealthy, "
                    f"marked as stopped for restart"
                )
    except Exception as e:
        logger.warning(f"{tag} Error checking existing preview: {e}")

    # 2. If existing session has config → lightweight restart (fire-and-forget)
    if existing and existing.preview_config and existing.preview_url:
        try:
            logger.info(
                f"{tag} Submitting lightweight restart "
                f"(session {existing.preview_hash})"
            )
            existing.status = 'building'
            existing.status_message = 'Lightweight restart submitted'
            existing.save(update_fields=['status', 'status_message'])

            _push_restart_preview_to_container(execution_round, existing)

            url = existing.preview_url
            entry_files = (existing.preview_config or {}).get(
                'entry_files', [],
            )
            logger.info(f"{tag} Returning expected URL: {url} (starting)")
            return {
                'preview_url': url,
                'entry_files': entry_files,
                'status': 'starting',
            }
        except Exception as e:
            logger.warning(f"{tag} Lightweight restart error: {e}")

    # 3. No usable session → check if preview is needed at all
    try:
        from execution.models import ExecutionArtifact
        from execution.preview_service import PreviewDecisionService
        from execution.preview_tasks import (
            _run_async,
            start_preview_in_container,
        )

        artifacts = list(
            ExecutionArtifact.objects.filter(
                execution_round=execution_round,
            )
        )

        service = PreviewDecisionService()
        decision = _run_async(
            service.should_start_preview(
                artifacts=artifacts,
                ecs_context=execution_round.ecs_context,
            )
        )

        logger.info(
            f"{tag} Decision: needs_preview={decision.needs_preview}, "
            f"type={decision.preview_type}, reason={decision.reason}"
        )

        if not decision.needs_preview:
            return {
                'preview_url': None,
                'entry_files': None,
                'status': 'not_applicable',
            }

        # Submit preview task (synchronous .apply() is fast — just
        # creates session, pre-fills container IP, pushes to Redis queue)
        config = {
            'install_command': decision.config.install_command,
            'build_command': decision.config.build_command,
            'start_command': decision.config.start_command,
            'port': decision.config.port,
            'healthcheck_path': decision.config.healthcheck_path,
        }
        start_preview_in_container.apply(
            args=[],
            kwargs={
                'execution_round_id': str(execution_round.id),
                'config': config,
                'preview_type': decision.preview_type,
            },
        )

        # Read back session to get the expected URL
        session = PreviewSession.objects.filter(
            execution_round=execution_round,
        ).first()
        if session and session.preview_url:
            entry_files = (session.preview_config or {}).get(
                'entry_files', [],
            )
            logger.info(
                f"{tag} Preview submitted, expected URL: "
                f"{session.preview_url} (starting)"
            )
            return {
                'preview_url': session.preview_url,
                'entry_files': entry_files,
                'status': 'starting',
            }

        logger.warning(f"{tag} Session created but no preview_url")
        return {
            'preview_url': None,
            'entry_files': None,
            'status': 'unavailable',
        }

    except Exception as e:
        logger.warning(f"{tag} Error ensuring preview: {e}")
        return {
            'preview_url': None,
            'entry_files': None,
            'status': 'unavailable',
        }


@shared_task(bind=True, max_retries=0, time_limit=60, soft_time_limit=55, acks_late=True, reject_on_worker_lost=True)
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

    # Early exit if cancelled
    if _is_cancelled(execution_round_id, 'acceptance_task'):
        return {'status': 'cancelled'}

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

    # Topology: mark acceptance as running
    try:
        _update_topology_nodes_and_publish(execution_round, [('accept.run', 'running')])
    except Exception:
        pass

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
        # Build acceptance prompt (with previous feedback for round 2+)
        previous_feedback = None
        tgs = execution_round.task_graph_state or {}
        if tgs.get('current_round', 1) > 1:
            previous_feedback = tgs.get('last_acceptance_feedback')

        # Ensure preview is available (if applicable)
        preview_info = _ensure_preview_for_acceptance(execution_round)
        logger.info(
            f"[acceptance_task] Preview status: {preview_info.get('status')}, "
            f"url={preview_info.get('preview_url')}"
        )

        # 构建多步验收
        steps = _build_acceptance_steps(execution_round, previous_feedback)
        first_step = steps[0]
        first_step['status'] = 'running'

        # Create checkpoint（只放第一步的 tool_call）
        checkpoint = ExecutionCheckpoint.objects.create(
            execution_round=execution_round,
            tenant=execution_round.tenant,
            agent_id='acceptance_agent',
            node_id='acceptance_validation',
            agent_state={
                'preview_status': preview_info.get('status'),
                'acceptance_phase': 'technical',
                'preview_url': preview_info.get('preview_url'),
                'entry_files': preview_info.get('entry_files'),
                # 多步验收状态
                'acceptance_steps': steps,
                'current_step_index': 0,
            },
            llm_messages=[],
            current_iteration=0,
            pending_tool_calls=[first_step['tool_call']],
            tool_results={},
            status='suspended',
        )

        logger.info(
            f"[acceptance_task] Created multi-step acceptance checkpoint "
            f"{checkpoint.id} with {len(steps)} steps"
        )

        # 提交第一步
        execute_tool_task_async.delay(
            execution_round_id,
            str(checkpoint.id),
            first_step['tool_call'],
            is_acceptance=True,
        )

        return {
            'status': 'scheduled',
            'checkpoint_id': str(checkpoint.id),
            'tool_call_id': first_step['tool_call_id'],
            'total_steps': len(steps),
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


def _extract_step_summary(result) -> str:
    """从工具结果中提取简短摘要。

    Args:
        result: 工具执行结果

    Returns:
        `str`:
            截取前 500 字符的摘要
    """
    if isinstance(result, dict) and result.get('error'):
        return f"Error: {result.get('message', 'Unknown error')}"
    text = _extract_text_from_result(result)
    if not text:
        return 'No output'
    return text[:500]


def _synthesize_failed_acceptance(checkpoint, steps, failed_idx):
    """将 critical 步骤失败合成为 acceptance_completion_task 期望的格式。

    Args:
        checkpoint: ExecutionCheckpoint 实例
        steps: 多步验收步骤列表
        failed_idx: 失败步骤的索引
    """
    failed_step = steps[failed_idx]
    result = checkpoint.tool_results.get(failed_step['tool_call_id'], {})
    error_msg = (
        result.get('message', '') if isinstance(result, dict) else str(result)
    )

    is_timeout = any(
        kw in error_msg.lower()
        for kw in ['timeout', 'timed out', 'killed', 'oom']
    )

    synthesized = {
        'passed': False,
        'score': 0.0,
        'summary': (
            f'构建验证失败(超时): {error_msg[:200]}'
            if is_timeout
            else f'{failed_step["step_name"]}失败: {error_msg[:200]}'
        ),
        'checks': [{
            'name': failed_step['step_name'],
            'passed': False,
            'output': error_msg[:500],
        }],
    }

    if is_timeout:
        synthesized['_infra_failure'] = True

    checkpoint.tool_results['__synthesized_acceptance__'] = synthesized
    checkpoint.agent_state['acceptance_steps'] = steps
    checkpoint.save(update_fields=['tool_results', 'agent_state', 'updated_at'])


def _synthesize_final_acceptance(checkpoint, steps):
    """将多步结果合成为 acceptance_completion_task 期望的格式。

    以 requirement_verify 步骤的结果作为主要验收判定。

    Args:
        checkpoint: ExecutionCheckpoint 实例
        steps: 多步验收步骤列表
    """
    # 找 requirement_verify 步骤的结果（这是主要判定来源）
    req_step = next(
        (s for s in steps if s['step_id'] == 'requirement_verify'), None,
    )
    if req_step:
        req_result = checkpoint.tool_results.get(req_step['tool_call_id'], {})
        if not (isinstance(req_result, dict) and req_result.get('error')):
            # 直接用需求验证的输出作为合成结果
            # （让 _parse_acceptance_via_llm 解析）
            checkpoint.tool_results['__synthesized_acceptance__'] = req_result
            checkpoint.agent_state['acceptance_steps'] = steps
            checkpoint.save(
                update_fields=['tool_results', 'agent_state', 'updated_at'],
            )
            return

    # Fallback: 如果需求验证步也失败了，合成一个汇总结果
    all_summaries = []
    any_failed = False
    for s in steps:
        r = checkpoint.tool_results.get(s['tool_call_id'], {})
        if isinstance(r, dict) and r.get('error'):
            any_failed = True
            all_summaries.append(
                f"[{s['step_name']}] FAILED: {r.get('message', '')[:200]}",
            )
        else:
            text = _extract_text_from_result(r)
            all_summaries.append(
                f"[{s['step_name']}] {(text or 'No output')[:200]}",
            )

    synthesized = {
        'passed': not any_failed,
        'score': 0.3 if any_failed else 0.7,
        'summary': '; '.join(all_summaries)[:500],
        'checks': [{
            'name': s['step_name'],
            'passed': s['status'] == 'completed',
            'output': s.get('result_summary', '')[:200],
        } for s in steps],
    }

    checkpoint.tool_results['__synthesized_acceptance__'] = synthesized
    checkpoint.agent_state['acceptance_steps'] = steps
    checkpoint.save(
        update_fields=['tool_results', 'agent_state', 'updated_at'],
    )


@shared_task(
    bind=True, max_retries=0, time_limit=120, soft_time_limit=110,
    acks_late=True, reject_on_worker_lost=True,
)
def acceptance_step_handler(
    self,
    execution_round_id: str,
    checkpoint_id: str,
):
    """处理技术验收的单步完成回调。

    检查当前步骤结果，决定：
    1. critical 步骤失败 → 合成失败结果 → acceptance_completion_task
    2. 还有下一步 → 追加 tool_call → execute_tool_task_async
    3. 最后一步完成 → 合成最终结果 → acceptance_completion_task

    Args:
        execution_round_id: ExecutionRound UUID
        checkpoint_id: ExecutionCheckpoint UUID
    """
    from execution.models import ExecutionRound, ExecutionCheckpoint

    if _is_cancelled(execution_round_id, 'acceptance_step_handler'):
        return {'status': 'cancelled'}

    checkpoint = ExecutionCheckpoint.objects.get(id=checkpoint_id)
    execution_round = ExecutionRound.objects.select_related(
        'project', 'tenant',
    ).get(id=execution_round_id)

    agent_state = checkpoint.agent_state or {}
    steps = agent_state.get('acceptance_steps', [])
    current_idx = agent_state.get('current_step_index', 0)

    if current_idx >= len(steps):
        # 异常兜底
        acceptance_completion_task.delay(execution_round_id, checkpoint_id)
        return {'status': 'error', 'reason': 'step_index_overflow'}

    current_step = steps[current_idx]
    tool_call_id = current_step['tool_call_id']
    result = checkpoint.tool_results.get(tool_call_id, {})

    # 判断当前步是否成功
    is_error = isinstance(result, dict) and result.get('error', False)
    step_passed = not is_error  # 只要没报错就算通过

    # 如果是需求验证步，需要检查是否有实质输出
    if current_step['step_id'] == 'requirement_verify' and not is_error:
        text = _extract_text_from_result(result)
        step_passed = bool(text and len(text) > 100)

    # 更新步骤状态
    current_step['status'] = 'completed' if step_passed else 'failed'
    current_step['result_summary'] = _extract_step_summary(result)

    logger.info(
        f"[acceptance_step_handler] Step {current_idx} "
        f"({current_step['step_id']}): passed={step_passed}, "
        f"critical={current_step.get('critical')}"
    )

    # 短路：critical 步骤失败
    if not step_passed and current_step.get('critical', False):
        logger.warning(
            f"[acceptance_step_handler] Critical step failed: "
            f"{current_step['step_id']}"
        )
        _synthesize_failed_acceptance(checkpoint, steps, current_idx)
        acceptance_completion_task.delay(execution_round_id, checkpoint_id)
        return {'status': 'critical_failure', 'step': current_step['step_id']}

    # 检查是否还有下一步
    next_idx = current_idx + 1
    if next_idx < len(steps):
        next_step = steps[next_idx]
        next_step['status'] = 'running'

        # 注入上一步摘要到下一步 prompt
        if step_passed and current_step.get('result_summary'):
            prev_summary = current_step['result_summary']
            next_prompt = next_step['tool_call']['input']['prompt']
            next_step['tool_call']['input']['prompt'] = (
                f"## 上一步结果\n{prev_summary}\n\n---\n\n{next_prompt}"
            )

        # 追加到 pending_tool_calls
        from django.db import transaction
        with transaction.atomic():
            cp = ExecutionCheckpoint.objects.select_for_update().get(
                id=checkpoint_id,
            )
            cp.pending_tool_calls.append(next_step['tool_call'])
            agent_state['current_step_index'] = next_idx
            agent_state['acceptance_steps'] = steps
            cp.agent_state = agent_state
            cp.status = 'suspended'
            cp.save(update_fields=[
                'pending_tool_calls', 'agent_state', 'status', 'updated_at',
            ])

        # 提交下一步
        execute_tool_task_async.delay(
            execution_round_id,
            str(cp.id),
            next_step['tool_call'],
            is_acceptance=True,
        )

        # 发布进度
        try:
            from observability.pubsub import publish_execution_progress
            publish_execution_progress(
                execution_round_id=execution_round_id,
                tenant_id=str(execution_round.tenant_id),
                status=execution_round.status,
                phase='acceptance',
                current_agent='acceptance_agent',
                message=(
                    f'验收步骤 {current_idx + 1}/3 完成: '
                    f'{current_step["step_name"]}'
                ),
            )
        except Exception:
            pass

        return {
            'status': 'continuing',
            'completed_step': current_step['step_id'],
            'next_step': next_step['step_id'],
        }

    else:
        # 最后一步完成 → 合成最终结果
        _synthesize_final_acceptance(checkpoint, steps)
        acceptance_completion_task.delay(execution_round_id, checkpoint_id)
        return {
            'status': 'all_steps_completed',
            'step_count': len(steps),
        }


@shared_task(bind=True, max_retries=0, time_limit=120, soft_time_limit=110, acks_late=True, reject_on_worker_lost=True)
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

    # Early exit if cancelled
    if _is_cancelled(execution_round_id, 'acceptance_completion_task'):
        return {'status': 'cancelled'}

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
            # 优先读取多步合成结果
            result_data = tool_results.get('__synthesized_acceptance__')
            _is_synthesized = result_data is not None
            if not result_data:
                # 兼容旧模式：单步验收
                result_data = list(tool_results.values())[0]

            # 检查是否为基础设施故障（超时/OOM），不应触发修复循环
            _is_infra = (
                isinstance(result_data, dict)
                and result_data.get('_infra_failure')
            )

            # 已经是结构化合成结果（含 passed/score）的，跳过 LLM 解析
            if (
                _is_synthesized
                and isinstance(result_data, dict)
                and 'score' in result_data
                and 'passed' in result_data
            ):
                acceptance_result = result_data
                logger.info(
                    "[acceptance_completion_task] Using pre-synthesized "
                    "result: passed=%s, score=%s",
                    result_data.get('passed'),
                    result_data.get('score'),
                )
            else:
                acceptance_result = _parse_acceptance_via_llm(
                    result_data, execution_round,
                )

            # 传递基础设施故障标记
            if _is_infra:
                acceptance_result['_infra_failure'] = True

            # --- Garbage output retry logic ---
            if acceptance_result.get('_garbage_retry'):
                _MAX_ACCEPTANCE_RETRIES = 2
                tgs = execution_round.task_graph_state or {}
                retry_count = tgs.get('acceptance_retry_count', 0)

                if retry_count < _MAX_ACCEPTANCE_RETRIES:
                    # Bump retry counter
                    tgs['acceptance_retry_count'] = retry_count + 1
                    execution_round.task_graph_state = tgs
                    # Clear acceptance_map guard so acceptance_task can run again
                    execution_round.acceptance_map = None
                    execution_round.save(
                        update_fields=['task_graph_state', 'acceptance_map', 'updated_at'],
                    )
                    # Mark current checkpoint as failed
                    checkpoint.status = 'failed'
                    checkpoint.save(update_fields=['status', 'updated_at'])

                    logger.warning(
                        "[acceptance_completion_task] Garbage output detected, "
                        "retrying acceptance (attempt %d/%d)",
                        retry_count + 1, _MAX_ACCEPTANCE_RETRIES,
                    )
                    acceptance_task.delay(execution_round_id)
                    return {
                        'status': 'retrying_acceptance',
                        'retry_count': retry_count + 1,
                        'reason': acceptance_result.get('summary', 'garbage output'),
                    }
                else:
                    logger.error(
                        "[acceptance_completion_task] Garbage output after %d retries, "
                        "treating as failed acceptance",
                        retry_count,
                    )
                # If max retries exceeded, fall through to normal failure handling
                acceptance_result.pop('_garbage_retry', None)

            # Normalize semantic keys to req-001 format
            acceptance_result = _normalize_acceptance_keys(
                acceptance_result, execution_round,
            )

        # 判断结果格式并计算总体通过/分数
        is_per_req = _is_per_requirement_format(acceptance_result)
        if is_per_req:
            overall_passed = all(
                v.get('is_passed') for v in acceptance_result.values()
            )
            pass_rates = [v.get('pass_rate', 0.0) for v in acceptance_result.values()]
            overall_score = sum(pass_rates) / len(pass_rates) if pass_rates else 0.0
            overall_summary = (
                '所有需求验收通过' if overall_passed
                else f'{sum(1 for v in acceptance_result.values() if not v.get("is_passed"))}/{len(acceptance_result)} 个需求未通过'
            )
        else:
            overall_passed = acceptance_result.get('passed', False)
            overall_score = acceptance_result.get('score', 0.0)
            overall_summary = acceptance_result.get('summary', '')

        logger.info(
            f"[acceptance_completion_task] Parsed result: "
            f"passed={overall_passed}, score={overall_score}, "
            f"format={'per_requirement' if is_per_req else 'overall'}"
        )

        # Mark checkpoint as completed
        checkpoint.mark_completed()

        # Update acceptance_map
        execution_round.acceptance_map = acceptance_result

        # Store acceptance feedback for next round's fix tasks
        save_fields = ['acceptance_map', 'updated_at']
        if not overall_passed:
            tgs = execution_round.task_graph_state or {}
            if is_per_req:
                # 从按需求格式中提取失败项作为 failed_checks
                failed_checks = []
                for req_id, req_result in acceptance_result.items():
                    if not req_result.get('is_passed'):
                        for cr in req_result.get('criteria_results', []):
                            if not cr.get('passed', True):
                                failed_checks.append({
                                    'name': f"{req_id}: {cr.get('criterion', '未知')}",
                                    'output': cr.get('reason', '未通过'),
                                })
                        # 如果没有 criteria_results 但整体未通过，也记录
                        if not failed_checks or not req_result.get('criteria_results'):
                            failed_checks.append({
                                'name': req_id,
                                'output': f"需求未通过 (pass_rate={req_result.get('pass_rate', 0)})",
                            })
            else:
                failed_checks = [
                    c for c in acceptance_result.get('checks', [])
                    if not c.get('passed', True)
                ]

            # Extract supplemental search hints from acceptance result
            needs_more_info = acceptance_result.get('needs_more_info', False)
            search_keywords = acceptance_result.get('search_keywords', [])

            # Build detailed per-requirement failure info for fix guidance
            failed_requirement_details = []
            if is_per_req:
                structured = _get_structured_requirements(execution_round)
                structured_map = {}
                if structured:
                    for sr in structured:
                        structured_map[sr['id']] = sr
                for req_id, req_result in acceptance_result.items():
                    if not req_result.get('is_passed'):
                        req_content = ""
                        sr_item = structured_map.get(req_id)
                        if sr_item:
                            req_content = sr_item['content']
                        failed_criteria = [
                            cd for cd in req_result.get('criteria_results', [])
                            if not cd.get('passed', True)
                        ]
                        failed_requirement_details.append({
                            'req_id': req_id,
                            'req_content': req_content,
                            'pass_rate': req_result.get('pass_rate', 0),
                            'criteria_details': failed_criteria,
                        })

            tgs['last_acceptance_feedback'] = {
                'round': tgs.get('current_round', 1),
                'score': overall_score,
                'summary': overall_summary,
                'failed_checks': failed_checks,
                'failed_requirement_details': failed_requirement_details,
                'needs_more_info': bool(needs_more_info),
                'search_keywords': search_keywords if isinstance(search_keywords, list) else [],
            }
            execution_round.task_graph_state = tgs
            save_fields.append('task_graph_state')
            logger.info(
                f"[acceptance_completion_task] Stored acceptance feedback: "
                f"score={overall_score}, "
                f"failed_checks={len(failed_checks)}"
            )

        # 构建 parsed_spec（如果尚未设置）
        if not execution_round.parsed_spec:
            requirements_list = _get_structured_requirements(execution_round)
            if requirements_list:
                execution_round.parsed_spec = {"requirements": requirements_list}
                save_fields.append('parsed_spec')

        # 计算需求统计
        total_reqs = len(
            (execution_round.parsed_spec or {}).get('requirements', [])
        )
        execution_round.total_requirements = total_reqs
        if is_per_req:
            passed_count = sum(
                1 for v in acceptance_result.values() if v.get('is_passed')
            )
            failed_count = len(acceptance_result) - passed_count
        else:
            if overall_passed:
                passed_count, failed_count = total_reqs, 0
            else:
                pass_rate = overall_score
                passed_count = int(total_reqs * pass_rate)
                failed_count = total_reqs - passed_count
        execution_round.passed_requirements = passed_count
        execution_round.failed_requirements = failed_count
        save_fields.extend([
            'total_requirements', 'passed_requirements', 'failed_requirements',
        ])

        execution_round.save(update_fields=save_fields)

        # 提前计算 current_round，后续保存报告和分支判断共用
        current_round = (
            execution_round.task_graph_state.get('current_round', 1)
            if execution_round.task_graph_state else 1
        )

        # 保存 MD 格式的验收报告为 artifact
        try:
            if tool_results:
                # 优先使用需求验证步骤的原始结果（多步验收场景）
                result_data_for_report = None
                cp_steps = (checkpoint.agent_state or {}).get(
                    'acceptance_steps', [],
                )
                for s in cp_steps:
                    if s.get('step_id') == 'requirement_verify':
                        result_data_for_report = tool_results.get(
                            s['tool_call_id'],
                        )
                        break
                if not result_data_for_report:
                    result_data_for_report = list(tool_results.values())[0]
                report_text = _extract_report_text(result_data_for_report)
                if report_text:
                    artifact_id = _save_acceptance_report(
                        execution_round, report_text, current_round,
                    )
                    if artifact_id:
                        logger.info(
                            f"[acceptance_completion_task] Saved acceptance report "
                            f"artifact: {artifact_id}"
                        )
        except Exception as e:
            logger.warning(
                f"[acceptance_completion_task] Failed to save acceptance report: {e}"
            )

        # 发布 round_completed 事件
        try:
            from observability.pubsub import publish_round_completed

            tenant_id = (
                str(execution_round.tenant_id) if execution_round.tenant_id else ''
            )
            if tenant_id:
                publish_round_completed(
                    execution_round_id=str(execution_round.id),
                    tenant_id=tenant_id,
                    round_number=execution_round.round_number,
                    status='completed' if overall_passed else 'failed',
                    total_requirements=execution_round.total_requirements,
                    passed_requirements=execution_round.passed_requirements,
                    failed_requirements=execution_round.failed_requirements,
                    summary=overall_summary,
                )
        except Exception as e:
            logger.warning(
                f"[acceptance_completion_task] Failed to publish round_completed: {e}"
            )

        # Check acceptance phase from checkpoint
        acceptance_phase = (checkpoint.agent_state or {}).get(
            'acceptance_phase', 'technical',
        )

        # Get execution options
        options = execution_round.options or {}
        max_rounds = options.get('max_rounds', 3)

        # --- Phase routing ---
        if acceptance_phase == 'technical' and overall_passed:
            # Technical acceptance passed → trigger user acceptance (phase 2)
            logger.info(
                "[acceptance_completion_task] Technical acceptance passed "
                f"(score={overall_score}), triggering user acceptance"
            )
            user_acceptance_task.delay(execution_round_id)
            return {
                'status': 'technical_passed',
                'score': overall_score,
                'round': current_round,
                'next_phase': 'user',
            }

        if acceptance_phase == 'user':
            # User acceptance completed → merge with technical result and finalize
            # The acceptance_map already contains the user acceptance result;
            # technical result was saved in task_graph_state during phase 1.
            logger.info(
                f"[acceptance_completion_task] User acceptance completed: "
                f"passed={overall_passed}, score={overall_score}"
            )

        # 基础设施故障（超时/OOM）不应触发修复循环
        if not overall_passed and acceptance_result.get('_infra_failure'):
            logger.warning(
                "[acceptance_completion_task] Infrastructure failure "
                "(timeout/OOM), skipping fix cycle to avoid wasteful retries"
            )
            finalize_execution_task.delay(
                execution_round_id,
                failed=True,
                error_message=(
                    '验收基础设施故障（超时/OOM），请检查容器资源配置'
                ),
            )
            return {'status': 'infra_failure', 'score': overall_score}

        # Decide next action (for technical failure or user acceptance completion)
        if overall_passed or current_round >= max_rounds:
            # Execution complete - trigger finalization
            logger.info(
                f"[acceptance_completion_task] Finalizing: "
                f"passed={overall_passed}, round={current_round}/{max_rounds}, "
                f"phase={acceptance_phase}"
            )
            # Topology: acceptance completed → start delivery
            try:
                _update_topology_nodes_and_publish(execution_round, [
                    ('accept.run', 'completed'),
                    ('deliver.merge', 'running'),
                ])
            except Exception:
                pass
            finalize_execution_task.delay(
                execution_round_id,
                failed=not overall_passed,
                error_message=(
                    '' if overall_passed
                    else overall_summary or 'Acceptance failed'
                ),
            )
            return {
                'status': 'accepted' if overall_passed else 'max_rounds_reached',
                'score': overall_score,
                'round': current_round,
            }
        else:
            # Continue to next round
            logger.info(
                f"[acceptance_completion_task] Round {current_round} not accepted "
                f"(phase={acceptance_phase}), triggering round {current_round + 1}"
            )
            # Topology: acceptance retrying
            try:
                _update_topology_nodes_and_publish(execution_round, [
                    ('accept.run', 'retrying'),
                ])
            except Exception:
                pass
            round_orchestrator_task.delay(
                execution_round_id,
                round_number=current_round + 1,
            )
            return {
                'status': 'continuing',
                'score': overall_score,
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


@shared_task(bind=True, max_retries=0, time_limit=60, soft_time_limit=55, acks_late=True, reject_on_worker_lost=True)
def user_acceptance_task(
    self,
    execution_round_id: str,
):
    """Run user acceptance validation (phase 2) after technical acceptance passes.

    This task:
    1. Builds user acceptance prompt (focused on UX, screenshots)
    2. Creates ExecutionCheckpoint with acceptance_phase='user'
    3. Schedules execute_tool_task_async with is_acceptance=True
    4. Returns immediately (releases Worker)

    Args:
        execution_round_id: UUID of the ExecutionRound
    """
    import uuid
    from execution.models import ExecutionRound, ExecutionCheckpoint

    if _is_cancelled(execution_round_id, 'user_acceptance_task'):
        return {'status': 'cancelled'}

    logger.info(f"[user_acceptance_task] Starting user acceptance for {execution_round_id}")

    try:
        execution_round = ExecutionRound.objects.select_related(
            'project', 'tenant'
        ).get(id=execution_round_id)
    except ExecutionRound.DoesNotExist:
        logger.error(f"ExecutionRound {execution_round_id} not found")
        return {'status': 'error', 'error': 'ExecutionRound not found'}

    if not execution_round.ecs_context:
        logger.error(f"[user_acceptance_task] No ECS context for {execution_round_id}")
        finalize_execution_task.delay(
            execution_round_id,
            failed=True,
            error_message='No ECS context for user acceptance',
        )
        return {'status': 'error', 'error': 'No ECS context'}

    try:
        # Get preview info (may have been set up during technical acceptance)
        preview_info = _ensure_preview_for_acceptance(execution_round)
        logger.info(
            f"[user_acceptance_task] Preview status: {preview_info.get('status')}, "
            f"url={preview_info.get('preview_url')}"
        )

        # 获取项目上下文供 Agent 判断验证工具
        project = execution_round.project
        artifact_type = getattr(project, 'artifact_type', '') or ''
        deliverables = getattr(project, 'deliverables', []) or []

        user_prompt = _build_user_acceptance_prompt(
            execution_round,
            preview_url=preview_info.get('preview_url'),
            entry_files=preview_info.get('entry_files'),
            artifact_type=artifact_type,
            deliverables=deliverables,
        )

        tool_call_id = f"user_acceptance_{uuid.uuid4().hex[:8]}"
        tool_call = {
            'id': tool_call_id,
            'name': 'claude_code_edit',
            'input': {
                'prompt': user_prompt,
            },
        }

        checkpoint = ExecutionCheckpoint.objects.create(
            execution_round=execution_round,
            tenant=execution_round.tenant,
            agent_id='acceptance_agent',
            node_id='user_acceptance_validation',
            agent_state={
                'acceptance_phase': 'user',
                'preview_status': preview_info.get('status'),
                'preview_url': preview_info.get('preview_url'),
                'entry_files': preview_info.get('entry_files'),
            },
            llm_messages=[],
            current_iteration=0,
            pending_tool_calls=[tool_call],
            tool_results={},
            status='suspended',
        )

        logger.info(
            f"[user_acceptance_task] Created user acceptance checkpoint {checkpoint.id}"
        )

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
        logger.error(f"[user_acceptance_task] Failed: {error_msg}")
        import traceback
        logger.error(f"[user_acceptance_task] Traceback: {traceback.format_exc()}")

        finalize_execution_task.delay(
            execution_round_id,
            failed=True,
            error_message=error_msg,
        )

        return {'status': 'error', 'error': error_msg}


@shared_task(bind=True, max_retries=0, time_limit=60, soft_time_limit=55, acks_late=True, reject_on_worker_lost=True)
def finalize_execution_task(
    self,
    execution_round_id: str,
    failed: bool = False,
    error_message: str = '',
):
    """Finalize project execution (all rounds, all Agents completed).

    Normal path (not failed, has ECS context):
      - Push finalize task to container (build + S3 upload)
      - Start timeout watchdog
      - Return immediately (Worker released in <5s)

    Failed path (failed=True or no ECS context):
      - Directly perform DB operations (no build/sync needed)

    Args:
        execution_round_id: UUID of the ExecutionRound
        failed: Whether execution failed
        error_message: Error message if failed
    """
    from execution.models import ExecutionRound

    logger.info(f"[finalize_execution_task] Finalizing round {execution_round_id}")

    try:
        execution_round = ExecutionRound.objects.select_related(
            'project', 'tenant'
        ).get(id=execution_round_id)
    except ExecutionRound.DoesNotExist:
        logger.error(f"ExecutionRound {execution_round_id} not found")
        return {'status': 'error', 'error': 'ExecutionRound not found'}

    try:
        ecs_context = execution_round.ecs_context or {}

        # Normal path: push to container for async build + upload
        if not failed and ecs_context.get('task_arn'):
            from django.conf import settings

            # Build S3 prefix
            tenant_id = str(execution_round.tenant.id) if execution_round.tenant else ''
            project_id = execution_round.project_id
            s3_bucket = getattr(settings, 'AWS_STORAGE_BUCKET_NAME', 'hivecore-media')
            if tenant_id and project_id:
                s3_prefix = f"tenants/{tenant_id}/projects/{project_id}/executions/{execution_round.id}"
            elif tenant_id:
                s3_prefix = f"tenants/{tenant_id}/executions/{execution_round.id}"
            else:
                s3_prefix = f"artifacts/{execution_round.id}"

            # Push finalize task to container
            finalize_task_id = _push_finalize_task_to_container(
                execution_round,
                s3_bucket=s3_bucket,
                s3_prefix=s3_prefix,
            )

            # Store finalize_task_id in ecs_context for callback verification
            ecs_context['finalize_task_id'] = finalize_task_id
            ecs_context['finalize_completed'] = False
            execution_round.ecs_context = ecs_context
            execution_round.save(update_fields=['ecs_context', 'updated_at'])

            # Start timeout watchdog (5 minutes)
            finalize_timeout_watchdog.apply_async(
                args=[execution_round_id, finalize_task_id],
                countdown=300,
            )

            logger.info(
                f"[finalize_execution_task] Finalize task {finalize_task_id} pushed to container, "
                f"watchdog scheduled. Worker released."
            )
            return {
                'status': 'pushed_to_container',
                'finalize_task_id': finalize_task_id,
            }

        # Failed path or no ECS context: direct DB operations
        logger.info(
            f"[finalize_execution_task] Direct finalization "
            f"(failed={failed}, has_ecs={'task_arn' in ecs_context})"
        )
        result = _finalize_db_operations(
            execution_round,
            failed=failed,
            error_message=error_message,
        )
        return result

    except Exception as e:
        error_msg = f"{type(e).__name__}: {str(e)}"
        logger.error(f"[finalize_execution_task] Failed: {error_msg}")

        # Mark as failed if finalization itself fails
        execution_round.fail(f"Finalization failed: {error_msg}")

        return {'status': 'error', 'error': error_msg}


def _cleanup_old_worktrees(execution_round):
    """清理上一轮的 agent worktrees，使新一轮从最新 delivery 创建。

    每个 Agent 在 /workspace/working/{agent_id} 的 git worktree 中工作。
    清理后，新一轮的 create_agent_worktree 会从最新 delivery（main 分支）重新创建。

    Args:
        execution_round: ExecutionRound 实例
    """
    from asgiref.sync import async_to_sync
    from agentscope.scripts._aws_runtime import AWSRuntimeWorkspace

    ecs_context = execution_round.ecs_context
    if not ecs_context or not ecs_context.get('task_arn'):
        logger.warning("[_cleanup_old_worktrees] No ECS context, skipping worktree cleanup")
        return

    try:
        workspace = AWSRuntimeWorkspace(
            execution_id=str(execution_round.id),
            tenant_id=str(execution_round.tenant_id) if execution_round.tenant_id else '',
            project_id=str(execution_round.project_id) if execution_round.project_id else None,
            cluster_name=ecs_context.get('cluster', 'hivecore-cluster'),
            region=ecs_context.get('region', 'ap-northeast-1'),
        )
        async_to_sync(workspace.attach)(ecs_context.get('task_arn'))

        # 删除所有 agent 工作目录
        result = async_to_sync(workspace.exec)("rm -rf /workspace/working/*")
        logger.info(f"[_cleanup_old_worktrees] Removed working dirs: {result}")

        # 设置 safe.directory 避免容器中所有权不匹配问题
        async_to_sync(workspace.exec)("git config --global --add safe.directory '*'")

        # 清理 git worktree 引用
        result = async_to_sync(workspace.exec)("cd /workspace/delivery && git worktree prune")
        logger.info(f"[_cleanup_old_worktrees] Pruned worktrees: {result}")
    except Exception as e:
        logger.warning(f"[_cleanup_old_worktrees] Failed (non-fatal): {e}")


def _build_fix_task_graph(execution_round, previous_state: dict, feedback: dict) -> dict | None:
    """基于上轮验收反馈构建修复任务图。

    从上轮 task_graph_state 提取 agent 列表，为失败检查点创建修复节点。
    如果无法构建（无具体失败点），返回 None 以回退到全量重建。

    Args:
        execution_round: ExecutionRound 实例
        previous_state: 上轮 task_graph_state
        feedback: last_acceptance_feedback 字典

    Returns:
        修复任务图状态字典，或 None（回退到全量重建）
    """
    failed_checks = feedback.get('failed_checks', [])
    if not failed_checks:
        logger.info("[_build_fix_task_graph] No specific failed checks, falling back to full rebuild")
        return None

    # 从上轮状态提取 agent 信息
    prev_nodes = previous_state.get('nodes', [])
    if not prev_nodes:
        logger.info("[_build_fix_task_graph] No previous nodes, falling back to full rebuild")
        return None

    # 使用上轮的第一个 agent 作为修复 agent（通常是主开发 agent）
    # 多 agent 场景下，可以根据失败检查点匹配对应 agent
    primary_agent = None
    for node in prev_nodes:
        if node.get('agent_id'):
            primary_agent = {
                'agent_id': node['agent_id'],
                'agent_name': node.get('agent_name', node['agent_id']),
            }
            break

    if not primary_agent:
        logger.info("[_build_fix_task_graph] No agent found in previous state, falling back")
        return None

    # 构建修复需求描述
    fix_items = []
    for check in failed_checks:
        name = check.get('name', '未知检查')
        output = check.get('output', '无详情')
        fix_items.append(f"- {name}: {output}")

    # 构建逐需求修复指引（如果有详细的失败需求信息）
    detailed_guidance = ""
    failed_req_details = feedback.get('failed_requirement_details', [])
    if failed_req_details:
        guidance_parts = ["## 逐需求修复指引\n"]
        for frd in failed_req_details:
            req_id = frd.get('req_id', '未知')
            req_content = frd.get('req_content', '')
            pass_rate = frd.get('pass_rate', 0)
            guidance_parts.append(
                f"### {req_id}: {req_content}\n"
                f"当前通过率: {pass_rate * 100:.0f}%"
            )
            criteria_details = frd.get('criteria_details', [])
            if criteria_details:
                guidance_parts.append("未通过的交付标准:")
                for cd in criteria_details:
                    criterion = cd.get('criterion', '未知标准')
                    reason = cd.get('reason', '未提供原因')
                    guidance_parts.append(
                        f"  - **{criterion}**\n"
                        f"    失败原因: {reason}"
                    )
            guidance_parts.append("")
        guidance_parts.append(
            "## 修复注意事项\n"
            "1. 请先阅读失败原因中提到的具体文件，理解现有实现\n"
            "2. 只修改需要修复的部分，不要重写无关代码\n"
            "3. 修复后请自行验证修改是否生效"
        )
        detailed_guidance = "\n".join(guidance_parts)

    fix_requirement = (
        f"修复上一轮验收失败的问题（得分: {feedback.get('score', 0)}）:\n"
        f"验收摘要: {feedback.get('summary', '无')}\n"
        f"失败项:\n" + "\n".join(fix_items)
    )
    if detailed_guidance:
        fix_requirement += f"\n\n{detailed_guidance}"

    fix_node_id = f"fix_round_{previous_state.get('current_round', 1) + 1}"
    fix_node = {
        'node_id': fix_node_id,
        'agent_id': primary_agent['agent_id'],
        'agent_name': primary_agent['agent_name'],
        'requirement': fix_requirement,
        'dependencies': [],
        'status': 'pending',
        'metadata': {
            'is_fix_task': True,
            'fix_feedback': feedback,
        },
    }

    fix_state = {
        'nodes': [fix_node],
        'topological_order': [fix_node_id],
        'is_fix_round': True,
        'last_acceptance_feedback': feedback,
    }

    logger.info(
        f"[_build_fix_task_graph] Built fix task graph: "
        f"agent={primary_agent['agent_id']}, failed_checks={len(failed_checks)}"
    )
    return fix_state


@shared_task(bind=True, max_retries=0, time_limit=1800, soft_time_limit=1740,
             acks_late=True, reject_on_worker_lost=True)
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

    # Quick RSS check
    try:
        with open('/proc/self/status') as _f:
            for _line in _f:
                if _line.startswith('VmRSS:'):
                    _rss_mb = int(_line.split()[1]) // 1024
                    logger.info(f"[MEM] round_orchestrator_start: RSS={_rss_mb}MB (pid={os.getpid()})")
                    break
    except Exception:
        pass

    from execution.hivecore_runner import (
        initialize_llm_for_task,
        initialize_hivecore_components_for_task,
        build_task_graph_from_requirement,
        get_ready_nodes_from_state,
        get_node_agent_id,
    )

    # Early exit if cancelled
    if _is_cancelled(execution_round_id, 'round_orchestrator_task'):
        return {'status': 'cancelled'}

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
    update_fields = ['execution_phase', 'current_inner_round', 'updated_at']
    if round_number > 1:
        execution_round.acceptance_map = None
        update_fields.append('acceptance_map')
        logger.info(f"[round_orchestrator_task] Cleared acceptance_map for round {round_number}")
    execution_round.save(update_fields=update_fields)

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
        _update_topology_nodes_and_publish(execution_round, [
            ('env.components', 'completed'), ('plan.strategy', 'running'),
        ])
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
        _update_topology_nodes_and_publish(execution_round, [
            ('plan.strategy', 'completed'), ('plan.taskgraph', 'running'),
        ])
        if round_number > 1:
            # Fix round: clean up old worktrees and build targeted fix graph
            logger.info(f"[round_orchestrator_task] Round {round_number}: cleaning worktrees and building fix graph")
            _cleanup_old_worktrees(execution_round)

            prev_tgs = execution_round.task_graph_state or {}
            feedback = prev_tgs.get('last_acceptance_feedback', {})

            # Supplemental search if acceptance indicated missing information
            if feedback.get('needs_more_info') and feedback.get('search_keywords'):
                _run_supplemental_search(execution_round, feedback['search_keywords'])

            fix_graph = _build_fix_task_graph(execution_round, prev_tgs, feedback)

            if fix_graph:
                task_graph_state = fix_graph
                logger.info("[round_orchestrator_task] Using fix task graph")
            else:
                # Fallback: full rebuild
                logger.info("[round_orchestrator_task] Falling back to full TaskGraph rebuild")
                task_graph_state = build_task_graph_from_requirement(
                    orchestrator=components['orchestrator'],
                    task_graph_builder=components['task_graph_builder'],
                    project=execution_round.project,
                    requirement=execution_round.requirement_text,
                )
        else:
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

        # Initialize topology state (fixed + dynamic nodes) and mark taskgraph done
        _init_topology_state(str(execution_round.id), task_graph_state)
        # Mark all prior env/plan nodes as completed (they already ran)
        _update_topology_nodes_and_publish(execution_round, [
            ('env.ecs', 'completed'), ('env.mcp', 'completed'),
            ('env.llm', 'completed'), ('env.components', 'completed'),
            ('plan.strategy', 'completed'), ('plan.taskgraph', 'completed'),
        ])

        # Re-publish full topology snapshot so clients that connected before
        # the task graph was built can receive the exec stage nodes.
        execution_round.refresh_from_db()
        full_topo = _build_full_topology(execution_round)
        if full_topo:
            tenant_id = str(execution_round.tenant_id) if execution_round.tenant_id else ''
            if tenant_id:
                from observability.pubsub import publish_event
                publish_event(
                    tenant_id=tenant_id,
                    event_type='topology_init',
                    data=full_topo,
                    execution_round_id=str(execution_round.id),
                )

        logger.info(
            f"[round_orchestrator_task] TaskGraph built: "
            f"{len(task_graph_state['nodes'])} nodes, "
            f"order={task_graph_state['topological_order']}"
        )

        # 4.1. Sync TeamMembers to match actual TaskGraph agents
        try:
            _sync_team_members_from_taskgraph(
                execution_round.project_id, task_graph_state,
            )
        except Exception as sync_err:
            logger.warning(
                f"[round_orchestrator_task] TeamMember sync failed: {sync_err}"
            )

        # 4.2. Resolve runtime agent_id → stable agent_no mapping
        #      Uses prefix matching (e.g., metaso-3QUcPbgi → metaso_17d12a5d)
        try:
            _patch_task_graph_agent_nos(
                execution_round.project_id, task_graph_state,
            )
            execution_round.task_graph_state = task_graph_state
            execution_round.save(update_fields=['task_graph_state', 'updated_at'])
            logger.info(
                f"[round_orchestrator_task] Patched agent_no in task_graph_state"
            )
        except Exception as patch_err:
            logger.warning(
                f"[round_orchestrator_task] agent_no patch failed: {patch_err}"
            )

        # 4.5. Publish initial task board to SSE
        try:
            from observability.pubsub import publish_task_board_event

            # Group tasks by agent (use stable agent_no for event matching)
            agent_tasks: dict[str, list[dict]] = {}
            agent_names: dict[str, str] = {}
            agent_nos: dict[str, str] = {}  # agent_id → stable agent_no
            for node in task_graph_state.get('nodes', []):
                node_agent_id = node.get('agent_id')
                if not node_agent_id:
                    continue
                if node_agent_id not in agent_tasks:
                    agent_tasks[node_agent_id] = []
                    agent_names[node_agent_id] = node.get('agent_name', node_agent_id)
                    agent_nos[node_agent_id] = node.get('agent_no', node_agent_id)

                # Extract requirement description
                req_raw = node.get('requirement', '')
                if isinstance(req_raw, dict):
                    description = req_raw.get('notes', '') or req_raw.get('content', '') or str(req_raw)
                else:
                    description = str(req_raw) if req_raw else ''
                if 'notes=' in description:
                    import re
                    match = re.search(r"notes='([^']*)'", description)
                    if match:
                        description = match.group(1).replace('\\n', '\n').split('\n')[0]

                agent_tasks[node_agent_id].append({
                    'task_id': node.get('node_id'),
                    'description': description[:200] if description else f"Task {node.get('node_id')}",
                    'status': node.get('status', 'pending'),
                    'assigned_to': agent_names.get(node_agent_id, node_agent_id),
                })

            # Publish task board for each agent
            for ag_id, tasks in agent_tasks.items():
                publish_task_board_event(
                    execution_round_id=str(execution_round.id),
                    tenant_id=str(execution_round.tenant_id) if execution_round.tenant_id else '',
                    project_id=str(execution_round.project_id),
                    agent_name=agent_names.get(ag_id, ag_id),
                    tasks=tasks,
                    agent_id=agent_nos.get(ag_id, ag_id),
                    agent_status='idle',
                )
                logger.info(
                    f"[round_orchestrator_task] Published task_board for agent {ag_id} "
                    f"(agent_no={agent_nos.get(ag_id, ag_id)}): {len(tasks)} tasks"
                )
        except Exception as e:
            logger.warning(f"[round_orchestrator_task] Failed to publish task_board: {e}")

        # 5. Trigger first batch of Agent tasks (nodes with no dependencies)
        ready_nodes = get_ready_nodes_from_state(task_graph_state)
        logger.info(f"[round_orchestrator_task] Ready nodes to trigger: {ready_nodes}")

        # Initialize running_nodes tracking to prevent duplicate triggering
        task_graph_state['running_nodes'] = list(ready_nodes)
        task_graph_state['completed_nodes'] = []
        execution_round.task_graph_state = task_graph_state
        execution_round.save(update_fields=['task_graph_state', 'updated_at'])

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

    finally:
        # 清理进程级单例数据，防止跨任务内存累积
        try:
            from agentscope.observability import ObservabilityHub
            hub = ObservabilityHub()
            old_wh = getattr(hub, '_webhook', None)
            hub.clear()
            if old_wh and hasattr(old_wh, 'close'):
                old_wh.close()
            hub.clear_webhook()
            from agentscope.scripts._observability import ObservabilityContext
            ObservabilityContext.reset()
            import gc
            gc.collect()
        except Exception:
            pass


# ============================================================================
# Information Gathering Phase (三阶段架构: 信息收集-决策-执行)
# ============================================================================

def _get_search_provider() -> dict:
    """Get the configured search provider.

    Returns a dict with callable functions for search operations.
    Provider is selected via SEARCH_PROVIDER env var (default: 'metaso').

    Supported providers:
        - metaso: Metaso search API (default)
        - perplexity: Perplexity API (TODO)

    Returns:
        `dict`:
            Provider dict with keys:
            - name (`str`): Provider identifier
            - search (`callable`): (query, size) -> list[dict] with title/url/snippet
            - read (`callable`): (url) -> str, fetch webpage content
            - generate_queries (`callable`): (requirement) -> list[str]
    """
    import os
    provider_name = os.getenv('SEARCH_PROVIDER', 'metaso')

    if provider_name == 'metaso':
        return _build_metaso_provider()
    else:
        raise ValueError(
            f"Unknown SEARCH_PROVIDER: {provider_name}. "
            f"Supported: metaso"
        )


def _build_metaso_provider() -> dict:
    """Build a Metaso-based search provider.

    Returns:
        `dict`:
            Provider dict with search/read/generate_queries callables
    """

    def search(query: str, size: int = 5) -> list[dict]:
        from agentscope.tool._metaso import metaso_search
        result = metaso_search(query, size=size, include_summary=True)
        return result.metadata.get('hits', [])

    def read(url: str) -> str:
        from agentscope.tool._metaso import metaso_read
        return metaso_read(url)

    def generate_queries(requirement: str) -> list[str]:
        import re
        import asyncio

        # 预处理：去除技术后缀
        tech_suffixes = re.compile(
            r'[-—]\s*(?:MCP|API|SDK|CI|CD|MVP|POC|Demo)[\w\-]*\s*$'
            r'|[-—]\s*(?:完整|集成|单元|压力|性能|回归|验收)?测试\s*$',
            re.IGNORECASE,
        )
        cleaned_req = tech_suffixes.sub('', requirement).strip() or requirement
        logger.info(
            f"[generate_queries] Cleaned requirement: "
            f"{cleaned_req[:100]!r} (original: {requirement[:100]!r})"
        )

        # 直接用 MiniMax 生成搜索词
        try:
            from execution.hivecore_runner import initialize_llm_for_task
            llm = initialize_llm_for_task()
            messages = [
                {
                    "role": "user",
                    "content": (
                        f"需求：{cleaned_req}\n\n"
                        f"这个项目需要用到哪些真实数据（名单、名录、列表等）？\n"
                        f"请生成 3-5 个搜索查询词，直接搜索这些数据的内容本身。\n"
                        f"例如搜\"XX名录\"\"XX完整名单\"，而不是搜怎么建系统。\n"
                        f"只输出查询词，每行一个，不要编号，不要解释。"
                    ),
                },
            ]
            response = asyncio.get_event_loop().run_until_complete(
                llm(messages)
            )
            # ChatResponse.content 是 Sequence[ContentBlock]，提取文本
            raw = ""
            for block in response.content:
                if hasattr(block, "text"):
                    raw += block.text
                elif isinstance(block, dict) and block.get("type") == "text":
                    raw += block.get("text", "")
            raw = raw.strip()
            logger.info(f"[generate_queries] MiniMax raw result: {raw[:300]!r}")
        except Exception as e:
            logger.warning(f"[generate_queries] MiniMax failed: {e}, falling back to metaso_chat")
            # 降级到 metaso_chat
            from agentscope.tool._metaso import metaso_chat
            raw = metaso_chat([
                {"role": "user", "content": f"软件需求：{cleaned_req}，需要哪些真实数据？生成3-5个搜索查询词，每行一个。"},
            ], model="fast")
            logger.info(f"[generate_queries] metaso_chat fallback result: {raw[:300]!r}")

        # 解析查询词
        queries = []
        tech_filter = re.compile(r'^(?:MCP|API|SDK|如何|怎么|怎样)', re.IGNORECASE)
        for line in raw.strip().split('\n'):
            q = re.sub(r'\s*\[\[\d+\]\]', '', line).strip()
            q = re.sub(r'^\d+[.、)\]]\s*', '', q).strip()  # 去编号
            if len(q) >= 4 and not tech_filter.match(q):
                queries.append(q)

        return queries[:5]

    return {
        'name': 'metaso',
        'search': search,
        'read': read,
        'generate_queries': generate_queries,
    }


def _gather_information(requirement: str) -> dict:
    """Gather information using the configured search provider.

    .. deprecated::
        Logic has been migrated to the per-step task chain:
        ``info_gather_queries_task`` → ``info_gather_search_task``
        → ``info_gather_filter_task`` → ``info_gather_finalize_task``.
        Kept as reference code only.

    Provider-agnostic information gathering:
    1. Uses provider.generate_queries to create search queries
    2. Uses provider.search for each query
    3. Uses provider.read for top URLs to get detailed content
    4. Returns structured data compatible with gathered_information format

    Args:
        requirement (`str`):
            The user requirement text

    Returns:
        `dict`:
            Gathered information dict with keys: analysis, collected_items,
            summary, recommendations, search_queries, provider
    """
    provider = _get_search_provider()
    provider_name = provider['name']
    tag = f"[_gather_information:{provider_name}]"

    # Step 1: Generate search queries
    try:
        queries = provider['generate_queries'](requirement)
    except Exception as e:
        logger.warning(f"{tag} generate_queries failed: {e}")
        queries = []
    # Fallback if no queries generated (empty result or all filtered out)
    if not queries:
        queries = [requirement[:100]]
        logger.info(f"{tag} Using requirement text as fallback query")
    logger.info(f"{tag} Generated {len(queries)} queries: {queries}")

    # Step 2: Search for each query
    collected_items = []
    seen_urls = set()

    for query in queries:
        try:
            hits = provider['search'](query, size=5)
            for hit in hits:
                url = hit.get('url', '')
                if url in seen_urls:
                    continue
                seen_urls.add(url)
                collected_items.append({
                    'category': 'search_result',
                    'source': url or provider_name,
                    'title': hit.get('title', ''),
                    'content': hit.get('snippet', ''),
                    'relevance': f'搜索查询: {query}',
                })
        except Exception as e:
            logger.warning(f"{tag} Search failed for '{query}': {e}")

    # Step 3: Read top URLs for detailed content (top 3)
    top_urls = [
        item['source'] for item in collected_items
        if item['source'].startswith('http')
    ][:3]
    for url in top_urls:
        try:
            content = provider['read'](url)
            if content and len(content) > 100:
                collected_items.append({
                    'category': 'detailed_content',
                    'source': url,
                    'title': f'详细内容: {url[:80]}',
                    'content': content[:8000],
                    'relevance': '网页详细内容抓取',
                })
                logger.info(
                    f"{tag} Read URL OK: {url[:80]} "
                    f"({len(content)} chars)"
                )
        except Exception as e:
            logger.warning(f"{tag} Read failed for '{url}': {e}")

    # Step 3.5: LLM-based relevance filtering (generic, task-agnostic)
    # Split: detailed_content items are always kept (already high-value)
    detailed_items = [
        i for i in collected_items if i.get('category') == 'detailed_content'
    ]
    filterable_items = [
        i for i in collected_items if i.get('category') != 'detailed_content'
    ]
    if len(filterable_items) > 5:
        try:
            import asyncio
            import re
            from execution.hivecore_runner import initialize_llm_for_task
            llm = initialize_llm_for_task()
            items_text = "\n".join(
                f"{i+1}. [{item.get('category','')}] "
                f"{item.get('title','')}: "
                f"{item.get('content','')[:100]}"
                for i, item in enumerate(filterable_items)
            )
            filter_messages = [{
                "role": "user",
                "content": (
                    f"任务：{requirement}\n\n"
                    f"以下是搜索收集的信息，请判断每条与任务的相关性。\n"
                    f"只输出相关条目的编号（逗号分隔），不要解释。\n"
                    f"如果某条信息与任务主题完全无关，不要输出其编号。\n\n"
                    f"{items_text}"
                ),
            }]
            filter_response = asyncio.get_event_loop().run_until_complete(
                llm(filter_messages),
            )
            raw_indices = ""
            for block in filter_response.content:
                if hasattr(block, "text"):
                    raw_indices += block.text
                elif isinstance(block, dict) and block.get("type") == "text":
                    raw_indices += block.get("text", "")

            indices = [
                int(x) - 1
                for x in re.findall(r'\d+', raw_indices)
                if 0 < int(x) <= len(filterable_items)
            ]
            if indices:
                filtered = [
                    filterable_items[i]
                    for i in indices
                    if i < len(filterable_items)
                ]
                logger.info(
                    f"{tag} Relevance filter: "
                    f"{len(filterable_items)} → {len(filtered)} items "
                    f"(+{len(detailed_items)} detailed kept)"
                )
                collected_items = detailed_items + filtered
            else:
                collected_items = detailed_items + filterable_items
        except Exception as e:
            logger.warning(
                f"{tag} Relevance filtering failed, keeping all items: {e}"
            )
            collected_items = detailed_items + filterable_items
    else:
        collected_items = detailed_items + filterable_items

    # Step 4: Build summary (LLM consolidation or simple fallback)
    raw_parts = []
    for item in collected_items[:15]:
        title = item.get('title', '').strip()
        # detailed_content (from reader API) gets more space
        max_len = 6000 if item.get('category') == 'detailed_content' else 200
        snippet = item.get('content', '').strip()[:max_len]
        if title:
            raw_parts.append(f"- {title}: {snippet}")
    raw_summary = '\n'.join(raw_parts)

    # Step 4.5: LLM-based consolidation — merge duplicates, pick latest
    summary = raw_summary
    if len(collected_items) > 3:
        try:
            import asyncio
            from execution.hivecore_runner import initialize_llm_for_task
            _llm = initialize_llm_for_task()
            consolidate_messages = [{
                "role": "user",
                "content": (
                    f"任务：{requirement}\n\n"
                    f"以下是从网上搜索到的原始信息：\n"
                    f"{raw_summary}\n\n"
                    f"请严格基于上面的原文内容，合并去重输出事实摘要：\n"
                    f"- 所有数字、名称、日期必须来自原文，禁止使用你自己的知识补充\n"
                    f"- 如有多个版本，以原文中日期最新的为准\n"
                    f"- 列出具体条目（名称、编号等），越多越好\n"
                    f"直接输出摘要，不要解释过程。"
                ),
            }]
            consolidate_resp = asyncio.get_event_loop().run_until_complete(
                _llm(consolidate_messages),
            )
            consolidated = ""
            for block in consolidate_resp.content:
                if hasattr(block, "text"):
                    consolidated += block.text
                elif isinstance(block, dict) and block.get("type") == "text":
                    consolidated += block.get("text", "")
            consolidated = consolidated.strip()
            if consolidated and len(consolidated) > 50:
                summary = consolidated
                logger.info(
                    f"{tag} Consolidated summary: "
                    f"{len(raw_summary)} → {len(summary)} chars"
                )
        except Exception as e:
            logger.warning(f"{tag} Consolidation failed, using raw: {e}")

    return {
        'analysis': f'通过 {provider_name} 搜索收集了 {len(collected_items)} 条信息，搜索查询: {queries}',
        'collected_items': collected_items,
        'summary': summary[:5000],
        'recommendations': [],
        'search_queries': queries,
        'provider': provider_name,
    }


def _run_supplemental_search(execution_round, search_keywords: list[str]) -> None:
    """Run a lightweight supplemental search based on acceptance feedback.

    Called before building the fix task graph when the previous round's
    acceptance indicated that the failure was due to missing external
    information rather than code quality issues.

    Searches for each keyword, appends results to ``gathered_information``
    and updates ``/workspace/assets/research_data.md`` in the ECS container.

    Args:
        execution_round: ExecutionRound instance
        search_keywords (`list[str]`):
            Keywords from acceptance feedback's ``search_keywords`` field
    """
    tag = "supplemental_search"
    logger.info(f"[{tag}] Starting for {len(search_keywords)} keywords: {search_keywords}")

    try:
        provider = _get_search_provider()
        supplement_items: list[dict] = []

        for keyword in search_keywords[:5]:
            try:
                hits = provider['search'](keyword, size=3)
                for hit in hits:
                    supplement_items.append({
                        'category': 'supplemental',
                        'title': hit.get('title', ''),
                        'content': hit.get('snippet', '')[:500],
                        'source': hit.get('url', ''),
                        'relevance': f'补充搜索: {keyword}',
                    })
                # Read first URL for detailed content
                if hits:
                    try:
                        detail = provider['read'](hits[0].get('url', ''))
                        if detail:
                            supplement_items.append({
                                'category': 'supplemental_detail',
                                'title': hits[0].get('title', ''),
                                'content': detail[:6000],
                                'source': hits[0].get('url', ''),
                                'relevance': f'补充搜索详情: {keyword}',
                            })
                    except Exception:
                        pass
            except Exception as e:
                logger.warning(f"[{tag}] Search failed for '{keyword}': {e}")

        if not supplement_items:
            logger.info(f"[{tag}] No supplemental results found")
            return

        # Append to gathered_information
        gi = execution_round.gathered_information or {}
        existing_items = gi.get('collected_items', [])
        existing_items.extend(supplement_items)
        gi['collected_items'] = existing_items

        # Update summary with supplement note
        old_summary = gi.get('summary', '')
        supplement_text = '\n'.join(
            f"- [{item['title']}]({item['source']}): {item['content'][:200]}"
            for item in supplement_items if item.get('title')
        )
        gi['summary'] = (
            f"{old_summary}\n\n"
            f"## 补充搜索结果（第 {execution_round.task_graph_state.get('current_round', 1) + 1} 轮）\n"
            f"{supplement_text}"
        )

        execution_round.gathered_information = gi
        execution_round.save(update_fields=['gathered_information', 'updated_at'])

        # Update research_data.md in ECS container
        _save_gathered_info_to_ecs(execution_round, gi)

        logger.info(
            f"[{tag}] Appended {len(supplement_items)} items, "
            f"updated research_data.md"
        )
    except Exception as e:
        logger.warning(f"[{tag}] Failed: {e}")


def _save_gathered_info_to_ecs(execution_round, gathered_info: dict) -> bool:
    """Write gathered information as a markdown file to ECS container.

    Writes the collected data to /workspace/assets/research_data.md so
    agents can read it as a file instead of receiving it in their prompt.

    Args:
        execution_round: ExecutionRound instance with ecs_context set.
        gathered_info (`dict`):
            The gathered information dict from _gather_information().

    Returns:
        `bool`:
            True if saved successfully, False otherwise.
    """
    import base64
    from asgiref.sync import async_to_sync

    ecs_context = execution_round.ecs_context
    if not ecs_context or not ecs_context.get('task_arn'):
        logger.warning("[_save_gathered_info_to_ecs] No ECS context, skipping")
        return False

    try:
        from src.agentscope.scripts._aws_runtime import AWSRuntimeWorkspace

        workspace = AWSRuntimeWorkspace(
            execution_id=f"exec-{str(execution_round.id)[:8]}",
            tenant_id=str(execution_round.tenant_id) if execution_round.tenant_id else 'default',
            project_id=str(execution_round.project_id),
            cluster_name=ecs_context.get('cluster', 'hivecore-cluster'),
            task_definition="hivecore-sandbox",
            region=ecs_context.get('region', 'ap-northeast-1'),
        )
        attach_success = async_to_sync(workspace.attach)(ecs_context.get('task_arn'))
        if not attach_success:
            logger.error("[_save_gathered_info_to_ecs] Failed to attach to ECS container")
            return False

        # Build markdown content
        lines = ["# 调研数据（网络搜索收集的真实信息）\n"]

        summary = gathered_info.get('summary', '')
        if summary:
            lines.append(f"## 摘要\n{summary}\n")

        collected_items = gathered_info.get('collected_items', [])
        if collected_items:
            lines.append(f"## 详细数据（共 {len(collected_items)} 条）\n")
            for i, item in enumerate(collected_items, 1):
                category = item.get('category', '未分类')
                title = item.get('title', '无标题')
                content = item.get('content', '')
                lines.append(f"### {i}. [{category}] {title}\n{content}\n")

        recommendations = gathered_info.get('recommendations', [])
        if recommendations:
            lines.append("## 开发建议\n")
            for rec in recommendations:
                lines.append(f"- {rec}")
            lines.append("")

        md_content = "\n".join(lines)

        # Base64 encode to avoid shell escaping issues
        encoded = base64.b64encode(md_content.encode('utf-8')).decode('ascii')

        async_to_sync(workspace.exec)(
            f'mkdir -p /workspace/assets && echo "{encoded}" | base64 -d > /workspace/assets/research_data.md'
        )

        logger.info(
            f"[_save_gathered_info_to_ecs] Saved research_data.md "
            f"({len(md_content)} bytes, {len(collected_items)} items)"
        )
        return True

    except Exception as e:
        logger.warning(f"[_save_gathered_info_to_ecs] Failed: {e}")
        return False


# ---------------------------------------------------------------------------
# Information Gathering: per-step Celery task chain
# ---------------------------------------------------------------------------
# The monolithic information_gathering_task has been refactored into 4
# independent tasks linked via .delay().  Each step reads/writes
# execution_round.gathered_information (JSONField) and releases the worker
# before triggering the next step.
#
# Chain: info_gather_queries_task → info_gather_search_task
#        → info_gather_filter_task → info_gather_finalize_task
#        → round_orchestrator_task
# ---------------------------------------------------------------------------


def _get_requirement_queries(execution_round, provider: dict) -> tuple[list[str], list[dict]]:
    """Generate search queries from DB structured requirements.

    Reads requirements from ``project.main_conversation.requirements``
    (same source as ``IntentRequestAdapter.from_project``), generating
    per-requirement queries for focused search.  Falls back to
    ``execution_round.requirement_text`` when DB data is unavailable.

    Args:
        execution_round: ExecutionRound instance (project should be prefetched)
        provider (`dict`):
            Search provider dict with ``generate_queries`` callable

    Returns:
        `tuple[list[str], list[dict]]`:
            ``(all_queries, requirement_metadata)`` where
            *requirement_metadata* is ``[{id, content, queries}, ...]``
    """
    # 来源: tasks.py:1168 — 与 round_orchestrator_task 使用同一 DB 数据源
    structured_reqs = _get_structured_requirements(execution_round)

    if structured_reqs:
        all_queries: list[str] = []
        req_metadata: list[dict] = []
        for req in structured_reqs:
            try:
                queries = provider['generate_queries'](req['content'])
            except Exception as e:
                logger.warning(
                    f"[_get_requirement_queries] generate_queries failed "
                    f"for {req['id']}: {e}"
                )
                queries = [req['content'][:100]]
            if not queries:
                queries = [req['content'][:100]]
            all_queries.extend(queries)
            req_metadata.append({
                'id': req['id'],
                'content': req['content'],
                'queries': queries,
            })
        return all_queries, req_metadata

    # Fallback: use requirement_text
    requirement = execution_round.requirement_text or ''
    if not requirement:
        return [], []
    try:
        queries = provider['generate_queries'](requirement)
    except Exception:
        queries = [requirement[:100]]
    if not queries:
        queries = [requirement[:100]]
    return queries, [{'id': 'fallback', 'content': requirement, 'queries': queries}]


def _load_execution_round(execution_round_id: str, tag: str):
    """Load ExecutionRound with select_related for info-gather steps.

    Args:
        execution_round_id (`str`):
            UUID string
        tag (`str`):
            Logging tag

    Returns:
        `ExecutionRound | None`:
            The instance or None if not found
    """
    from execution.models import ExecutionRound

    try:
        return ExecutionRound.objects.select_related(
            'project', 'project__main_conversation', 'tenant',
        ).get(id=execution_round_id)
    except ExecutionRound.DoesNotExist:
        logger.error(f"[{tag}] ExecutionRound {execution_round_id} not found")
        return None


@shared_task(bind=True, max_retries=1, time_limit=300, soft_time_limit=280)
def info_gather_queries_task(self, execution_round_id: str):
    """Step 1: Generate search queries via LLM.

    .. deprecated::
        Replaced by ``_push_info_gather_claudecode`` which runs information
        gathering inside the ECS container using Claude Code's built-in
        WebSearch/WebFetch tools.  Kept as a stub to avoid Celery
        "unregistered task" errors for in-flight references.

    Args:
        execution_round_id (`str`):
            ExecutionRound UUID
    """
    tag = "info_gather_queries"
    logger.warning(f"[{tag}] DEPRECATED: called for {execution_round_id}")
    logger.info(f"[{tag}] Starting for {execution_round_id}")

    if _is_cancelled(execution_round_id, tag):
        return {'status': 'cancelled'}

    execution_round = _load_execution_round(execution_round_id, tag)
    if not execution_round:
        return {'status': 'error', 'error': 'ExecutionRound not found'}

    # Update progress
    try:
        progress = execution_round.progress
        progress.update_phase('information_gathering', '', 'Gathering information via search')
        _publish_progress(execution_round, 'information_gathering', 'Collecting relevant information', 3)
    except Exception:
        pass

    try:
        provider = _get_search_provider()
        provider_name = provider['name']

        # Generate queries from DB structured requirements (same source as orchestrator)
        all_queries, req_metadata = _get_requirement_queries(execution_round, provider)
        if not all_queries:
            logger.warning(f"[{tag}] No requirements found (DB or text), skipping info gathering")
            round_orchestrator_task.delay(execution_round_id, round_number=1)
            return {'status': 'skipped', 'reason': 'No requirements found'}

        queries = all_queries
        logger.info(
            f"[{tag}] Generated {len(queries)} queries "
            f"from {len(req_metadata)} requirements: {queries}"
        )

        # Save intermediate state
        gi = {
            'status': 'step1_done',
            'provider': provider_name,
            'search_queries': queries,
            'requirement_metadata': req_metadata,
            'step_errors': {},
        }
        execution_round.gathered_information = gi
        execution_round.save(update_fields=['gathered_information', 'updated_at'])

        _publish_progress(
            execution_round, 'information_gathering',
            f'Generated {len(queries)} search queries', 5,
        )
        info_gather_search_task.delay(execution_round_id)
        return {'status': 'step1_done', 'queries': len(queries)}

    except Exception as e:
        error_msg = f"{type(e).__name__}: {str(e)}"
        logger.error(f"[{tag}] Fatal: {error_msg}")
        gi = execution_round.gathered_information or {}
        gi['status'] = 'error'
        gi.setdefault('step_errors', {})[tag] = error_msg
        execution_round.gathered_information = gi
        execution_round.save(update_fields=['gathered_information', 'updated_at'])
        round_orchestrator_task.delay(execution_round_id, round_number=1)
        return {'status': 'error', 'error': error_msg}


@shared_task(bind=True, max_retries=1, time_limit=120, soft_time_limit=110)
def info_gather_search_task(self, execution_round_id: str):
    """Step 2: Execute searches and read top URLs.

    .. deprecated::
        Replaced by ``_push_info_gather_claudecode``.

    Args:
        execution_round_id (`str`):
            ExecutionRound UUID
    """
    tag = "info_gather_search"
    logger.warning(f"[{tag}] DEPRECATED: called for {execution_round_id}")
    logger.info(f"[{tag}] Starting for {execution_round_id}")

    if _is_cancelled(execution_round_id, tag):
        return {'status': 'cancelled'}

    execution_round = _load_execution_round(execution_round_id, tag)
    if not execution_round:
        return {'status': 'error', 'error': 'ExecutionRound not found'}

    try:
        gi = execution_round.gathered_information or {}
        queries = gi.get('search_queries', [])
        provider_name = gi.get('provider', 'metaso')
        provider = _get_search_provider()

        collected_items = []
        seen_urls = set()

        # Search for each query
        for query in queries:
            try:
                hits = provider['search'](query, size=5)
                for hit in hits:
                    url = hit.get('url', '')
                    if url in seen_urls:
                        continue
                    seen_urls.add(url)
                    collected_items.append({
                        'category': 'search_result',
                        'source': url or provider_name,
                        'title': hit.get('title', ''),
                        'content': hit.get('snippet', ''),
                        'relevance': f'搜索查询: {query}',
                    })
            except Exception as e:
                logger.warning(f"[{tag}] Search failed for '{query}': {e}")

        # Read top 3 URLs for detailed content
        top_urls = [
            item['source'] for item in collected_items
            if item['source'].startswith('http')
        ][:3]
        for url in top_urls:
            try:
                content = provider['read'](url)
                if content and len(content) > 100:
                    collected_items.append({
                        'category': 'detailed_content',
                        'source': url,
                        'title': f'详细内容: {url[:80]}',
                        'content': content[:8000],
                        'relevance': '网页详细内容抓取',
                    })
                    logger.info(f"[{tag}] Read URL OK: {url[:80]} ({len(content)} chars)")
            except Exception as e:
                logger.warning(f"[{tag}] Read failed for '{url}': {e}")

        # Save intermediate state
        gi['collected_items'] = collected_items
        gi['status'] = 'step2_done'
        execution_round.gathered_information = gi
        execution_round.save(update_fields=['gathered_information', 'updated_at'])

        _publish_progress(
            execution_round, 'information_gathering',
            f'Collected {len(collected_items)} items', 6,
        )
        info_gather_filter_task.delay(execution_round_id)
        return {'status': 'step2_done', 'items': len(collected_items)}

    except Exception as e:
        error_msg = f"{type(e).__name__}: {str(e)}"
        logger.error(f"[{tag}] Fatal: {error_msg}")
        gi = execution_round.gathered_information or {}
        gi['status'] = 'error'
        gi.setdefault('step_errors', {})[tag] = error_msg
        execution_round.gathered_information = gi
        execution_round.save(update_fields=['gathered_information', 'updated_at'])
        round_orchestrator_task.delay(execution_round_id, round_number=1)
        return {'status': 'error', 'error': error_msg}


@shared_task(bind=True, max_retries=0, time_limit=90, soft_time_limit=80)
def info_gather_filter_task(self, execution_round_id: str):
    """Step 3: LLM-based relevance filtering.

    .. deprecated::
        Replaced by ``_push_info_gather_claudecode``.

    Args:
        execution_round_id (`str`):
            ExecutionRound UUID
    """
    tag = "info_gather_filter"
    logger.warning(f"[{tag}] DEPRECATED: called for {execution_round_id}")
    logger.info(f"[{tag}] Starting for {execution_round_id}")

    if _is_cancelled(execution_round_id, tag):
        return {'status': 'cancelled'}

    execution_round = _load_execution_round(execution_round_id, tag)
    if not execution_round:
        return {'status': 'error', 'error': 'ExecutionRound not found'}

    try:
        gi = execution_round.gathered_information or {}
        collected_items = gi.get('collected_items', [])
        # Use structured requirement metadata from Step 1 (DB source)
        req_metadata = gi.get('requirement_metadata', [])
        if req_metadata:
            requirement = '\n'.join(
                f"[{m['id']}] {m['content']}" for m in req_metadata
            )
        else:
            requirement = execution_round.requirement_text or ''

        # Split: detailed_content always kept
        detailed_items = [
            i for i in collected_items if i.get('category') == 'detailed_content'
        ]
        filterable_items = [
            i for i in collected_items if i.get('category') != 'detailed_content'
        ]

        if len(filterable_items) > 5:
            try:
                import asyncio
                import re
                from execution.hivecore_runner import initialize_llm_for_task

                llm = initialize_llm_for_task()
                items_text = "\n".join(
                    f"{i+1}. [{item.get('category','')}] "
                    f"{item.get('title','')}: "
                    f"{item.get('content','')[:100]}"
                    for i, item in enumerate(filterable_items)
                )
                filter_messages = [{
                    "role": "user",
                    "content": (
                        f"任务：{requirement}\n\n"
                        f"以下是搜索收集的信息，请判断每条与任务的相关性。\n"
                        f"只输出相关条目的编号（逗号分隔），不要解释。\n"
                        f"如果某条信息与任务主题完全无关，不要输出其编号。\n\n"
                        f"{items_text}"
                    ),
                }]
                filter_response = asyncio.get_event_loop().run_until_complete(
                    llm(filter_messages),
                )
                raw_indices = ""
                for block in filter_response.content:
                    if hasattr(block, "text"):
                        raw_indices += block.text
                    elif isinstance(block, dict) and block.get("type") == "text":
                        raw_indices += block.get("text", "")

                indices = [
                    int(x) - 1
                    for x in re.findall(r'\d+', raw_indices)
                    if 0 < int(x) <= len(filterable_items)
                ]
                if indices:
                    filtered = [
                        filterable_items[i]
                        for i in indices
                        if i < len(filterable_items)
                    ]
                    logger.info(
                        f"[{tag}] Relevance filter: "
                        f"{len(filterable_items)} → {len(filtered)} items "
                        f"(+{len(detailed_items)} detailed kept)"
                    )
                    collected_items = detailed_items + filtered
                else:
                    collected_items = detailed_items + filterable_items
            except Exception as e:
                logger.warning(
                    f"[{tag}] Relevance filtering failed, keeping all items: {e}"
                )
                collected_items = detailed_items + filterable_items
        else:
            collected_items = detailed_items + filterable_items

        # Save intermediate state
        gi['collected_items'] = collected_items
        gi['status'] = 'step3_done'
        execution_round.gathered_information = gi
        execution_round.save(update_fields=['gathered_information', 'updated_at'])

        _publish_progress(
            execution_round, 'information_gathering',
            f'Filtered to {len(collected_items)} relevant items', 7,
        )
        info_gather_finalize_task.delay(execution_round_id)
        return {'status': 'step3_done', 'items': len(collected_items)}

    except Exception as e:
        error_msg = f"{type(e).__name__}: {str(e)}"
        logger.error(f"[{tag}] Fatal: {error_msg}")
        gi = execution_round.gathered_information or {}
        gi['status'] = 'error'
        gi.setdefault('step_errors', {})[tag] = error_msg
        execution_round.gathered_information = gi
        execution_round.save(update_fields=['gathered_information', 'updated_at'])
        round_orchestrator_task.delay(execution_round_id, round_number=1)
        return {'status': 'error', 'error': error_msg}


@shared_task(bind=True, max_retries=0, time_limit=90, soft_time_limit=80)
def info_gather_finalize_task(self, execution_round_id: str):
    """Step 4: LLM consolidation, save to ECS, trigger execution.

    .. deprecated::
        Replaced by ``_push_info_gather_claudecode``.

    Args:
        execution_round_id (`str`):
            ExecutionRound UUID
    """
    tag = "info_gather_finalize"
    logger.warning(f"[{tag}] DEPRECATED: called for {execution_round_id}")
    logger.info(f"[{tag}] Starting for {execution_round_id}")

    if _is_cancelled(execution_round_id, tag):
        return {'status': 'cancelled'}

    execution_round = _load_execution_round(execution_round_id, tag)
    if not execution_round:
        return {'status': 'error', 'error': 'ExecutionRound not found'}

    try:
        gi = execution_round.gathered_information or {}
        collected_items = gi.get('collected_items', [])
        queries = gi.get('search_queries', [])
        provider_name = gi.get('provider', 'unknown')
        # Use structured requirement metadata from Step 1 (DB source)
        req_metadata = gi.get('requirement_metadata', [])
        if req_metadata:
            requirement = '\n'.join(
                f"[{m['id']}] {m['content']}" for m in req_metadata
            )
        else:
            requirement = execution_round.requirement_text or ''

        # Build raw summary
        raw_parts = []
        for item in collected_items[:15]:
            title = item.get('title', '').strip()
            max_len = 6000 if item.get('category') == 'detailed_content' else 200
            snippet = item.get('content', '').strip()[:max_len]
            if title:
                raw_parts.append(f"- {title}: {snippet}")
        raw_summary = '\n'.join(raw_parts)

        # LLM-based consolidation
        summary = raw_summary
        if len(collected_items) > 3:
            try:
                import asyncio
                from execution.hivecore_runner import initialize_llm_for_task

                _llm = initialize_llm_for_task()
                consolidate_messages = [{
                    "role": "user",
                    "content": (
                        f"任务：{requirement}\n\n"
                        f"以下是从网上搜索到的原始信息：\n"
                        f"{raw_summary}\n\n"
                        f"请严格基于上面的原文内容，合并去重输出事实摘要：\n"
                        f"- 所有数字、名称、日期必须来自原文，禁止使用你自己的知识补充\n"
                        f"- 如有多个版本，以原文中日期最新的为准\n"
                        f"- 列出具体条目（名称、编号等），越多越好\n"
                        f"直接输出摘要，不要解释过程。"
                    ),
                }]
                consolidate_resp = asyncio.get_event_loop().run_until_complete(
                    _llm(consolidate_messages),
                )
                consolidated = ""
                for block in consolidate_resp.content:
                    if hasattr(block, "text"):
                        consolidated += block.text
                    elif isinstance(block, dict) and block.get("type") == "text":
                        consolidated += block.get("text", "")
                consolidated = consolidated.strip()
                if consolidated and len(consolidated) > 50:
                    summary = consolidated
                    logger.info(
                        f"[{tag}] Consolidated summary: "
                        f"{len(raw_summary)} → {len(summary)} chars"
                    )
            except Exception as e:
                logger.warning(f"[{tag}] Consolidation failed, using raw: {e}")

        # Set final gathered_information
        gi.update({
            'status': 'completed',
            'collected_items': collected_items,
            'summary': summary[:5000],
            'analysis': f'通过 {provider_name} 搜索收集了 {len(collected_items)} 条信息，搜索查询: {queries}',
            'recommendations': [],
        })
        execution_round.gathered_information = gi
        execution_round.save(update_fields=['gathered_information', 'updated_at'])

        items_count = len(collected_items)
        logger.info(
            f"[{tag}] Completed via {provider_name}, collected {items_count} items"
        )

        # Write gathered data to ECS
        if items_count > 0:
            ecs_saved = _save_gathered_info_to_ecs(execution_round, gi)
            if ecs_saved:
                logger.info(f"[{tag}] Research data saved to ECS: /workspace/assets/research_data.md")
            else:
                logger.warning(f"[{tag}] Failed to save research data to ECS, falling back to prompt injection")

        # Trigger next phase
        try:
            progress = execution_round.progress
            progress.update_phase('executing', '', 'Information gathered, starting execution')
        except Exception:
            pass
        _publish_progress(execution_round, 'executing', 'Information gathered, starting execution', 10)
        round_orchestrator_task.delay(execution_round_id, round_number=1)

        return {'status': 'completed', 'items_collected': items_count}

    except Exception as e:
        error_msg = f"{type(e).__name__}: {str(e)}"
        logger.error(f"[{tag}] Fatal: {error_msg}")
        gi = execution_round.gathered_information or {}
        gi['status'] = 'error'
        gi.setdefault('step_errors', {})[tag] = error_msg
        execution_round.gathered_information = gi
        execution_round.save(update_fields=['gathered_information', 'updated_at'])
        round_orchestrator_task.delay(execution_round_id, round_number=1)
        return {'status': 'error', 'error': error_msg}


@shared_task(bind=True, max_retries=0, time_limit=30, soft_time_limit=25)
def information_gathering_task(self, execution_round_id: str):
    """Backward-compatible wrapper. Delegates to step chain.

    .. deprecated::
        Use ``info_gather_queries_task`` directly. This wrapper exists for
        backward compatibility only.

    Args:
        execution_round_id (`str`):
            ExecutionRound UUID

    Returns:
        `dict`:
            {status: 'delegated'}
    """
    info_gather_queries_task.delay(execution_round_id)
    return {'status': 'delegated'}


@shared_task(bind=True, max_retries=0, time_limit=120, soft_time_limit=110,
             acks_late=True, reject_on_worker_lost=True)
def execute_project_task_v2(self, execution_round_id: str):
    """Per-Tool-Call version of execute_project_task.

    Optimized flow (Worker freed in ~15-30s):
    1. Launch ECS container (fire-and-forget, ~1-2s)
    2. Collect init data from DB/S3 in parallel (~15-30s)
    3. Build init commands and save to ecs_context
    4. Schedule ``ecs_init_task`` with countdown to wait for container
    5. Return immediately — Worker freed

    The ``ecs_init_task`` uses countdown-retry to poll ECS readiness
    without blocking a Worker during the ~60s container startup.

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

    # Update Project status to in_progress
    from api.models import Project
    Project.objects.filter(
        id=execution_round.project_id,
    ).update(
        status=Project.Status.IN_PROGRESS,
        phase=Project.Phase.WORKING,
    )

    # Publish started event
    _publish_status_change(execution_round, 'started', 'Execution started (v2)')

    # Create/update progress
    try:
        progress = execution_round.progress
    except ExecutionProgress.DoesNotExist:
        progress = ExecutionProgress.objects.create(execution_round=execution_round)

    progress.update_phase('initializing', '', 'Starting ECS container')
    _publish_progress(execution_round, 'initializing', 'Starting ECS container', 5)
    _update_topology_nodes_and_publish(execution_round, [('env.ecs', 'running')])

    try:
        # ============ Phase 1: Launch ECS (fire-and-forget, ~1-2s) ============
        from src.agentscope.scripts._aws_runtime import AWSRuntimeWorkspace

        workspace = AWSRuntimeWorkspace(
            execution_id=f"exec-{execution_round_id[:8]}",
            tenant_id=str(execution_round.tenant_id) if execution_round.tenant_id else f"tenant-{execution_round.project_id}",
            project_id=str(execution_round.project_id),
            cluster_name="hivecore-cluster",
            task_definition="hivecore-sandbox",
            region="ap-northeast-1",
            timeout=1800,
        )

        task_arn = async_to_sync(workspace.launch)()
        if not task_arn:
            raise RuntimeError("Failed to launch ECS container")

        logger.info(f"[execute_project_task_v2] ECS launched (not yet ready): {task_arn}")

        # Save ECS context immediately (task_arn needed for queue routing)
        execution_round.ecs_context = {
            'task_arn': task_arn,
            'cluster': 'hivecore-cluster',
            'region': 'ap-northeast-1',
            'container_name': 'sandbox',
            'workspace': '/workspace',
            'parallel_execution': True,
        }
        execution_round.execution_phase = 'ecs_launching'
        execution_round.save(update_fields=['ecs_context', 'execution_phase', 'updated_at'])

        # ============ Phase 2: Data collection (runs while ECS starts, ~15-30s) ============
        _update_topology_nodes_and_publish(execution_round, [
            ('env.ecs', 'completed'), ('env.mcp', 'running'),
        ])
        _publish_progress(execution_round, 'initializing', 'Collecting project data', 7)

        project = execution_round.project

        # Deferred MCP/Skills search (parallel, all agents at once)
        _publish_progress(
            execution_round, 'initializing',
            'Searching MCP servers and Agent Skills', 7,
        )
        _deferred_search_mcp_and_skills(project)

        mcp_config = _collect_project_mcp_configs(project)
        _inject_multimodal_mcp(mcp_config, execution_round)
        assets = _collect_project_assets(project)
        design_state_data = _collect_design_state_data(project)
        skills = _collect_all_skills()
        external_skill_ids = _collect_agent_skill_ids(project)

        logger.info(
            f"[execute_project_task_v2] Data collected: "
            f"mcp={len(mcp_config.get('mcpServers', {}))}, "
            f"assets={len(assets)}, "
            f"design={'yes' if design_state_data else 'no'}, "
            f"skills={len(skills)}, "
            f"ext_skills={len(external_skill_ids)}"
        )

        # ============ Phase 3: Build init commands & save ============
        init_commands = _build_init_commands(
            project, mcp_config, assets, design_state_data, skills, external_skill_ids,
        )

        # Save init commands into ecs_context for ecs_init_task to consume
        execution_round.ecs_context['pending_init_commands'] = init_commands
        execution_round.execution_phase = 'ecs_waiting'
        execution_round.save(update_fields=['ecs_context', 'execution_phase', 'updated_at'])

        # ============ Phase 4: Schedule async ECS readiness check ============
        # First check at ~40s — most containers are RUNNING by then.
        # Each check only uses a Worker for ~1-3s (status probe),
        # then releases via countdown-retry if not ready.
        _update_topology_nodes_and_publish(execution_round, [
            ('env.mcp', 'completed'), ('env.llm', 'running'),
        ])
        _publish_progress(
            execution_round, 'initializing',
            'Waiting for container to be ready', 8,
        )

        ecs_init_task.apply_async(
            args=[execution_round_id],
            countdown=40,
        )

        logger.info(
            f"[execute_project_task_v2] Worker released. "
            f"ecs_init_task scheduled (countdown=40s). "
            f"init_commands={len(init_commands)}"
        )

        return {
            'status': 'ecs_init_scheduled',
            'execution_round_id': execution_round_id,
            'ecs_task_arn': task_arn,
            'init_commands_count': len(init_commands),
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


@shared_task(bind=True, max_retries=12, time_limit=60, soft_time_limit=55,
             acks_late=True, reject_on_worker_lost=True)
def ecs_init_task(self, execution_round_id: str):
    """Fallback ECS readiness check using countdown-retry pattern.

    Primary path: the container's Task Agent sends an HTTP callback to
    ``EcsReadyCallbackView`` as soon as it starts, which pushes init
    commands without any Worker involvement.

    This task is the **fallback** — it fires ~40s after launch and checks
    whether the callback already handled things (``ecs_ready`` flag).
    If not, it polls container status and pushes init commands itself.

    Each attempt uses the Worker for only ~1-3s, then releases via
    countdown-retry if not ready.

    Args:
        execution_round_id: UUID of the ExecutionRound
    """
    from asgiref.sync import async_to_sync
    from execution.models import ExecutionRound

    # Early exit if cancelled
    if _is_cancelled(execution_round_id, 'ecs_init_task'):
        return {'status': 'cancelled'}

    logger.info(
        f"[ecs_init_task] Fallback check for {execution_round_id} "
        f"(attempt {self.request.retries + 1}/{self.max_retries + 1})"
    )

    try:
        execution_round = ExecutionRound.objects.select_related(
            'project', 'tenant'
        ).get(id=execution_round_id)
    except ExecutionRound.DoesNotExist:
        logger.error(f"[ecs_init_task] ExecutionRound {execution_round_id} not found")
        return {'status': 'error', 'error': 'ExecutionRound not found'}

    ecs_context = execution_round.ecs_context or {}

    # ============ Fast path: callback already handled it ============
    if ecs_context.get('ecs_ready'):
        logger.info(
            f"[ecs_init_task] EcsReadyCallback already handled "
            f"{execution_round_id}, nothing to do"
        )
        return {'status': 'already_handled'}

    task_arn = ecs_context.get('task_arn')
    if not task_arn:
        logger.error(f"[ecs_init_task] No task_arn in ecs_context for {execution_round_id}")
        execution_round.fail("No ECS task_arn found")
        _publish_status_change(execution_round, 'failed', 'ECS container not launched')
        return {'status': 'error', 'error': 'No task_arn'}

    try:
        from src.agentscope.scripts._aws_runtime import AWSRuntimeWorkspace

        workspace = AWSRuntimeWorkspace(
            execution_id=f"exec-{execution_round_id[:8]}",
            tenant_id=str(execution_round.tenant_id) if execution_round.tenant_id else f"tenant-{execution_round.project_id}",
            project_id=str(execution_round.project_id),
            cluster_name=ecs_context.get('cluster', 'hivecore-cluster'),
            task_definition="hivecore-sandbox",
            region=ecs_context.get('region', 'ap-northeast-1'),
        )
        workspace.task_arn = task_arn
        workspace.container_id = task_arn

        # Quick readiness probe (~1-3s)
        readiness = async_to_sync(workspace.check_ready)()

        if readiness == 'stopped':
            logger.error(f"[ecs_init_task] ECS container stopped for {execution_round_id}")
            execution_round.fail("ECS container stopped unexpectedly")
            _publish_status_change(execution_round, 'failed', 'ECS container stopped')
            return {'status': 'error', 'error': 'ECS container stopped'}

        if readiness in ('pending', 'error'):
            logger.info(
                f"[ecs_init_task] ECS not ready ({readiness}), "
                f"retrying in 10s for {execution_round_id}"
            )
            raise self.retry(countdown=10)

        # ============ Container is RUNNING ============
        # Re-check callback flag (may have arrived between our DB read
        # and the readiness probe completing)
        execution_round.refresh_from_db(fields=['ecs_context', 'execution_phase'])
        ecs_context = execution_round.ecs_context or {}
        if ecs_context.get('ecs_ready'):
            logger.info(
                f"[ecs_init_task] EcsReadyCallback handled during probe, "
                f"skipping for {execution_round_id}"
            )
            return {'status': 'already_handled'}

        logger.info(
            f"[ecs_init_task] Fallback: container ready but callback "
            f"not received for {execution_round_id}, handling here"
        )

        # Directory setup is now done by the container's start.sh,
        # but run it again as a safety net (idempotent operations)
        _update_topology_nodes_and_publish(execution_round, [
            ('env.llm', 'completed'), ('env.components', 'running'),
        ])
        _publish_progress(execution_round, 'initializing', 'Setting up container', 9)
        setup_ok = async_to_sync(workspace.setup_directories)()
        if not setup_ok:
            raise RuntimeError("Failed to setup container directories")

        # Mark ready and pop init commands
        ecs_context['ecs_ready'] = True
        execution_round.execution_phase = 'ecs_started'
        init_commands = ecs_context.pop('pending_init_commands', [])
        execution_round.ecs_context = ecs_context
        execution_round.save(update_fields=['ecs_context', 'execution_phase', 'updated_at'])

        logger.info(
            f"[ecs_init_task] Fallback setup complete for {execution_round_id}, "
            f"init_commands={len(init_commands)}"
        )

        if init_commands:
            execution_round.execution_phase = 'container_init'
            execution_round.save(update_fields=['execution_phase', 'updated_at'])
            _publish_progress(
                execution_round, 'initializing',
                f'Initializing container ({len(init_commands)} steps)', 9,
            )

            init_task_id = _push_init_task_to_container(
                execution_round, init_commands, task_arn,
            )
            execution_round.ecs_context['init_task_id'] = init_task_id
            execution_round.save(update_fields=['ecs_context', 'updated_at'])

            logger.info(
                f"[ecs_init_task] Init task pushed for {execution_round_id}. "
                f"init_task_id={init_task_id}"
            )
        else:
            logger.info(f"[ecs_init_task] No init commands, triggering next phase for {execution_round_id}")
            _publish_progress(execution_round, 'executing', 'Starting execution', 10)
            _trigger_next_phase(execution_round)

        return {
            'status': 'fallback_initialized',
            'execution_round_id': execution_round_id,
            'init_commands_count': len(init_commands),
        }

    except self.MaxRetriesExceededError:
        logger.error(
            f"[ecs_init_task] ECS container not ready after all retries "
            f"for {execution_round_id}"
        )
        execution_round.fail("ECS container did not become ready in time")
        _publish_status_change(
            execution_round, 'failed',
            'ECS container startup timed out',
        )
        return {'status': 'error', 'error': 'ECS startup timeout'}

    except Exception as e:
        # Let Celery Retry exceptions propagate (raised by self.retry())
        from celery.exceptions import Retry as CeleryRetry
        if isinstance(e, CeleryRetry):
            raise

        error_msg = f"{type(e).__name__}: {str(e)}"
        logger.error(f"[ecs_init_task] Failed: {error_msg}")
        import traceback as tb
        logger.error(f"[ecs_init_task] Traceback: {tb.format_exc()}")

        execution_round.fail(error_msg)
        _publish_status_change(
            execution_round, 'failed',
            f'Container initialization failed: {str(e)}',
        )
        return {'status': 'error', 'error': error_msg}
