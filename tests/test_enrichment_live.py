# -*- coding: utf-8 -*-
"""Live integration tests for agent enrichment with real LLM calls.

Run with: pytest tests/test_enrichment_live.py -v -s
"""

import asyncio

import pytest


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def sample_agents():
    """Agents with weak/empty profiles (simulating cold-start metaso agents)."""
    return [
        {
            "agent_id": "Agent-test-1-abc123",
            "name": "前端开发工程师",
            "role": "前端开发",
            "tags": [],
            "domains": [],
            "system_prompt": "You are 前端开发工程师, responsible for 负责本项目中前端开发相关的需求",
            "search_query": "前端开发  best practices",
            "assigned_requirements": [1, 2],
            "source_type": "metaso",
        },
        {
            "agent_id": "Agent-test-2-def456",
            "name": "后端开发工程师",
            "role": "后端开发",
            "tags": [],
            "domains": [],
            "system_prompt": "You are 后端开发工程师, responsible for 负责本项目中后端开发相关的需求",
            "search_query": "后端开发  best practices",
            "assigned_requirements": [3],
            "source_type": "metaso",
        },
    ]


@pytest.fixture
def sample_requirements():
    """Realistic project requirements."""
    return [
        {
            "id": 1,
            "type": "requirement",
            "content": "实现用户注册和登录功能，支持手机号验证码登录和微信OAuth登录",
        },
        {
            "id": 2,
            "type": "requirement",
            "content": "开发商品列表页面，支持无限滚动加载、筛选和搜索，使用React+TailwindCSS",
        },
        {
            "id": 3,
            "type": "requirement",
            "content": "设计RESTful API，使用Django REST Framework，接入支付宝支付接口",
        },
    ]


# ---------------------------------------------------------------------------
# Enrichment test
# ---------------------------------------------------------------------------


class TestEnrichmentLive:
    """Test _enrich_agent_context with real LLM calls."""

    def test_enrichment_improves_agent_profiles(
        self, sample_agents, sample_requirements,
    ):
        """LLM enrichment should produce richer system_prompt, search_query, and tags."""
        # Record original weak values
        original_prompts = {a["agent_id"]: a["system_prompt"] for a in sample_agents}
        original_queries = {a["agent_id"]: a["search_query"] for a in sample_agents}
        original_tags = {a["agent_id"]: list(a["tags"]) for a in sample_agents}

        # Build a minimal orchestrator-like object to call _enrich_agent_context
        enriched_agents = asyncio.run(
            _run_enrichment(sample_agents, sample_requirements),
        )

        for agent in enriched_agents:
            aid = agent["agent_id"]
            print(f"\n=== {agent['name']} ({aid}) ===")
            print(f"  system_prompt: {agent['system_prompt'][:200]}")
            print(f"  search_query:  {agent['search_query']}")
            print(f"  tags:          {agent['tags']}")

            # system_prompt should be longer and more specific
            assert len(agent["system_prompt"]) > len(original_prompts[aid]), (
                f"Enriched system_prompt should be longer than original for {aid}"
            )

            # search_query should differ from the weak default
            assert agent["search_query"] != original_queries[aid], (
                f"Enriched search_query should differ from original for {aid}"
            )

            # tags should no longer be empty
            assert len(agent["tags"]) > 0, (
                f"Enriched tags should not be empty for {aid}"
            )

    def test_enrichment_handles_single_agent(self, sample_requirements):
        """Enrichment should work with a single agent."""
        agents = [
            {
                "agent_id": "Agent-solo-1",
                "name": "UI设计师",
                "role": "UI设计",
                "tags": [],
                "domains": [],
                "system_prompt": "You are UI设计师",
                "search_query": "UI设计  best practices",
                "assigned_requirements": [1],
                "source_type": "metaso",
            },
        ]

        enriched = asyncio.run(
            _run_enrichment(agents, sample_requirements),
        )

        agent = enriched[0]
        print(f"\n=== {agent['name']} ===")
        print(f"  system_prompt: {agent['system_prompt'][:200]}")
        print(f"  search_query:  {agent['search_query']}")
        print(f"  tags:          {agent['tags']}")

        assert len(agent["tags"]) > 0
        assert len(agent["system_prompt"]) > len("You are UI设计师")


