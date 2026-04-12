# -*- coding: utf-8 -*-
"""HiveCore Runner - planning pipeline for A2A orchestration.

Provides functions for LLM initialization, HiveCore component setup,
and TaskGraph construction from requirements. Used by orchestration/tasks.py.

Per-Tool-Call execution code (HiveCoreRunner class, ~1400 lines) was removed
in A2A migration Phase 5.
"""
import logging
import os
from typing import Any

from django.conf import settings

# 三省 has moved inside the container (container_orchestrator._run_sansheng_consensus).
# This outer flag is kept disabled — the outer path uses the original AA flow.
SANSHENG_ENABLED = False

from api.models import Project
from execution.adapters import (
    IntentRequestAdapter,
    AcceptanceCriteriaAdapter,
    TaskGraphAdapter,
)
from execution.models import ExecutionRound

logger = logging.getLogger(__name__)


# 检查是否运行在 AWS ECS 中
IS_AWS_ECS = (
    getattr(settings, 'AWS_EXECUTION_ENV', None) == 'AWS_ECS_FARGATE'
    or settings.ENVIRONMENT == 'aws_ecs'
)



# ============================================================================
# Functions needed by A2A orchestration (orchestration/tasks.py)
# Per-Tool-Call code removed in A2A migration Phase 5
# Removed: HiveCoreRunner class (~1400 lines), run_hivecore_for_api,
#   save_execution_snapshot_to_project, run_acceptance_validation,
#   create_agent_for_task, get_ready_nodes_from_state, all_nodes_completed
# ============================================================================


def initialize_llm_for_task() -> Any:
    """初始化 LLM 模型（独立于 HiveCoreRunner）。

    Uses the cached LLM instance from get_llm() to avoid creating
    new httpx Client / boto3 sessions on every Celery task invocation.

    Returns:
        LLM 模型实例

    来源: agentscope/scripts/_llm_utils.py:get_llm
    """
    from agentscope.scripts._llm_utils import get_llm

    llm, provider = get_llm()
    logger.info(f"[initialize_llm_for_task] LLM initialized (cached): {provider}")
    return llm


