from unittest.mock import patch

from hivecore_core.aa import (
    AgentCapabilities,
    AgentProfile,
    Requirement,
    StaticScore,
)
from hivecore_core.aa._team_selector import AgentSpec
from hivecore_core.ones.intent import AssistantOrchestrator
from hivecore_core.ones._system import SystemRegistry


def test_spawn_agent_with_spec_uses_configured_spawn_factory() -> None:
    requirement = Requirement(tags={"frontend"}, notes="构建咖啡豆卡片")
    spawned_profile = AgentProfile(
        agent_id="existing-frontend",
        name="前端工程师",
        static_score=StaticScore(),
        capabilities=AgentCapabilities(tags={"frontend"}),
    )
    runtime_agent = object()
    calls: list[tuple[Requirement, str]] = []

    def spawn_factory(req: Requirement, utterance: str) -> tuple[AgentProfile, object]:
        calls.append((req, utterance))
        return spawned_profile, runtime_agent

    orchestrator = AssistantOrchestrator(
        system_registry=SystemRegistry(),
        spawn_factory=spawn_factory,
    )
    agent_spec = AgentSpec(
        role="frontend_dev",
        agent_id="coffee-bean-frontend-dev",
        name="咖啡豆前端工程师",
    )

    with patch("hivecore_core.ones.intent._composer_dual_write_spawn"):
        result = orchestrator._spawn_agent_with_spec(
            requirement,
            "制作咖啡豆展示页",
            agent_spec,
        )

    assert result is spawned_profile
    assert calls == [(requirement, "制作咖啡豆展示页")]
    assert orchestrator._runtime_agents == {"existing-frontend": runtime_agent}
    assert any(
        candidate.agent_id == "existing-frontend"
        for candidate in orchestrator._candidates
    )
