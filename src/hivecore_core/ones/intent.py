# -*- coding: utf-8 -*-
"""Intent recognition + strategy planning (Section II.3)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Iterable, TYPE_CHECKING

from ..aa import (
    AAScoringConfig,
    AgentProfile,
    AssistantAgentSelector,
    CandidateRanking,
    Requirement,
    RoleRequirement,  # Alias for backward compatibility
    SelectionDecision,
    TeamSelector,
    TeamSelection,
    CollaborationMode,
)
def _lazy_spawn_metaso_agent(requirement, utterance):
    """Lazy wrapper to avoid importing agent/ at module load time."""
    try:
        from agentscope.agent import spawn_metaso_agent
        return spawn_metaso_agent(requirement, utterance)
    except (ImportError, ModuleNotFoundError):
        return None
from ._system import SystemRegistry, UserProfile
from .._logging import logger

if TYPE_CHECKING:
    from .sandbox_orchestrator import SandboxDecision


@dataclass
class IntentRequest:
    """User intent with capability requirements."""

    user_id: str
    utterance: str
    project_id: str | None = None
    notes: str | None = None
    artifact_type: str | None = None
    requirements: dict[str, Requirement] = field(default_factory=dict)
    sandbox_decision: "SandboxDecision | None" = None


@dataclass
class AcceptanceCriteria:
    """Machine interpretable SLA definition."""

    description: str
    metrics: dict[str, float]
    sla_version: str = "v1"


@dataclass
class StrategyPlan:
    """Strategy plan with agent assignments.

    Supports both single-agent (backward compatible) and multi-agent team assignments.
    When team_selections is populated, TaskGraphBuilder uses team composition for
    collaborative task execution.

    Attributes:
        requirement_map: Map of node_id to Requirement.
        rankings: Map of node_id to CandidateRanking (primary agent, backward compatible).
        decision: Map of node_id to SelectionDecision.
        acceptance: Acceptance criteria for the plan.
        team_selections: Map of node_id to TeamSelection (multi-agent teams).
        sandbox_decision: Optional sandbox configuration.
        created_at: Timestamp when plan was created.
    """

    requirement_map: dict[str, Requirement]
    rankings: dict[str, CandidateRanking]
    decision: dict[str, SelectionDecision]
    acceptance: AcceptanceCriteria
    team_selections: dict[str, TeamSelection] = field(default_factory=dict)
    edges: list[tuple[str, str]] = field(default_factory=list)
    sandbox_decision: "SandboxDecision | None" = None
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class AssistantOrchestrator:
    """AA facade bridging user intent, candidate pools, and acceptance.

    Supports both single-agent (backward compatible) and multi-agent team selection.
    When enable_multi_agent is True, uses TeamSelector for role-based team composition.

    Attributes:
        registry: System registry for user/agent management.
        selector: Single-agent selector (backward compatible).
        team_selector: Multi-agent team selector.
        enable_multi_agent: Whether to enable multi-agent team selection.
    """

    def __init__(
        self,
        *,
        system_registry: SystemRegistry,
        scoring_config: AAScoringConfig | None = None,
        spawn_factory: Callable[[Requirement, str], tuple[AgentProfile, object]]
        | None = None,
        enable_multi_agent: bool = True,
        model_config_name: str | None = None,
    ) -> None:
        """Initialize the orchestrator.

        Args:
            system_registry: System registry for user/agent management.
            scoring_config: Scoring configuration for agent selection.
            spawn_factory: Factory for spawning new agents.
            enable_multi_agent: Whether to enable multi-agent team selection.
            model_config_name: Model config name for LLM team analysis.
                If None, falls back to single-agent selection.
        """
        self.registry = system_registry
        self.selector = AssistantAgentSelector(config=scoring_config)
        self.team_selector = TeamSelector(
            config=scoring_config,
            enable_multi_agent=enable_multi_agent,
            model_config_name=model_config_name,
        )
        self.enable_multi_agent = enable_multi_agent
        self._candidates: list[AgentProfile] = []
        self._runtime_agents: dict[str, object] = {}
        self.spawn_factory = spawn_factory or (
            lambda requirement, utterance: _lazy_spawn_metaso_agent(requirement, utterance)
        )
        self.workspace_dir: str | None = None  # 工作目录，用于动态生成的 agent

    def register_candidates(self, candidates: Iterable[AgentProfile]) -> None:
        """Register agent candidates to the pool."""
        for candidate in candidates:
            if candidate.agent_id not in {c.agent_id for c in self._candidates}:
                self._candidates.append(candidate)

    def load_from_registry(self, registry_path: str | None = None) -> int:
        """Load previously registered agents from the registry.

        This should be called on startup to restore agents created in
        previous sessions. The agents are loaded from their manifest files
        and added to the candidate pool.

        Args:
            registry_path: Optional path to registry.json. If None, uses default.

        Returns:
            Number of agents loaded.
        """
        try:
            from ..aa._agent_registry import (
                get_global_registry,
                load_all_agent_profiles,
            )

            registry = get_global_registry(registry_path)
            profiles = load_all_agent_profiles(registry)

            for profile in profiles:
                self.register_candidates([profile])

            logger.info(
                "[Orchestrator] Loaded %d agents from registry",
                len(profiles),
            )
            return len(profiles)

        except Exception as e:
            logger.warning("[Orchestrator] Failed to load from registry: %s", e)
            return 0

    def _select(
        self,
        requirement: Requirement,
        utterance: str,
    ) -> SelectionDecision:
        """Select best agent based on capabilities matching."""
        def _run_select() -> SelectionDecision:
            return self.selector.select(
                requirement=requirement,
                candidates=self._candidates,
            )

        decision = _run_select()
        if decision.selected is None:
            spawned = self._spawn_agent(requirement, utterance)
            if spawned is not None:
                # Directly use the spawned agent instead of re-running selection
                # because the spawned agent's capabilities are derived from
                # the requirement, ensuring a perfect match
                from ..aa import CandidateRanking, RequirementFitBreakdown
                perfect_fit = RequirementFitBreakdown(
                    score=1.0,
                    matched={},
                    missing={},
                    partial_matches={},
                    rationales=["Spawned agent with matching capabilities"],
                )
                spawned_ranking = CandidateRanking(
                    profile=spawned,
                    s_base=0.5,  # Default score for spawned agent
                    requirement_fit=perfect_fit,
                    combined_score=1.0,
                    cold_start_slot_reserved=True,
                    risk_notes=["Dynamically spawned agent"],
                )
                from ..aa import SelectionDecision, SelectionRound
                decision = SelectionDecision(
                    selected=spawned_ranking,
                    ranked_candidates=[spawned_ranking],
                    decision_source="spawn",
                    batch_index=0,
                    audit_round=SelectionRound(
                        batch_index=0,
                        requirement=requirement,
                        candidates=[spawned_ranking],
                        decision_source="spawn",
                        selected_agent_id=spawned.agent_id,
                    ),
                )
        return decision

    def _spawn_agent(
        self,
        requirement: Requirement,
        utterance: str,
    ) -> AgentProfile | None:
        """Spawn a new agent when no suitable candidate exists."""
        if self.spawn_factory is None:
            return None
        profile, agent_instance = self.spawn_factory(requirement, utterance)
        if profile.agent_id in self._runtime_agents:
            return profile
        self._runtime_agents[profile.agent_id] = agent_instance
        self.register_candidates([profile])
        return profile

    def _spawn_agent_with_spec(
        self,
        requirement: Requirement,
        utterance: str,
        agent_spec: Any,
    ) -> AgentProfile | None:
        """Spawn a new agent using LLM-generated spec.

        Args:
            requirement: The requirement for the agent.
            utterance: User utterance for context.
            agent_spec: AgentSpec from LLM analysis with agent identity.

        Returns:
            AgentProfile of spawned agent, or None if spawn failed.
        """
        # Debug: Log entry to this method
        logger.warning(
            f"[Intent] _spawn_agent_with_spec ENTRY: agent_id={getattr(agent_spec, 'agent_id', 'N/A')}, "
            f"spawn_factory={self.spawn_factory is not None}"
        )

        if self.spawn_factory is None:
            logger.warning("[Intent] spawn_factory is None, returning None")
            return None

        # Call spawn_factory with agent_spec passed via requirement metadata
        # The spawn_factory should check for agent_spec in requirement
        try:
            from ..ones._modular_agent import spawn_modular_agent

            # Get LLM and MCP clients from existing runtime agents if available
            llm = None
            mcp_clients = None
            for agent in self._runtime_agents.values():
                if hasattr(agent, "llm") and agent.llm:
                    llm = agent.llm
                if hasattr(agent, "_mcp_clients") and agent._mcp_clients:
                    mcp_clients = agent._mcp_clients
                if llm and mcp_clients:
                    break

            # Fallback: get LLM from team_selector if not found in runtime agents
            # This is critical because load_from_registry only loads profiles,
            # not agent instances, so _runtime_agents may be empty initially
            if llm is None and hasattr(self, "team_selector"):
                llm = getattr(self.team_selector, "_model", None)

            # Get persist directory from workspace if available
            # Use local_mirror_dir (host path) instead of base_workspace_dir (container path)
            persist_dir = None
            if hasattr(self, "_workspace") and self._workspace:
                from pathlib import Path
                # Prefer local_mirror_dir (host path) over base_workspace_dir (container path)
                ws_dir = getattr(self._workspace, "local_mirror_dir", None)
                if not ws_dir:
                    ws_dir = getattr(self._workspace, "base_workspace_dir", None)
                if ws_dir:
                    # If ws_dir looks like a container path (starts with /workspace),
                    # fall back to deliverables/agents
                    ws_path = Path(ws_dir)
                    if str(ws_path).startswith("/workspace"):
                        persist_dir = "deliverables/agents"
                    else:
                        persist_dir = str(ws_path.parent / "agents")

            profile, agent_instance = spawn_modular_agent(
                requirement=requirement,
                utterance=utterance,
                llm=llm,
                mcp_clients=mcp_clients,
                with_file_tools=True,
                agent_spec=agent_spec,
                persist_to=persist_dir,
                workspace_dir=self.workspace_dir,  # 传递 workspace_dir
            )

            # Debug: Log agent type and workspace_dir
            logger.warning(
                f"[Intent] SPAWNED_AGENT: agent_id={profile.agent_id}, "
                f"type={type(agent_instance).__name__}, "
                f"has_workspace_dir={hasattr(agent_instance, 'workspace_dir')}, "
                f"workspace_dir={getattr(agent_instance, 'workspace_dir', 'N/A')}"
            )

            if profile.agent_id in self._runtime_agents:
                return profile

            self._runtime_agents[profile.agent_id] = agent_instance
            self.register_candidates([profile])

            # 旁路双写到 SkillRegistry（feature flag 不需要—— ephemeral 数据
            # 写在独立 JSON 文件里，不影响任何运行时路径）。
            try:
                project_id = getattr(self, "_project_id", "") or ""
                _composer_dual_write_spawn(spec=agent_spec, project_id=project_id)
            except Exception:
                pass

            return profile

        except Exception as e:
            logger.warning("Failed to spawn agent with spec: %s", e)
            return None

    def plan_strategy(
        self,
        intent: IntentRequest,
        acceptance: AcceptanceCriteria,
    ) -> StrategyPlan:
        """Create a strategy plan by selecting agents for each requirement.

        When enable_multi_agent is True, uses TeamSelector with LLM analysis
        to dynamically decide team composition for each requirement.

        Args:
            intent: The user intent with requirements.
            acceptance: Acceptance criteria for the plan.

        Returns:
            StrategyPlan with agent assignments and team selections.
        """
        rankings: dict[str, CandidateRanking] = {}
        decisions: dict[str, SelectionDecision] = {}
        team_selections: dict[str, TeamSelection] = {}

        for node_id, requirement in intent.requirements.items():
            # Single-agent selection (backward compatible)
            decision = self._select(requirement, intent.utterance)
            decisions[node_id] = decision
            if decision.selected:
                rankings[node_id] = decision.selected

            # v121-followup: when _select fell back to spawn_factory
            # (e.g. simple project where every candidate has fit<0.10),
            # the spawn_factory has already produced the routing decision
            # — using keyword classification on the requirement vs the
            # team's templates. Re-running team_selector.select_team
            # at this point would *override* that decision because its
            # _select_single_best_agent fallback (no LLM model wired)
            # just picks the highest-fit existing candidate, which is
            # usually the frontend agent for simple CRUD projects
            # (round on project 491 hit this: 57/59 reqs were spawn-
            # routed to backend agent but team_selector overrode every
            # one to frontend, leaving backend without git clone or
            # board tasks).  Build the team_selection directly from
            # the spawn output so the routing survives downstream.
            if (
                decision.selected
                and decision.decision_source == "spawn"
                and self._candidates
            ):
                from ..aa import (
                    RoleAssignment as _RA,
                )
                team_selection = TeamSelection(
                    requirement_id=node_id,
                    assignments=[_RA(
                        role=decision.selected.profile.name or "spawned",
                        agent=decision.selected.profile,
                        ranking=decision.selected,
                        is_required=True,
                    )],
                    collaboration_mode=CollaborationMode.SINGLE,
                )
                team_selections[node_id] = team_selection
                continue

            # Multi-agent team selection (LLM-driven)
            if self.enable_multi_agent and self._candidates:
                team_selection = self.team_selector.select_team(
                    requirement_id=node_id,
                    requirement=requirement,
                    candidates=self._candidates,
                )

                # Spawn new agents from LLM-generated specs
                analysis = team_selection.llm_analysis
                if analysis and analysis.new_agent_specs and self.spawn_factory:
                    logger.warning(
                        f"[Intent] Spawning agents: new_agent_specs={len(analysis.new_agent_specs)}, "
                        f"spawn_factory={self.spawn_factory is not None}"
                    )
                    for agent_spec in analysis.new_agent_specs:
                        if not agent_spec.agent_id:
                            continue
                        # Check if agent already exists
                        if agent_spec.agent_id in self._runtime_agents:
                            logger.warning(
                                f"[Intent] Agent {agent_spec.agent_id} already in runtime_agents, skipping"
                            )
                            continue
                        # Spawn new agent with LLM-generated spec
                        logger.warning(
                            f"[Intent] Calling _spawn_agent_with_spec for {agent_spec.agent_id}"
                        )
                        spawned = self._spawn_agent_with_spec(
                            requirement, intent.utterance, agent_spec
                        )
                        logger.warning(
                            f"[Intent] _spawn_agent_with_spec returned: spawned={spawned is not None}, "
                            f"agent_id={getattr(spawned, 'agent_id', 'N/A') if spawned else 'N/A'}"
                        )
                        if spawned:
                            logger.info(
                                "[Orchestrator] Spawned new agent from LLM spec: %s (%s)",
                                agent_spec.name,
                                agent_spec.agent_id,
                            )
                            # Re-run team selection with new agent
                            team_selection = self.team_selector.select_team(
                                requirement_id=node_id,
                                requirement=requirement,
                                candidates=self._candidates,
                            )

                if team_selection.assignments:
                    team_selections[node_id] = team_selection
                    # Log team selection result
                    if analysis:
                        logger.info(
                            "[Orchestrator] Team for %s: complexity=%s, %d agents (%s) - %s",
                            node_id,
                            analysis.complexity,
                            len(team_selection.assignments),
                            ", ".join(
                                f"{a.role}:{a.agent.agent_id}"
                                for a in team_selection.assignments
                            ),
                            analysis.reasoning[:100] if analysis.reasoning else "",
                        )

        # Analyze dependencies between requirements
        edges = self._analyze_dependencies(intent.requirements, intent.utterance)

        return StrategyPlan(
            requirement_map=intent.requirements,
            rankings=rankings,
            decision=decisions,
            acceptance=acceptance,
            team_selections=team_selections,
            edges=edges,
            sandbox_decision=intent.sandbox_decision,
        )

    def _analyze_dependencies(
        self,
        requirements: dict[str, Requirement],
        utterance: str,
    ) -> list[tuple[str, str]]:
        """Analyze dependencies between requirements using LLM.

        Uses the team selector's LLM to determine execution order
        based on semantic relationships between requirements.

        Args:
            requirements (`dict[str, Requirement]`):
                Map of requirement IDs to Requirement objects.
            utterance (`str`):
                Original user utterance for context.

        Returns:
            `list[tuple[str, str]]`:
                Dependency edges as (from_id, to_id) tuples,
                meaning from_id must complete before to_id.
        """
        if len(requirements) < 2:
            return []

        try:
            model = self.team_selector._get_model()
            if model is None:
                logger.info(
                    "[Orchestrator] No LLM available, falling back to heuristic dependencies"
                )
                return self._heuristic_dependencies(requirements)

            # Build requirement descriptions for LLM
            req_descriptions = []
            for req_id, req in requirements.items():
                desc_parts = [f"ID: {req_id}"]
                if req.notes:
                    desc_parts.append(f"描述: {req.notes}")
                if req.tags:
                    desc_parts.append(f"标签: {', '.join(req.tags)}")
                if req.domains:
                    desc_parts.append(f"领域: {', '.join(req.domains)}")
                req_descriptions.append(" | ".join(desc_parts))

            req_list = "\n".join(req_descriptions)
            req_ids = list(requirements.keys())

            messages = [
                {
                    "role": "system",
                    "content": (
                        "你是一个需求依赖分析专家。分析需求之间的执行依赖关系。\n"
                        "规则：\n"
                        "1. 系统架构/技术方案设计应先于具体实现\n"
                        "2. 核心逻辑/基础功能应先于 UI 界面/展示层\n"
                        "3. 后端/API/数据层应先于前端/UI 类需求\n"
                        "4. 注意区分：UI设计/界面布局 属于前端实现，不是架构设计\n"
                        "5. 只添加必要的依赖，避免过度约束\n"
                        "6. 不能产生循环依赖\n"
                        "返回 JSON 格式：{\"edges\": [{\"from\": \"req-id-1\", \"to\": \"req-id-2\", \"reason\": \"...\"}]}\n"
                        "其中 from 必须在 to 之前执行。如果没有依赖关系，返回空数组。"
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        f"用户需求: {utterance}\n\n"
                        f"需求列表:\n{req_list}\n\n"
                        f"有效ID列表: {req_ids}\n\n"
                        "请分析这些需求之间的执行依赖关系。"
                    ),
                },
            ]

            # 来源: _team_selector.py:510-559
            response = self.team_selector._call_model(messages)

            # Parse response
            import json as _json
            content = response.text if hasattr(response, "text") else str(response)

            # Extract JSON from response (handle markdown code blocks)
            json_match = None
            if "```" in content:
                import re
                json_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", content, re.DOTALL)
            if json_match:
                content = json_match.group(1)
            else:
                # Try to find raw JSON
                start = content.find("{")
                end = content.rfind("}") + 1
                if start >= 0 and end > start:
                    content = content[start:end]

            parsed = _json.loads(content)
            raw_edges = parsed.get("edges", [])

            # Validate edges
            valid_ids = set(requirements.keys())
            edges: list[tuple[str, str]] = []
            for edge in raw_edges:
                from_id = edge.get("from", "")
                to_id = edge.get("to", "")
                if from_id in valid_ids and to_id in valid_ids and from_id != to_id:
                    edges.append((from_id, to_id))

            # Check for cycles using a temporary TaskGraph
            if edges:
                from .task_graph import TaskGraph, TaskNode
                temp_graph = TaskGraph()
                for req_id, req in requirements.items():
                    temp_graph.add_node(TaskNode(node_id=req_id, requirement=req))
                for from_id, to_id in edges:
                    temp_graph.add_dependency(to_id, from_id)
                try:
                    temp_graph.topological_order()
                except ValueError:
                    logger.warning(
                        "[Orchestrator] LLM dependency graph has cycles, "
                        "falling back to heuristic"
                    )
                    return self._heuristic_dependencies(requirements)

            logger.info(
                "[Orchestrator] LLM dependency analysis: %d edges", len(edges)
            )
            return edges

        except Exception as e:
            logger.warning(
                "[Orchestrator] LLM dependency analysis failed: %s, "
                "falling back to heuristic",
                e,
            )
            return self._heuristic_dependencies(requirements)

    def _heuristic_dependencies(
        self,
        requirements: dict[str, Requirement],
    ) -> list[tuple[str, str]]:
        """Determine dependencies using keyword-based heuristics.

        Fallback method when LLM is unavailable. Classifies requirements
        by category and creates ordering edges.

        Args:
            requirements (`dict[str, Requirement]`):
                Map of requirement IDs to Requirement objects.

        Returns:
            `list[tuple[str, str]]`:
                Dependency edges as (from_id, to_id) tuples.
        """
        if len(requirements) < 2:
            return []

        # Keyword sets for classification
        design_keywords = {
            "设计", "架构", "design", "architecture", "planning",
            "规划", "方案", "strategy", "blueprint", "ux", "ui设计",
        }
        backend_keywords = {
            "后端", "api", "backend", "server", "database", "数据库",
            "接口", "服务端", "service", "endpoint",
        }
        frontend_keywords = {
            "前端", "frontend", "ui", "界面", "页面", "组件",
            "component", "view", "page", "webapp", "交互",
        }
        core_keywords = {
            "核心", "core", "基础", "foundation", "base", "common",
            "公共", "底层", "infrastructure", "lib", "工具",
        }
        integration_keywords = {
            "集成", "integration", "测试", "test", "qa", "部署",
            "deploy", "ci", "cd", "联调",
        }

        def _classify(req: Requirement) -> str:
            """Classify a requirement into a priority tier.

            Frontend/UI is checked before design to avoid misclassifying
            UI design (e.g. "界面布局" tagged with 'design'+'frontend')
            as architectural design.
            """
            text_parts = []
            if req.notes:
                text_parts.append(req.notes.lower())
            if req.tags:
                text_parts.extend(t.lower() for t in req.tags)
            if req.domains:
                text_parts.extend(d.lower() for d in req.domains)
            text = " ".join(text_parts)

            has_frontend = any(kw in text for kw in frontend_keywords)
            has_design = any(kw in text for kw in design_keywords)

            # If both frontend and design indicators exist, it's UI work
            # (not architectural design), so classify as frontend.
            if has_frontend:
                return "frontend"
            if has_design:
                return "design"
            if any(kw in text for kw in core_keywords):
                return "core"
            if any(kw in text for kw in backend_keywords):
                return "backend"
            if any(kw in text for kw in integration_keywords):
                return "integration"
            return "other"

        # Classify all requirements
        classified: dict[str, list[str]] = {
            "design": [],
            "core": [],
            "backend": [],
            "frontend": [],
            "integration": [],
            "other": [],
        }
        for req_id, req in requirements.items():
            category = _classify(req)
            classified[category].append(req_id)

        # Priority order: design -> core -> backend -> frontend -> integration
        priority_order = ["design", "core", "backend", "frontend", "integration"]

        edges: list[tuple[str, str]] = []
        for i in range(len(priority_order) - 1):
            higher_tier = classified[priority_order[i]]
            for j in range(i + 1, len(priority_order)):
                lower_tier = classified[priority_order[j]]
                for from_id in higher_tier:
                    for to_id in lower_tier:
                        edges.append((from_id, to_id))

        logger.info(
            "[Orchestrator] Heuristic dependency analysis: %d edges",
            len(edges),
        )
        return edges

    def route_user(self, profile: UserProfile) -> None:
        """Route user to an AA instance."""
        if not self.registry.aa_binding(profile.user_id):
            aa_id = f"aa-{profile.user_id}"
            self.registry.register_user(profile, aa_id)

    def set_team_selector_model(self, model: object) -> None:
        """Set the LLM model for team selector analysis.

        Args:
            model (`object`):
                The LLM model instance for team analysis.
        """
        self.team_selector._model = model


# ---------------------------------------------------------------------------
# Phase-2 helper: 旁路双写（module-level，不属于任何 class）
# ---------------------------------------------------------------------------

def _composer_dual_write_spawn(
    *,
    spec: "Any",
    project_id: str,
    registry: "Any | None" = None,
) -> None:
    """阶段 2 旁路双写：把 LLM-spawn 的 AgentSpec 拆为 ephemeral skill 写入
    SkillRegistry。主路径完全不受影响（任何异常被吞掉）。

    Args:
        spec (`Any`):
            LLM-spawn 产出的 AgentSpec 对象（有 agent_id/name/system_prompt/
            domains/tags 属性）。传 None 时静默返回。
        project_id (`str`):
            当前项目 ID，写入 SkillEntry.project_id。
        registry (`Any | None`, optional):
            显式传入 SkillRegistry 实例（主要用于测试）。
            为 None 时从 Django settings.HIVECORE_SKILL_REGISTRY_PATH 加载。
    """
    try:
        from orchestration.composer.skill_registry import (
            SkillEntry, SkillRegistry,
        )
        if registry is None:
            try:
                from django.conf import settings as _s
                reg_path = getattr(
                    _s, "HIVECORE_SKILL_REGISTRY_PATH",
                    "deliverables/skills/registry.json",
                )
            except Exception:
                reg_path = "deliverables/skills/registry.json"
            registry = SkillRegistry.load(reg_path)

        agent_id = getattr(spec, "agent_id", "")
        if not agent_id:
            return

        # persona skill: 把 system_prompt 整段当作 inline persona
        registry.register(SkillEntry(
            skill_id=f"persona_ephemeral_{project_id}_{agent_id}",
            name=f"[ephemeral] {getattr(spec, 'name', agent_id)} persona",
            skill_type="persona",
            slot_class="persona",
            description=(getattr(spec, "system_prompt", "") or "")[:200],
            ephemeral=True,
            project_id=project_id,
            created_by="llm_spawn",
        ))

        # knowledge skill: 标签 / 领域信息
        domains = list(getattr(spec, "domains", []) or [])
        tags = list(getattr(spec, "tags", []) or [])
        if domains or tags:
            registry.register(SkillEntry(
                skill_id=f"knowledge_ephemeral_{project_id}_{agent_id}",
                name=f"[ephemeral] {getattr(spec, 'name', agent_id)} knowledge",
                skill_type="knowledge",
                slot_class="knowledge",
                category_tags=domains + tags,
                ephemeral=True,
                project_id=project_id,
                created_by="llm_spawn",
            ))

        registry.save()
    except Exception:
        logger.warning(
            "[Composer] dual_write_spawn failed (non-fatal)", exc_info=True,
        )