async def initialize_hivecore_components_for_task(
    project: Project,
    execution_round: ExecutionRound,
    llm: Any,
    workspace_dir: str = "/workspace",
) -> dict:
    """初始化 HiveCore 核心组件（用于 Per-Tool-Call 任务）。

    这是一个轻量级的初始化函数，初始化规划和 Agent 调度所需的组件，
    以及 WebhookExporter 用于推送 token 统计。不启动 ECS 容器。

    Args:
        project: Django Project 实例
        execution_round: ExecutionRound 实例（需要 select_related('tenant')）
        llm: LLM 模型实例
        workspace_dir: 工作目录路径

    Returns:
        包含核心组件的字典:
        - orchestrator: AssistantOrchestrator
        - task_graph_builder: TaskGraphBuilder
        - system_registry: SystemRegistry
        - project_pool: ProjectPool
        - memory_pool: MemoryPool
    """
    from agentscope.ones import (
        SystemRegistry,
        ProjectPool,
        MemoryPool,
        ResourceLibrary,
        AssistantOrchestrator,
        TaskGraphBuilder,
    )
    # 启用 AgentScope tracing
    try:
        from agentscope import _config
        _config.trace_enabled = True
        _config.current_project_id = str(project.id)
        logger.info(
            f"[initialize_hivecore_components_for_task] Tracing enabled: "
            f"project_id={_config.current_project_id}"
        )
    except Exception as e:
        logger.warning(f"[initialize_hivecore_components_for_task] Failed to enable tracing: {e}")

    # ⭐ 配置 WebhookExporter 用于推送 token 统计
    try:
        from agentscope.observability import ObservabilityHub, WebhookExporter

        backend_url = getattr(settings, 'INTERNAL_API_URL', 'http://localhost:8000')
        observability_api_url = f"{backend_url}/api/v1/observability"

        # 获取 tenant API key
        api_key = None
        if execution_round.tenant and execution_round.tenant.api_key:
            api_key = execution_round.tenant.api_key

        logger.info(
            f"[initialize_hivecore_components_for_task] Configuring WebhookExporter: "
            f"url={observability_api_url}, has_api_key={bool(api_key)}"
        )

        exporter = WebhookExporter(
            api_url=observability_api_url,
            api_key=api_key,
            timeout=10.0,
            async_mode=True,
            extra_headers={
                "X-Execution-Round": str(execution_round.id),
                "X-Tenant-Id": str(execution_round.tenant_id) if execution_round.tenant_id else "",
            },
        )

        hub = ObservabilityHub()
        hub.set_webhook(exporter)
        logger.info("[initialize_hivecore_components_for_task] WebhookExporter configured successfully")
    except Exception as e:
        logger.warning(f"[initialize_hivecore_components_for_task] Failed to configure WebhookExporter: {e}")

    # 初始化 Agent 注册表
    from execution.services.agent_registry import AgentRegistryService
    init_result = AgentRegistryService.initialize_registry()
    registry_path = AgentRegistryService.get_registry_for_orchestrator()
    logger.info(
        f"[initialize_hivecore_components_for_task] Registry initialized: "
        f"agents={init_result['builtin_agents_registered']}"
    )

    # 初始化核心组件
    system_registry = SystemRegistry()
    project_pool = ProjectPool()
    memory_pool = MemoryPool()
    resource_library = ResourceLibrary()

    # AssistantOrchestrator
    # spawn_factory=None: 禁止动态创建 Agent
    # 原因: 动态创建的 Agent 不在 TeamMember 列表中，
    # 导致前端 Agent 卡片无法匹配 SSE 事件（agent_name 不一致）。
    # 所有任务只分配给用户已选择的 TeamMember，通过 AA 评分匹配。
    orchestrator = AssistantOrchestrator(
        system_registry=system_registry,
        spawn_factory=None,
        enable_multi_agent=True,
        model_config_name=getattr(settings, 'HIVECORE_MODEL_CONFIG', None),
    )
    loaded_count = orchestrator.load_from_registry(registry_path=registry_path)
    orchestrator.workspace_dir = workspace_dir

    # 设置 LLM 到 TeamSelector，用于分析需求复杂度和协作模式
    orchestrator.set_team_selector_model(llm)

    logger.info(f"[initialize_hivecore_components_for_task] Loaded {loaded_count} agents")

    # TaskGraphBuilder (fallback_agent_id=None: 不使用预设的 fallback agent)
    task_graph_builder = TaskGraphBuilder(
        fallback_agent_id=None,
        use_type_routing=True,
    )

    return {
        'orchestrator': orchestrator,
        'task_graph_builder': task_graph_builder,
        'system_registry': system_registry,
        'project_pool': project_pool,
        'memory_pool': memory_pool,
        'resource_library': resource_library,
    }


def _build_sequential_chain(nodes_data: list[dict]) -> list[tuple[str, str]]:
    """Build a linear dependency chain across all nodes.

    This forces strictly sequential execution so that each agent can
    build upon its predecessor's output in the shared workspace.

    Args:
        nodes_data: List of node dicts (must contain ``node_id``).

    Returns:
        List of ``(predecessor_id, successor_id)`` edge tuples.
    """
    node_ids = [n['node_id'] for n in nodes_data]
    edges: list[tuple[str, str]] = []
    for i in range(len(node_ids) - 1):
        edges.append((node_ids[i], node_ids[i + 1]))
    return edges


