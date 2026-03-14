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

    # Stage 2: Planning (scaffold is included here as framework setup)
    plan_stage = {
        'id': 'plan',
        'label': '规划',
        'nodes': [
            _node_info('plan.strategy', '策略规划'),
            _node_info('plan.taskgraph', '构建任务图'),
            _node_info('scaffold', '框架搭建'),
        ],
    }

    # Stage 3: Execution (dynamic from task_graph_state)
    exec_nodes = []
    for node in task_graph_state.get('nodes', []):
        nid = node.get('node_id', '')
        if not nid or nid == 'scaffold':
            continue
        req = node.get('requirement', '')
        if isinstance(req, dict):
            label = req.get('notes', '') or req.get('content', '') or str(req)
        else:
            label = str(req) if req else nid
        # Truncate long labels
        if len(label) > 80:
            label = label[:77] + '...'

        # agent_name 可能为 None（key 存在但值为 None），需要用 or 兜底
        resolved_agent_name = (
            node.get('agent_name')
            or node.get('agent_no')
            or node.get('agent_id')
            or nid
        )
        exec_nodes.append(_node_info(
            nid, label,
            type='task',
            agent_id=node.get('agent_id', ''),
            agent_name=resolved_agent_name,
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

    First tries DB topology_state. If empty (e.g. container orchestrator
    which publishes via Redis only), falls back to replaying the Redis
    event history to reconstruct the latest topology snapshot.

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
        # Fallback: reconstruct from Redis event history (container orchestrator path)
        rebuilt = _rebuild_topology_from_redis(str(execution_round.id))
        if rebuilt:
            return rebuilt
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


def _rebuild_topology_from_redis(execution_round_id: str) -> dict | None:
    """Reconstruct topology by replaying topology events from Redis history.

    The container orchestrator publishes topology_init and topology_update
    events to a Redis LIST but does not persist them in the DB. This
    function replays those events to build the current topology snapshot.

    Args:
        execution_round_id: Execution round UUID string.

    Returns:
        `dict | None`:
            Reconstructed topology dict, or None if no events found.
    """
    import json as _json

    try:
        from observability.pubsub import _get_redis_client
        client = _get_redis_client()
        if not client:
            return None

        history_key = f"stream_events:{execution_round_id}"
        raw_events = client.lrange(history_key, 0, -1)
        if not raw_events:
            return None
    except Exception:
        return None

    # Replay: last topology_init wins, then apply subsequent updates
    current_topo = None
    for raw in raw_events:
        try:
            event = _json.loads(raw)
        except (_json.JSONDecodeError, TypeError):
            continue
        event_type = event.get('type', '')
        data = event.get('data', {})

        if event_type == 'topology_init':
            current_topo = data
        elif event_type == 'topology_update' and current_topo:
            for update in data.get('updates', []):
                for stage in current_topo.get('pipeline', []):
                    for node in stage.get('nodes', []):
                        if node.get('id') == update.get('node_id'):
                            node['status'] = update.get('status', node['status'])
                            if update.get('started_at'):
                                node['started_at'] = update['started_at']
                            if update.get('completed_at'):
                                node['completed_at'] = update['completed_at']
            if data.get('progress'):
                current_topo['progress'] = data['progress']

    return current_topo


def _sync_team_members_from_taskgraph(
    project_id: int,
    task_graph_state: dict,
) -> None:
    """Sync TeamMember records to match actual TaskGraph agents.

    Ensures the frontend monitoring page shows the correct agents.
    Creates missing TeamMembers for agents that appear in the task graph
    but are not yet in the team.

    IMPORTANT: This function must be called AFTER ``_patch_task_graph_agent_nos``
    so that each node already carries a resolved ``agent_no``.  It uses exact
    ``agent_no`` matching only — no prefix/fuzzy matching — to avoid
    accidentally pulling in unrelated agents.

    Args:
        project_id (`int`):
            Project ID
        task_graph_state (`dict`):
            TaskGraph state dict with 'nodes' list (already patched)
    """
    from api.models import Agent, TeamMember

    nodes = task_graph_state.get('nodes', [])
    if not nodes:
        return

    # Collect unique agent_nos from TaskGraph (skip scaffold).
    # Prefer the resolved ``agent_no``; fall back to ``agent_id`` only when
    # ``agent_no`` is absent (should not happen after patching).
    seen: set[str] = set()
    taskgraph_agents: list[dict] = []
    for node in nodes:
        agent_no = node.get('agent_no') or node.get('agent_id', '')
        if not agent_no or agent_no == 'scaffold' or agent_no in seen:
            continue
        seen.add(agent_no)
        taskgraph_agents.append({
            'agent_no': agent_no,
            'agent_name': node.get('agent_name', agent_no),
        })

    if not taskgraph_agents:
        return

    # Get existing team members' agent_nos
    existing_agent_nos = set(
        TeamMember.objects.filter(project_id=project_id)
        .select_related('agent')
        .values_list('agent__agent_no', flat=True)
    )

    synced = 0
    for tg_agent in taskgraph_agents:
        agent_no = tg_agent['agent_no']

        if agent_no in existing_agent_nos:
            continue

        # Exact match only — no prefix/fuzzy matching
        backend_agent = Agent.objects.filter(agent_no=agent_no).first()
        if not backend_agent:
            logger.info(
                f"[_sync_team_members] No Agent with agent_no={agent_no}, "
                f"skipping (will not create spurious TeamMember)"
            )
            continue

        TeamMember.objects.create(
            project_id=project_id,
            agent=backend_agent,
            role=tg_agent['agent_name'],
            status='Await',
        )
        synced += 1
        existing_agent_nos.add(agent_no)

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


# ============================================================================
# Per-Tool-Call helpers removed (A2A migration Phase 5)
# The following functions were deleted:
#   - _load_agent_mcp_clients, _save_claude_code_usage
#   - _collect_project_assets, _download_assets_to_ecs
#   - _save_design_state_to_ecs, _collect_all_skills, _sync_skills_to_ecs
#   - _collect_agent_skill_ids, _deferred_search_mcp_and_skills
#   - _install_external_skills_to_ecs, _collect_design_state_data
#   - _build_init_commands, _collect_agent_manifests_from_db
#   - _push_init_task_to_container, _push_finalize_task_to_container
#   - _finalize_db_operations, finalize_timeout_watchdog
#   - _trigger_next_phase, _build_info_gather_prompt
#   - _push_info_gather_claudecode, _collect_project_mcp_configs
#   - _inject_multimodal_mcp, _install_mcp_to_ecs_container
#   - _serialize_tool_result, _get_structured_requirements
#   - _is_per_requirement_format
#   - _build_technical_acceptance_prompt, _build_build_verify_prompt
#   - _build_requirement_verify_prompt, _build_runtime_verify_prompt
#   - _build_acceptance_steps, _build_user_acceptance_prompt
#   - _build_acceptance_prompt, _parse_acceptance_result
#   - _extract_text_from_result, _convert_tool_result
#   - _normalize_acceptance_keys, _parse_acceptance_via_llm
#   - _extract_report_text, _save_acceptance_report
#   - execute_project_task (deprecated v1)
# ============================================================================


# Stub for backward-compatible imports (callback views import these lazily)
def _trigger_next_phase(execution_round):
    """[STUB] Per-Tool-Call trigger removed in A2A migration."""
    logger.warning("[_trigger_next_phase] Per-Tool-Call stub called — no-op in A2A")


def _finalize_db_operations(execution_round, result_data: dict, **kwargs):
    """[STUB] Per-Tool-Call finalize removed in A2A migration."""
    logger.warning("[_finalize_db_operations] Per-Tool-Call stub called — no-op in A2A")


def _push_init_task_to_container(*args, **kwargs):
    """[STUB] Per-Tool-Call init removed in A2A migration."""
    logger.warning("[_push_init_task_to_container] Per-Tool-Call stub called — no-op in A2A")


# Per-Tool-Call @shared_task stubs — prevent ImportError in callback views
# These views (ToolCallbackView, EcsReadyCallbackView, etc.) are dead in A2A
# but still exist in views.py with lazy imports.

class _DeprecatedTask:
    """Fake Celery task object for backward compatibility."""
    def delay(self, *args, **kwargs):
        logger.warning("[DeprecatedTask] Per-Tool-Call task called — no-op in A2A")
        return None
    def apply_async(self, *args, **kwargs):
        logger.warning("[DeprecatedTask] Per-Tool-Call task called — no-op in A2A")
        return None

agent_reasoning_task = _DeprecatedTask()
acceptance_completion_task = _DeprecatedTask()
acceptance_step_handler = _DeprecatedTask()
merge_completion_task = _DeprecatedTask()
round_orchestrator_task = _DeprecatedTask()
execute_project_task_v2 = _DeprecatedTask()


def sync_filetree_incremental(*args, **kwargs):
    """[STUB] Per-Tool-Call sync removed in A2A migration."""
    logger.warning("[sync_filetree_incremental] Per-Tool-Call stub called — no-op in A2A")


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
                    f"age={age_min:.0f}min). Marking as failed (A2A migration)."
                )
                recovered_completed += 1

            # Mark as failed to prevent re-triggering on next cycle.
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


@shared_task(bind=True)
def suggest_agents_task(self, project_id, requirements, stream_id, user_id, tenant_id):
    """Suggest agents for project requirements via Celery + Centrifugo.

    Moves the LLM-based team planning and agent matching logic from the
    synchronous SSE stream into an asynchronous Celery task. Progress
    events are published to a Centrifugo channel instead of being yielded
    as SSE chunks.

    Args:
        project_id (`int`):
            The project to suggest agents for.
        requirements (`list[dict]`):
            List of requirement dicts with 'id', 'content', and optional 'tags'.
        stream_id (`str`):
            Client-generated UUID for the Centrifugo channel.
        user_id (`str`):
            The requesting user's ID.
        tenant_id (`str`):
            The requesting user's tenant ID.
    """
    import json
    import uuid
    from typing import Any

    channel = f"suggest:{project_id}:{stream_id}"

    def _publish(event_type: str, data: dict[str, Any]) -> None:
        """Publish an event to the Centrifugo channel (fire-and-forget)."""
        try:
            from observability.centrifugo import get_centrifugo_client
            client = get_centrifugo_client()
            if client:
                client.publish(channel, {'type': event_type, **data})
        except Exception as exc:
            logger.debug("[suggest_agents_task] Centrifugo publish failed: %s", exc)

    # ------------------------------------------------------------------
    # Load project and requirements
    # ------------------------------------------------------------------
    try:
        from api.models import Project
        project = Project.objects.get(pk=project_id)
    except Exception as exc:
        logger.error("[suggest_agents_task] Project %s not found: %s", project_id, exc)
        _publish('error', {'error': f'Project not found: {project_id}', 'phase': 'init'})
        return

    if not requirements:
        _publish('error', {'error': 'Requirements list cannot be empty', 'phase': 'init'})
        return

    # ------------------------------------------------------------------
    # Phase 1: LLM streaming role planning with Tool Use
    # ------------------------------------------------------------------
    from execution.suggest_agents import (
        TEAM_PLANNING_PROMPT,
        TEAM_PLANNING_TOOL,
        _find_best_library_agent_for_role,
        _compute_metaso_estimated_score,
        _format_requirements_for_prompt,
    )
    from execution.suggest_agents_stream import _compute_parent_requirement_indices

    _publish('planning_start', {
        'totalRequirements': len(requirements),
        'message': 'AI is analyzing requirements and planning team structure...',
    })

    # Initialise LLM client
    try:
        from agentscope.scripts._llm_config import get_agent_llm_config
        cfg = get_agent_llm_config()
        provider = cfg['provider']
        api_key = cfg['api_key']
        base_url = cfg['base_url']
        model = cfg['model']

        if not api_key or not provider:
            raise ValueError('AGENT_LLM_PROVIDER or AGENT_LLM_API_KEY not configured')

        logger.info("[suggest_agents_task] Using provider=%s, model=%s", provider, model)
    except Exception as exc:
        logger.error("[suggest_agents_task] LLM init failed: %s", exc)
        _publish('error', {'error': f'LLM initialization failed: {exc}', 'phase': 'init'})
        return

    requirements_text = _format_requirements_for_prompt(requirements)
    prompt = TEAM_PLANNING_PROMPT.format(requirements_text=requirements_text)
    messages = [{'role': 'user', 'content': prompt}]

    parsed_plan = None
    _LLM_MAX_ATTEMPTS = 3

    # ---- Anthropic-compatible providers ----
    if provider in ('zhipu-anthropic', 'minimax', 'anthropic', 'siliconflow'):
        from anthropic import Anthropic

        extra_kwargs: dict[str, Any] = {}
        if provider == 'zhipu-anthropic':
            extra_kwargs['default_headers'] = {'Authorization': f'Bearer {api_key}'}

        if provider == 'minimax':
            client = Anthropic(auth_token=api_key, base_url=base_url, **extra_kwargs)
        else:
            client = Anthropic(api_key=api_key, base_url=base_url, **extra_kwargs)

        last_error = None

        for attempt in range(1, _LLM_MAX_ATTEMPTS + 1):
            parsed_plan = None

            try:
                stream = client.messages.create(
                    model=model,
                    system='你是一个专业的项目团队规划专家。',
                    messages=messages,
                    max_tokens=4000,
                    tools=[TEAM_PLANNING_TOOL],
                    tool_choice={'type': 'any'},
                    stream=True,
                )
            except Exception as exc:
                last_error = str(exc)
                logger.warning(
                    "[suggest_agents_task] Attempt %d/%d: stream creation failed: %s",
                    attempt, _LLM_MAX_ATTEMPTS, exc,
                )
                if attempt < _LLM_MAX_ATTEMPTS:
                    _publish('planning_progress', {
                        'message': f'Retrying LLM call ({attempt}/{_LLM_MAX_ATTEMPTS})...',
                    })
                continue

            tool_use_started = False
            tool_use_json = ''

            try:
                for event in stream:
                    event_type = getattr(event, 'type', None)

                    if event_type == 'content_block_start':
                        block = getattr(event, 'content_block', None)
                        if block and getattr(block, 'type', None) == 'tool_use':
                            tool_name = getattr(block, 'name', None)
                            if tool_name == 'save_team_plan':
                                tool_use_started = True
                                tool_use_json = ''
                                _publish('planning_progress', {
                                    'message': 'Generating team structure...',
                                })

                    elif event_type == 'content_block_delta':
                        delta = getattr(event, 'delta', None)
                        if delta and tool_use_started:
                            json_delta = getattr(delta, 'partial_json', None)
                            if json_delta:
                                tool_use_json += json_delta
                                if len(tool_use_json) % 200 == 0:
                                    _publish('planning_progress', {
                                        'bytesReceived': len(tool_use_json),
                                    })

                    elif event_type == 'content_block_stop':
                        if tool_use_started:
                            try:
                                parsed_plan = json.loads(tool_use_json)
                                logger.info(
                                    "[suggest_agents_task] Parsed tool_use: %d roles",
                                    len(parsed_plan.get('roles', [])),
                                )
                            except json.JSONDecodeError as exc:
                                logger.error("Failed to parse tool_use JSON: %s", exc)
                            tool_use_started = False

            except Exception as exc:
                last_error = str(exc)
                logger.warning(
                    "[suggest_agents_task] Attempt %d/%d: streaming error: %s",
                    attempt, _LLM_MAX_ATTEMPTS, exc,
                )
                if attempt < _LLM_MAX_ATTEMPTS:
                    _publish('planning_progress', {
                        'message': f'Retrying LLM call ({attempt}/{_LLM_MAX_ATTEMPTS})...',
                    })
                continue

            if parsed_plan and parsed_plan.get('roles'):
                if attempt > 1:
                    logger.info(
                        "[suggest_agents_task] Succeeded on attempt %d/%d",
                        attempt, _LLM_MAX_ATTEMPTS,
                    )
                break

            logger.warning(
                "[suggest_agents_task] Attempt %d/%d: no valid tool_use (json_len=%d)",
                attempt, _LLM_MAX_ATTEMPTS, len(tool_use_json),
            )
            last_error = 'LLM did not produce valid tool_use output'
            if attempt < _LLM_MAX_ATTEMPTS:
                _publish('planning_progress', {
                    'message': f'LLM did not return structured output, retrying ({attempt}/{_LLM_MAX_ATTEMPTS})...',
                })

        if not parsed_plan or not parsed_plan.get('roles'):
            error_msg = last_error or 'Failed to parse team plan from LLM response'
            logger.error(
                "[suggest_agents_task] All %d attempts failed: %s",
                _LLM_MAX_ATTEMPTS, error_msg,
            )
            _publish('error', {
                'error': f'Failed after {_LLM_MAX_ATTEMPTS} attempts: {error_msg}',
                'phase': 'planning',
            })
            return

    # ---- OpenAI-compatible providers ----
    elif provider in ('openai',):
        from openai import OpenAI

        client = OpenAI(api_key=api_key, base_url=base_url)

        openai_tools = [{
            'type': 'function',
            'function': {
                'name': TEAM_PLANNING_TOOL['name'],
                'description': TEAM_PLANNING_TOOL['description'],
                'parameters': TEAM_PLANNING_TOOL['input_schema'],
            },
        }]

        try:
            stream = client.chat.completions.create(
                model=model,
                messages=messages,
                max_tokens=4000,
                tools=openai_tools,
                stream=True,
            )
        except Exception as exc:
            logger.error("[suggest_agents_task] LLM stream creation failed: %s", exc)
            _publish('error', {
                'error': f'LLM stream creation failed: {exc}',
                'phase': 'planning',
            })
            return

        function_call_json = ''

        try:
            for event in stream:
                if hasattr(event, 'choices') and event.choices:
                    delta = event.choices[0].delta
                    if hasattr(delta, 'tool_calls') and delta.tool_calls:
                        tool_call = delta.tool_calls[0]
                        if hasattr(tool_call, 'function') and tool_call.function:
                            args_delta = getattr(tool_call.function, 'arguments', '')
                            if args_delta:
                                function_call_json += args_delta
                                if len(function_call_json) % 200 == 0:
                                    _publish('planning_progress', {
                                        'bytesReceived': len(function_call_json),
                                    })

            if function_call_json:
                try:
                    parsed_plan = json.loads(function_call_json)
                    logger.info(
                        "[suggest_agents_task] Parsed function call: %d roles",
                        len(parsed_plan.get('roles', [])),
                    )
                except json.JSONDecodeError as exc:
                    logger.error("Failed to parse function call JSON: %s", exc)

        except Exception as exc:
            logger.error("[suggest_agents_task] LLM streaming error: %s", exc)
            _publish('error', {
                'error': f'LLM streaming error: {exc}',
                'phase': 'planning',
            })
            return

    else:
        _publish('error', {'error': f'Unknown provider: {provider}', 'phase': 'init'})
        return

    # ------------------------------------------------------------------
    # Validate parsed plan
    # ------------------------------------------------------------------
    if not parsed_plan or not parsed_plan.get('roles'):
        _publish('error', {
            'error': 'Failed to parse team plan from LLM response',
            'phase': 'planning',
        })
        return

    roles_to_match = parsed_plan.get('roles', [])

    # Send role_parsed events
    for i, role in enumerate(roles_to_match):
        _publish('role_parsed', {'index': i, 'role': role})

    # ------------------------------------------------------------------
    # Phase 2: Agent matching
    # ------------------------------------------------------------------
    total_roles = len(roles_to_match)
    _publish('matching_start', {
        'totalRoles': total_roles,
        'message': 'Matching agents from library...',
    })

    suggestions: list[dict[str, Any]] = []

    for i, role_spec in enumerate(roles_to_match):
        role_name = role_spec.get('role', 'Unknown')
        name = role_spec.get('name', role_name)
        description = role_spec.get('description', '')
        tags = role_spec.get('tags', role_spec.get('skills', []))
        if not tags:
            tags = role_spec.get('skills_search_queries', [])
        domains = role_spec.get('domains', [])
        assigned_requirements = role_spec.get('assigned_requirements', [])
        priority = role_spec.get('priority', 'medium')
        search_query = role_spec.get('search_query', '')

        if not search_query:
            search_query = f"{role_name} {' '.join(tags[:3])} best practices"

        metaso_agent_id = f"metaso_{role_name.replace(' ', '_')}_{uuid.uuid4().hex[:8]}"
        metaso_score = _compute_metaso_estimated_score({'tags': tags, 'domains': domains})

        mcp_search_queries = role_spec.get('mcp_search_queries', [])
        skills_search_queries = role_spec.get('skills_search_queries', [])
        mcp_configs: list[dict[str, Any]] = []
        skill_ids: list[str] = []

        metaso_agent = {
            'agent_id': metaso_agent_id,
            'name': name,
            'description': description,
            'tags': tags,
            'domains': domains,
            'parent_domain': None,
            'system_prompt': f'You are {name}, responsible for {description}',
            'estimated_score': metaso_score,
            'assigned_requirements': assigned_requirements,
            'priority': priority,
            'search_query': search_query,
            'mcp_search_queries': mcp_search_queries,
            'mcp_configs': mcp_configs,
            'skills_search_queries': skills_search_queries,
            'skill_ids': skill_ids,
        }

        library_agent = _find_best_library_agent_for_role(
            role=role_name,
            skills=tags,
            domains=domains,
        )

        library_score = library_agent['score'] if library_agent else 0.0
        default_is_metaso = metaso_score >= library_score
        default_agent_id = (
            metaso_agent_id if default_is_metaso
            else (library_agent['agent_id'] if library_agent else metaso_agent_id)
        )

        parent_indices = _compute_parent_requirement_indices(
            assigned_requirements,
            requirements,
        )

        suggestion = {
            'role': role_name,
            'metaso_agent': metaso_agent,
            'library_agent': library_agent,
            'default_is_metaso': default_is_metaso,
            'default_agent_id': default_agent_id,
            'parent_requirement_indices': parent_indices,
        }
        suggestions.append(suggestion)

        _publish('agent_matched', {
            'index': i,
            'role': role_name,
            'metasoAgent': metaso_agent,
            'libraryAgent': library_agent,
            'defaultIsMetaso': default_is_metaso,
            'defaultAgentId': default_agent_id,
            'parentRequirementIndices': parent_indices,
        })

    # ------------------------------------------------------------------
    # Done: persist team_plan and publish final event
    # ------------------------------------------------------------------
    reasoning = parsed_plan.get('reasoning', '') if parsed_plan else ''
    complexity = parsed_plan.get('complexity', 'medium') if parsed_plan else 'medium'
    project_analysis = parsed_plan.get('project_analysis', '') if parsed_plan else ''

    try:
        project.team_plan = suggestions
        project.save(update_fields=['team_plan', 'updated_at'])
        logger.info("[suggest_agents_task] Saved team_plan for project %s", project_id)
    except Exception as exc:
        logger.error("[suggest_agents_task] Failed to save team_plan: %s", exc)

    _publish('done', {
        'suggestions': suggestions,
        'reasoning': reasoning,
        'complexity': complexity,
        'projectAnalysis': project_analysis,
    })

    return {'status': 'ok', 'suggestions_count': len(suggestions)}

