"""P-G.5 方案 C: ``_run_consensus`` is the single producer of plans.

Background: P-G.5 hotfix (927f765e) added a lookup_skills+submit_plan
tool loop inside ``_run_planning_phase._call_planning_llm`` so the
single-agent fast-path could populate ``repos[].skills``. Plan C
deprecates that path: ``_run_consensus`` now handles single-agent
rounds too (R1/R2/R3 skipped, R4 unchanged), so the per-agent LLM
call inside ``_run_planning_phase`` is no longer needed and has
been reverted to a no-op stub.

These tests now assert the new invariants:
1. ``_run_consensus`` lets single-agent rounds reach R4 (it does
   not short-circuit when ``len(unique_agents) < 2``).
2. ``_call_planning_llm`` inside ``_run_planning_phase`` is the
   deprecated stub — no LLM call, no tool loop.
3. The shared tool schemas remain at module level so the single
   producer (``_run_consensus._call_agent_plan_tool``) keeps using
   them.
"""

import inspect


def test_run_consensus_handles_single_agent():
    """``_run_consensus`` no longer short-circuits when there is only
    one agent. R1/R2/R3 are skipped and R4 is run so the plan dict
    populates ``repos[].skills`` for Phase B.2-skills.
    """
    from orchestration.container_orchestrator import ContainerOrchestrator
    src = inspect.getsource(ContainerOrchestrator)
    idx = src.find('async def _run_consensus')
    assert idx != -1, '_run_consensus not found'
    # Look for the synthesised-consensus marker that Plan C added.
    body = src[idx:idx + 200_000]
    assert 'is_single_agent' in body, (
        '_run_consensus should branch on is_single_agent (Plan C)'
    )
    assert '_auto_partition_repos(unique_agents)' in body, (
        'single-agent path must synthesise consensus repos via '
        '_auto_partition_repos so R4 still gets a project_spec'
    )
    # The old ``return None, None`` short-circuit at len < 2 must be
    # gone — instead the function falls through to R4.
    # We allow ``return None, None`` for other reasons (e.g. failed
    # LLM call); we just assert the specific len-check guard is gone.
    assert 'if len(unique_agents) < 2:\n            return None, None' not in body, (
        'len(unique_agents) < 2 short-circuit must be removed (Plan C)'
    )


def test_call_planning_llm_is_deprecated_stub():
    """The per-agent LLM call inside ``_run_planning_phase`` has been
    reverted to a no-op stub. The live producer is
    ``_run_consensus._call_agent_plan_tool`` (Plan C).
    """
    from orchestration.container_orchestrator import ContainerOrchestrator
    src = inspect.getsource(ContainerOrchestrator)
    idx = src.find('async def _run_planning_phase')
    assert idx != -1, '_run_planning_phase not found'
    window_start = src.find('async def _call_planning_llm', idx)
    assert window_start != -1, '_call_planning_llm stub not found'
    # The stub body should be small — no anthropic SDK call inside.
    window = src[window_start:window_start + 2000]
    assert 'anthropic.AsyncAnthropic' not in window, (
        '_call_planning_llm must NOT instantiate Anthropic client '
        '(Plan C: single-agent plans come from _run_consensus R4)'
    )
    assert 'client.messages.create' not in window, (
        '_call_planning_llm must NOT call messages.create '
        '(Plan C: dead fallback path)'
    )
    assert 'deprecated' in window.lower() or 'P-G.5' in window, (
        '_call_planning_llm should document that it is deprecated'
    )


def test_make_lookup_skills_tool_module_level():
    """Schema factory is module-level so both paths share it."""
    from orchestration.container_orchestrator import (
        _make_lookup_skills_tool,
    )
    tool = _make_lookup_skills_tool()
    assert tool['name'] == 'lookup_skills'
    assert 'query' in tool['input_schema']['properties']
    assert tool['input_schema']['required'] == ['query']


def test_make_submit_plan_tool_module_level():
    """submit_plan schema lifted to module level (P-G.5 follow-up)."""
    from orchestration.container_orchestrator import (
        _make_submit_plan_tool,
    )
    tool = _make_submit_plan_tool()
    assert tool['name'] == 'submit_plan'
    props = tool['input_schema']['properties']
    assert 'subtasks' in props
    assert 'repos' in props, (
        'repos[].skills field must remain on shared schema'
    )
    # repos[].skills[].source must enum to catalog | create.
    repos_items = props['repos']['items']
    skill_items = repos_items['properties']['skills']['items']
    source_enum = skill_items['properties']['source']['enum']
    assert set(source_enum) == {'catalog', 'create'}


def test_consensus_path_uses_shared_factories():
    """``_run_consensus`` should call the module-level factories so
    multi-agent and single-agent paths stay in sync.
    """
    from orchestration.container_orchestrator import ContainerOrchestrator
    src = inspect.getsource(ContainerOrchestrator)
    idx = src.find('async def _run_consensus')
    assert idx != -1
    # Look at the consensus body (large) for usage of the factories.
    body = src[idx:idx + 200_000]
    assert '_make_submit_plan_tool()' in body, (
        '_run_consensus must use the shared submit_plan factory'
    )
    assert '_make_lookup_skills_tool()' in body, (
        '_run_consensus must use the shared lookup_skills factory'
    )