def _build_scaffold_node(
    nodes_data: list[dict],
    requirement: str,
) -> dict:
    """构建 scaffold 节点，包含所有需求的概要作为上下文。

    Args:
        nodes_data (`list[dict]`):
            已有的节点数据列表
        requirement (`str`):
            用户原始需求文本

    Returns:
        `dict`:
            scaffold 节点的 node_data dict
    """
    # 收集所有需求摘要，供 scaffold 了解项目全貌
    req_summaries = []
    for i, n in enumerate(nodes_data, 1):
        req = n.get('requirement', {})
        notes = (
            req.get('notes', '') if isinstance(req, dict) else str(req or '')
        )
        brief = notes[:150] + '...' if len(notes) > 150 else notes
        req_summaries.append(f"{i}. {brief}")

    summaries_text = '\n'.join(req_summaries)
    node_count = len(nodes_data)

    scaffold_requirement = {
        'notes': f"""【项目规范设计】
你是总规划师。请为本项目输出一份**协作规范文档**（纯文本），后续有 {node_count} 个 Agent 将各自独立按照你的规范并行工作。

**重要：你不需要直接产出最终交付物。你的产出是一份文字规范，会被传递给后续所有 Agent 作为工作指引。**

## 子任务概览
{summaries_text}

## 用户原始需求
{requirement}

## 你需要输出的规范内容

### 1. 需求分析
- 判断项目类型（软件开发、设计、文档、数据分析、等）
- 确定整体方案和关键决策

### 2. 产出结构
- 最终交付物的整体结构（如果是代码则给出目录树，如果是文档则给出大纲）
- 各部分的用途说明

### 3. 任务职责分配
- 每个 Agent 负责产出哪些内容（按需求编号 req-001 ~ req-{node_count:03d} 分配）
- **关键：不同 Agent 之间的职责不能重叠**
- 如有共享部分（入口文件、配置文件、公共模块等），明确指定由哪个 Agent 负责

### 4. 协作约定
- 各部分之间的接口约定（如果适用）
- 命名规范、风格约定
- 需要保持一致的关键约束""",
        'tags': ['scaffold'],
        'domains': [],
    }

    return {
        'node_id': 'scaffold',
        'agent_id': 'scaffold',
        'agent_name': '框架搭建',
        'agent_ids': ['scaffold'],
        'requirement': scaffold_requirement,
        'status': 'pending',
        'metadata': {
            'is_scaffold': True,
        },
    }


def _infer_tech_constraints(requirement: str) -> list[str]:
    """通过 LLM 推断需求隐含的技术栈约束。

    分析用户需求文本，推断出必须遵守的技术栈约束。
    例如用户说"网页"→ 必须用 HTML/CSS/JS，禁止桌面 GUI。

    Args:
        requirement: 用户需求原文

    Returns:
        技术栈约束字符串列表（可能为空）
    """
    from asgiref.sync import async_to_sync
    from agentscope.scripts._llm_utils import call_llm_json

    llm = initialize_llm_for_task()

    prompt = f"""分析以下用户需求，推断技术栈约束和架构建议。

【用户需求】
{requirement}

【平台上下文】
本平台的交付物通过浏览器在线预览和访问。因此：
- 如果需求是软件/应用类，优先推荐 Web 技术（HTML/CSS/JS 或 Web 框架），因为浏览器可直接预览
- 桌面 GUI（tkinter、PyQt、Electron）和纯命令行程序无法在线预览，除非用户明确要求，否则不推荐
- 平台支持前后端分离架构，也支持纯前端单页应用，根据需求复杂度判断

【任务】
输出两类内容：

1. **硬约束**（constraints）：用户需求明确隐含的技术要求，必须遵守
   - 提到"网页""网站""Web""浏览器" → 必须 Web 技术
   - 提到"APP""移动应用" → 必须移动端
   - 提到"CLI""命令行" → 必须终端界面
   - 提到特定技术（React、Vue、Go 等）→ 必须使用该技术

2. **架构建议**（recommendations）：基于需求复杂度的架构引导（软性建议）
   - 简单需求（计算器、展示页、小工具）→ 纯前端 HTML/CSS/JS 即可
   - 中等需求（带数据管理的应用，如待办事项、博客）→ 建议前后端分离
   - 复杂需求（涉及用户系统、数据持久化、多角色权限）→ 建议前端 + 后端 API + 管理后台
   - 纯文档/报告类需求 → 不需要技术架构建议

【输出格式】
```json
{{
  "constraints": ["硬约束（强制）"],
  "recommendations": ["架构建议（引导性）"]
}}
```

没有则填空列表。constraints 最多 2 条，recommendations 最多 2 条，精炼概括。"""

    try:
        result, _ = async_to_sync(call_llm_json)(
            llm,
            [
                {"role": "system", "content": "你是技术架构分析师。根据需求和平台特性，给出精准的技术约束和合理的架构建议。"},
                {"role": "user", "content": prompt},
            ],
            temperature=0.1,
            label="infer_tech_constraints",
        )

        hard = result.get("constraints", [])
        soft = result.get("recommendations", [])
        if not isinstance(hard, list):
            hard = []
        if not isinstance(soft, list):
            soft = []

        # 硬约束原样输出，软建议加前缀区分
        combined = list(hard)
        for rec in soft:
            combined.append(f"【建议】{rec}")

        if combined:
            logger.info(
                f"[_infer_tech_constraints] Inferred {len(hard)} constraints + "
                f"{len(soft)} recommendations: {combined}"
            )
        return combined

    except Exception as e:
        logger.warning(f"[_infer_tech_constraints] Failed: {e}")
        return []