# ---------------------------------------------------------------------------
# Helper: standalone enrichment runner (no full orchestrator needed)
# ---------------------------------------------------------------------------


async def _run_enrichment(
    agents: list[dict],
    requirements: list[dict],
) -> list[dict]:
    """Run the enrichment logic extracted from _enrich_agent_context.

    This mirrors the container_orchestrator method but runs standalone
    so we can test without spinning up a full container.
    """
    import copy
    import logging

    logger = logging.getLogger(__name__)

    # Deep copy so we don't mutate the fixture
    agents = copy.deepcopy(agents)

    # Build prompt (same as _enrich_agent_context)
    req_text = "\n".join(
        f"- [{r.get('type', 'requirement')}] {r.get('content', '')}"
        for r in requirements
    )
    agent_descriptions = "\n".join(
        f"- agent_id={a['agent_id']}, name={a.get('name', '')}, "
        f"role={a.get('role', '')}, current_tags={a.get('tags', [])}"
        for a in agents
    )

    prompt = (
        "你是一个项目团队专家。以下是项目的需求列表和已分配的 Agent 角色。\n"
        "请为每个 Agent 生成：\n"
        "1. system_prompt：完整的角色系统提示，包含该角色在本项目中的具体职责、"
        "技术栈要求和协作规范。至少 3-5 句话。\n"
        "2. search_query：用于搜索该角色领域知识的精确查询词（中文），"
        "结合项目实际需求而非泛泛的\"最佳实践\"。\n"
        "3. tags：该角色的具体技能标签列表。\n\n"
        f"## 项目需求\n{req_text}\n\n"
        f"## Agent 列表\n{agent_descriptions}\n"
    )

    enrichment_tool = {
        "name": "enrich_agent_profiles",
        "description": "为已确定的团队角色补全能力标签和系统提示",
        "input_schema": {
            "type": "object",
            "properties": {
                "agents": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "agent_id": {"type": "string"},
                            "system_prompt": {
                                "type": "string",
                                "description": "角色专属系统提示",
                            },
                            "search_query": {
                                "type": "string",
                                "description": "领域知识搜索查询词",
                            },
                            "tags": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "技能标签",
                            },
                        },
                        "required": [
                            "agent_id", "system_prompt",
                            "search_query", "tags",
                        ],
                    },
                },
            },
            "required": ["agents"],
        },
    }

    from agentscope.scripts._llm_config import get_agent_llm_config

    cfg = get_agent_llm_config()
    provider = cfg["provider"]
    api_key = cfg["api_key"]
    base_url = cfg["base_url"]
    model = cfg["model"]

    assert api_key, "LLM API key required for live test"

    from anthropic import Anthropic

    extra_kwargs = {}
    if provider == "zhipu-anthropic":
        extra_kwargs["default_headers"] = {"Authorization": f"Bearer {api_key}"}
    if provider == "minimax":
        client = Anthropic(auth_token=api_key, base_url=base_url, **extra_kwargs)
    else:
        client = Anthropic(api_key=api_key, base_url=base_url, **extra_kwargs)

    response = client.messages.create(
        model=model,
        system="你是一个专业的项目团队规划专家。",
        messages=[{"role": "user", "content": prompt}],
        max_tokens=4000,
        tools=[enrichment_tool],
        tool_choice={"type": "any"},
    )

    # Parse tool_use
    enriched = None
    for block in response.content:
        if getattr(block, "type", None) == "tool_use":
            enriched = block.input
            break

    assert enriched is not None, f"LLM did not return tool_use. Response: {response.content}"
    assert "agents" in enriched, f"LLM response missing 'agents' key: {enriched}"

    # Apply enrichment
    enriched_map = {e["agent_id"]: e for e in enriched["agents"]}
    for agent_data in agents:
        aid = agent_data["agent_id"]
        if aid in enriched_map:
            e = enriched_map[aid]
            agent_data["system_prompt"] = e.get("system_prompt", agent_data["system_prompt"])
            agent_data["search_query"] = e.get("search_query", agent_data["search_query"])
            if e.get("tags"):
                agent_data["tags"] = e["tags"]

    return agents