def build_task_graph_from_requirement(
    orchestrator: Any,
    task_graph_builder: Any,
    project: Project,
    requirement: str,
) -> dict:
    """根据需求构建 TaskGraph。

    Args:
        orchestrator: AssistantOrchestrator 实例
        task_graph_builder: TaskGraphBuilder 实例
        project: Django Project 实例
        requirement: 需求文本

    Returns:
        TaskGraph 状态字典，可序列化存储到数据库:
        {
            'nodes': [...],
            'topological_order': [...],
            'completed_nodes': [],
            'node_dependencies': {...},
        }
    """
    # ⭐ 使用 from_project 从数据库读取结构化需求
    # 这样每个需求会创建独立的 TaskNode，分配不同的 Agent
    intent = IntentRequestAdapter.from_project(
        project=project,
        user_id=f"project-{project.id}",
        artifact_type=getattr(project, 'artifact_type', '') or None,
    )

    # 记录创建的需求数量
    logger.info(
        f"[build_task_graph_from_requirement] Created IntentRequest with "
        f"{len(intent.requirements)} requirements: {list(intent.requirements.keys())}"
    )

    acceptance = AcceptanceCriteriaAdapter.build_from_project(project)

    # ⭐ 通过 AA 智能匹配分配需求到最合适的 Agent
    # 项目团队成员注册到 orchestrator 候选池，AA 负责：
    # 1. 为每个需求选择最匹配的 Agent（基于 RequirementFitScorer 评分）
    # 2. 决定是否需要多 Agent 协作（LLM 分析复杂度）
    # 3. 确定协作模式（SINGLE/PARALLEL/SEQUENTIAL/ITERATIVE）
    TaskGraphAdapter.register_team_members_as_candidates(
        project=project,
        orchestrator=orchestrator,
    )
    logger.info(
        f"[build_task_graph_from_requirement] Registered team members as candidates, "
        f"total candidates: {len(orchestrator._candidates)}"
    )

    if SANSHENG_ENABLED:
        from hivecore_core.ones._sansheng import SanshengOrchestrator
        from hivecore_core.aa._types import (
            Requirement as AARequirement,
            CandidateRanking,
            RequirementFitBreakdown,
        )
        from hivecore_core.aa._team_selector import (
            TeamSelection,
            RoleAssignment,
        )

        # Build agent pool from registered candidates
        agent_pool = []
        for p in orchestrator._candidates:
            agent_pool.append({
                "agent_id": p.agent_id,
                "name": p.name,
                "tags": sorted(p.capabilities.tags) if p.capabilities.tags else [],
                "domains": sorted(p.capabilities.domains) if p.capabilities.domains else [],
            })

        # Build a sync-callable model wrapper for 三省 components.
        # The agentscope LLM is async; 三省 uses sync model(messages) -> resp.
        model = None
        try:
            llm = initialize_llm_for_task()
            if llm is not None:
                import asyncio

                def _sync_model(messages, **kwargs):
                    """Sync wrapper: async agentscope LLM → sync with .text attr."""
                    # Disable thinking to get clean JSON output
                    kwargs.setdefault("thinking", {"type": "disabled"})

                    async def _call():
                        return await llm(messages, **kwargs)
                    try:
                        loop = asyncio.get_running_loop()
                    except RuntimeError:
                        loop = None
                    if loop is None or not loop.is_running():
                        chat_resp = asyncio.run(_call())
                    else:
                        import concurrent.futures
                        with concurrent.futures.ThreadPoolExecutor(1) as pool:
                            chat_resp = pool.submit(asyncio.run, _call()).result()

                    # Convert ChatResponse.content → simple .text (skip thinking blocks)
                    # Blocks can be dicts or dataclass objects depending on model adapter
                    text_parts = []
                    if hasattr(chat_resp, 'content'):
                        for block in chat_resp.content:
                            btype = block.get('type') if isinstance(block, dict) else getattr(block, 'type', None)
                            if btype == 'thinking':
                                continue
                            if isinstance(block, dict) and 'text' in block:
                                text_parts.append(block['text'])
                            elif hasattr(block, 'text'):
                                text_parts.append(block.text)
                            elif isinstance(block, str):
                                text_parts.append(block)
                    text = "".join(text_parts) or str(chat_resp)

                    class _SimpleResp:
                        pass
                    resp = _SimpleResp()
                    resp.text = text
                    return resp

                model = _sync_model
        except Exception as e:
            logger.warning("[build_task_graph] Failed to init LLM for sansheng: %s", e)

        sansheng = SanshengOrchestrator(model=model, agent_pool=agent_pool)
        sansheng_result = sansheng.plan(
            utterance=intent.utterance,
            requirements=intent.requirements,
        )

        # Convert SanshengResult fragments into requirements + assignments
        # that task_graph_builder.build() understands
        merged_requirements = {}
        merged_team_selections = {}
        merged_edges = []

        for domain, bp in sansheng_result.domain_blueprints.items():
            dispatch = sansheng_result.domain_dispatches.get(domain)
            for frag in bp.fragments:
                # Create a Requirement for each fragment
                merged_requirements[frag.fragment_id] = AARequirement(
                    tags=set(),
                    domains={domain},
                    notes=f"{frag.title}: {frag.description}\n\nAcceptance: {frag.acceptance}",
                    domain=domain,
                )
            # Add intra-domain edges
            if dispatch:
                merged_edges.extend(dispatch.dag_edges)
            merged_edges.extend(bp.dependencies)

        # Add cross-domain edges
        for edge in sansheng_result.cross_domain_edges:
            from_bp = sansheng_result.domain_blueprints.get(edge.from_domain)
            to_bp = sansheng_result.domain_blueprints.get(edge.to_domain)
            if from_bp and to_bp and from_bp.fragments and to_bp.fragments:
                merged_edges.append(
                    (from_bp.fragments[-1].fragment_id,
                     to_bp.fragments[0].fragment_id)
                )

        # Build assignment info for task_graph_builder
        # Construct a dummy CandidateRanking for RoleAssignment (required field)
        _dummy_fit = RequirementFitBreakdown(
            score=1.0,
            matched={},
            missing={},
            partial_matches={},
        )

        for domain, dispatch in sansheng_result.domain_dispatches.items():
            for fa in dispatch.assignments:
                # Find matching AgentProfile
                matching_profile = None
                for candidate in orchestrator._candidates:
                    if candidate.agent_id == fa.agent_id:
                        matching_profile = candidate
                        break

                if matching_profile:
                    dummy_ranking = CandidateRanking(
                        profile=matching_profile,
                        s_base=1.0,
                        requirement_fit=_dummy_fit,
                        combined_score=1.0,
                        cold_start_slot_reserved=False,
                    )
                    if fa.fragment_id not in merged_team_selections:
                        merged_team_selections[fa.fragment_id] = TeamSelection(
                            requirement_id=fa.fragment_id,
                            assignments=[],
                        )
                    merged_team_selections[fa.fragment_id].assignments.append(
                        RoleAssignment(
                            agent=matching_profile,
                            role=fa.role,
                            ranking=dummy_ranking,
                        )
                    )
                else:
                    logger.warning(
                        "[build_task_graph] Agent %s from sansheng dispatch not found in candidates",
                        fa.agent_id,
                    )

        unassigned = set(merged_requirements.keys()) - set(merged_team_selections.keys())
        if unassigned:
            logger.warning(
                "[build_task_graph] %d fragments have no matching agent in pool: %s",
                len(unassigned),
                unassigned,
            )

        logger.info(
            "[build_task_graph] Sansheng produced %d fragments across %d domains, %d cross-domain edges",
            len(merged_requirements),
            len(sansheng_result.domain_blueprints),
            len(sansheng_result.cross_domain_edges),
        )

        try:
            from observability.pubsub import publish_event
            publish_event(
                tenant_id=str(project.tenant_id),
                event_type="sansheng_plan",
                data={
                    "message": f"Sansheng plan: {len(merged_requirements)} fragments, "
                               f"{len(sansheng_result.domain_blueprints)} domains",
                    "domains": list(sansheng_result.domain_blueprints.keys()),
                    "fragments": len(merged_requirements),
                    "cross_domain_edges": len(sansheng_result.cross_domain_edges),
                },
                project_id=str(project.id),
            )
        except Exception:
            pass

        # Remove edges that create cycles (LLM-generated deps can have loops)
        valid_nodes = set(merged_requirements.keys())
        clean_edges = []
        from collections import defaultdict, deque
        _adj: dict[str, set[str]] = defaultdict(set)
        for from_id, to_id in merged_edges:
            if from_id not in valid_nodes or to_id not in valid_nodes:
                continue
            if from_id == to_id:
                continue
            # Check if adding this edge creates a cycle (to_id can already reach from_id)
            # BFS from to_id in current graph
            visited = set()
            queue = deque([to_id])
            creates_cycle = False
            while queue:
                node = queue.popleft()
                if node == from_id:
                    creates_cycle = True
                    break
                if node in visited:
                    continue
                visited.add(node)
                queue.extend(_adj[node])
            if not creates_cycle:
                _adj[from_id].add(to_id)
                clean_edges.append((from_id, to_id))
            else:
                logger.warning(
                    "[build_task_graph] Dropped cyclic edge: %s → %s",
                    from_id, to_id,
                )
        merged_edges = clean_edges

        # rankings is empty — sansheng path uses team_selections for all assignments
        graph = task_graph_builder.build(
            requirements=merged_requirements,
            rankings={},
            edges=merged_edges,
            team_selections=merged_team_selections,
        )

        # Build a plan-compatible object for serialization at the end of this function
        class _SanshengPlan:
            requirement_map = merged_requirements
            rankings = {}
            team_selections = merged_team_selections
            edges = merged_edges
        plan = _SanshengPlan()

    else:
        try:
            plan = orchestrator.plan_strategy(
                intent=intent,
                acceptance=acceptance,
            )
            logger.info(
                f"[build_task_graph_from_requirement] AA plan: "
                f"rankings={len(plan.rankings)}, team_selections={len(plan.team_selections)}"
            )
        except Exception as e:
            logger.warning(
                f"[build_task_graph_from_requirement] AA plan_strategy failed: {e}, "
                f"falling back to direct assignment"
            )
            try:
                from observability.pubsub import publish_event
                publish_event(
                    tenant_id=str(project.tenant_id),
                    event_type="aa_fallback",
                    data={
                        "message": (
                            f"AA plan_strategy failed, falling back to direct assignment: {e}"
                        ),
                        "level": "warning",
                        "source": "build_task_graph_from_requirement",
                        "project_name": project.name,
                    },
                    project_id=str(project.id),
                )
            except Exception:
                pass
            plan = TaskGraphAdapter.assign_requirements_to_team_members(
                project=project,
                intent=intent,
                acceptance=acceptance,
            )

        # 构建 TaskGraph（优先使用数据库中的依赖关系，否则使用 plan 中 LLM 分析的依赖）
        db_edges = TaskGraphAdapter.build_dependency_edges(project)
        edges = db_edges or plan.edges
        try:
            from observability.pubsub import publish_event
            publish_event(
                tenant_id=str(project.tenant_id),
                event_type="dependency_analysis",
                data={
                    "message": (
                        f"Dependency edges resolved: db={len(db_edges)}, "
                        f"plan={len(plan.edges)}, final={len(edges)}"
                    ),
                    "source": "build_task_graph_from_requirement",
                    "db_edges": len(db_edges),
                    "plan_edges": len(plan.edges),
                    "final_edges": len(edges),
                    "edges": [{"from": e[0], "to": e[1]} for e in edges],
                },
                project_id=str(project.id),
            )
        except Exception:
            pass
        graph = task_graph_builder.build(
            requirements=plan.requirement_map,
            rankings=plan.rankings,
            edges=edges,
            team_selections=plan.team_selections,
        )

    # 序列化为可存储的状态
    # 构建 TeamMember agent_no → display_name 映射
    team_member_name_map = {}
    try:
        from api.models import TeamMember
        for tm in TeamMember.objects.filter(project=project).select_related('agent'):
            if tm.agent and tm.agent.agent_no:
                team_member_name_map[tm.agent.agent_no] = tm.agent.name
    except Exception:
        pass  # 映射失败不影响执行

    nodes_data = []
    node_dependencies = {}
    for node in graph.nodes():
        # TaskNode 属性: node_id, assigned_agent_id (property), requirement, status, metadata
        # 从 metadata 中获取 agent_name（友好名称）
        raw_agent_id = node.assigned_agent_id or ''
        agent_name = (
            (node.metadata.get('agent_name') if node.metadata else None)
            or raw_agent_id
            or ''
        )

        # 通过 TeamMember 解析前端显示名称和稳定 agent_no
        matched_agent_no = None  # 稳定的 TeamMember agent_no（用于前端事件匹配）
        if team_member_name_map and raw_agent_id:
            matched = False
            # 1) 精确匹配 assigned_agent_id == tm_agent_no
            for tm_agent_no, tm_name in team_member_name_map.items():
                if (raw_agent_id == tm_agent_no
                        or raw_agent_id in tm_agent_no):
                    agent_name = tm_name
                    matched_agent_no = tm_agent_no
                    matched = True
                    break
            # 2) 检查 team_roles 元数据中是否包含 TeamMember 的 agent_no
            #    team_roles 格式: "role1:agent_id1, role2:agent_id2, ..."
            #    多个匹配时，选 team_roles 中位置最靠前的（与主 agent 角色最相关）
            if not matched and node.metadata:
                team_roles_str = node.metadata.get('team_roles', '')
                if team_roles_str:
                    best_pos = len(team_roles_str)
                    best_name = None
                    best_no = None
                    for tm_agent_no, tm_name in team_member_name_map.items():
                        pos = team_roles_str.find(tm_agent_no)
                        if 0 <= pos < best_pos:
                            best_pos = pos
                            best_name = tm_name
                            best_no = tm_agent_no
                    if best_name:
                        agent_name = best_name
                        matched_agent_no = best_no
                        matched = True
            # 3) 前缀匹配: metaso-3QUcPbgi → metaso_17d12a5d
            #    runtime ID 格式: {type}-{random}, agent_no 格式: {type}_{hash}
            if not matched:
                prefix = raw_agent_id.split('-')[0].split('_')[0]
                for tm_agent_no, tm_name in team_member_name_map.items():
                    tm_prefix = tm_agent_no.split('_')[0]
                    if prefix and prefix == tm_prefix:
                        agent_name = tm_name
                        matched_agent_no = tm_agent_no
                        matched = True
                        break

        # 最终 fallback：如果 agent_name 仍为空，从 metadata 中提取角色
        if not agent_name and node.metadata:
            agent_name = (
                node.metadata.get('role')
                or node.metadata.get('agent_role')
                or node.node_id
            )
        if not agent_name:
            agent_name = node.node_id
        node_data = {
            'node_id': node.node_id,
            'agent_id': node.assigned_agent_id,  # 使用 property 获取主 agent
            'agent_no': matched_agent_no or node.assigned_agent_id,  # 稳定的 agent_no（前端匹配用）
            'agent_name': agent_name,  # 友好名称（显示用）
            'agent_ids': node.assigned_agent_ids,  # 保留完整的 agent 列表（协作任务用）
            'requirement': node.requirement.to_dict() if node.requirement else None,
            'status': node.status.value if hasattr(node.status, 'value') else str(node.status),
            'metadata': node.metadata if node.metadata else {},
        }
        nodes_data.append(node_data)
        # 收集依赖关系（来源: TaskNode.dependencies set）
        node_dependencies[node.node_id] = sorted(node.dependencies)

    try:
        from observability.pubsub import publish_event
        publish_event(
            tenant_id=str(project.tenant_id),
            event_type="task_graph_built",
            data={
                "message": (
                    f"TaskGraph built: {len(nodes_data)} nodes, "
                    f"dependencies: {node_dependencies}"
                ),
                "source": "build_task_graph_from_requirement",
                "node_count": len(nodes_data),
                "node_dependencies": node_dependencies,
                "nodes": [
                    {"id": n["node_id"], "agent": n["agent_name"]}
                    for n in nodes_data
                ],
            },
            project_id=str(project.id),
        )
    except Exception:
        pass

    topological_order = list(graph.nodes())  # 已按拓扑排序

    # 序列化 plan 数据（复杂对象需要转换为可 JSON 序列化的格式）
    def serialize_object(obj):
        """将复杂对象序列化为可 JSON 存储的格式."""
        if obj is None:
            return None
        if isinstance(obj, (str, int, float, bool)):
            return obj
        if isinstance(obj, (list, tuple)):
            return [serialize_object(item) for item in obj]
        if isinstance(obj, dict):
            return {k: serialize_object(v) for k, v in obj.items()}
        if isinstance(obj, set):
            return list(obj)
        if hasattr(obj, '__dict__'):
            result = {}
            for k, v in obj.__dict__.items():
                if not k.startswith('_'):  # 跳过私有属性
                    result[k] = serialize_object(v)
            return result
        # 其他类型转为字符串
        return str(obj)

    # 查询约束条件（constraint/preference），存入 state 供 Agent prompt 注入
    constraints = []
    if project.main_conversation:
        constraint_reqs = project.main_conversation.requirements.filter(
            type__in=['constraint', 'preference']
        )
        constraints = [r.content for r in constraint_reqs]
        if constraints:
            logger.info(
                f"[build_task_graph_from_requirement] Collected "
                f"{len(constraints)} constraints for agent prompt injection"
            )

    # LLM 推断技术栈约束（如"网页"→ 必须用 Web 技术）
    tech_constraints = _infer_tech_constraints(requirement)
    if tech_constraints:
        constraints.extend(tech_constraints)
        logger.info(
            f"[build_task_graph_from_requirement] Added {len(tech_constraints)} "
            f"inferred tech constraints, total constraints: {len(constraints)}"
        )

    # 多节点时：插入 scaffold 节点，先搭建项目骨架再并行开发
    if len(nodes_data) > 1:
        scaffold_node = _build_scaffold_node(nodes_data, requirement)
        nodes_data.insert(0, scaffold_node)

        # 让所有其他节点依赖 scaffold
        for nid in list(node_dependencies.keys()):
            deps = node_dependencies[nid]
            if 'scaffold' not in deps:
                node_dependencies[nid] = ['scaffold'] + deps
        node_dependencies['scaffold'] = []

        logger.info(
            f"[build_task_graph_from_requirement] Scaffold node inserted, "
            f"all {len(nodes_data) - 1} nodes now depend on scaffold"
        )

    topo_order = [n.node_id for n in topological_order]
    # 如果插入了 scaffold，将其放在拓扑排序最前面
    if 'scaffold' in node_dependencies and 'scaffold' not in topo_order:
        topo_order.insert(0, 'scaffold')

    return {
        'nodes': nodes_data,
        'topological_order': topo_order,
        'completed_nodes': [],
        'code_complete_nodes': [],
        'merge_queue': {},
        'node_dependencies': node_dependencies,
        'constraints': constraints,
        'plan': serialize_object({
            'requirement_map': plan.requirement_map,
            'rankings': plan.rankings,
            'team_selections': plan.team_selections,
        })
    }



def get_node_agent_id(task_graph_state: dict, node_id: str) -> str | None:
    """从 TaskGraph 状态中获取节点对应的 Agent ID。

    Args:
        task_graph_state: TaskGraph 状态字典
        node_id: 节点 ID

    Returns:
        Agent ID，如果未找到返回 None
    """
    for node in task_graph_state.get('nodes', []):
        if node['node_id'] == node_id:
            return node['agent_id']
    return None


def get_node_agent_name(task_graph_state: dict, node_id: str) -> str | None:
    """从 TaskGraph 状态中获取节点对应的 Agent 友好名称。

    Args:
        task_graph_state: TaskGraph 状态字典
        node_id: 节点 ID

    Returns:
        Agent 友好名称，如果未找到返回 None
    """
    for node in task_graph_state.get('nodes', []):
        if node['node_id'] == node_id:
            # 优先返回 agent_name，如果没有则返回 agent_id
            return node.get('agent_name') or node.get('agent_id')
    return None


def get_node_agent_no(task_graph_state: dict, node_id: str) -> str | None:
    """从 TaskGraph 状态中获取节点对应的稳定 agent_no。

    agent_no 是 TeamMember 在数据库中的 Agent.agent_no，
    与前端 team member tabs 的 agentNo 对应，用于事件匹配。

    Args:
        task_graph_state: TaskGraph 状态字典
        node_id: 节点 ID

    Returns:
        稳定的 agent_no，如果未找到返回 None
    """
    for node in task_graph_state.get('nodes', []):
        if node['node_id'] == node_id:
            return node.get('agent_no') or node.get('agent_id')
    return None


def get_node_requirement(task_graph_state: dict, node_id: str) -> str | None:
    """从 TaskGraph 状态中获取节点的 requirement 文本.

    Args:
        task_graph_state: TaskGraph 状态字典
        node_id: 节点 ID

    Returns:
        Requirement 文本，如果未找到返回 None
    """
    for node in task_graph_state.get('nodes', []):
        if node['node_id'] == node_id:
            return node.get('requirement')
    return None
