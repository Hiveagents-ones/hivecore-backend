"""P-G.5 follow-up: single-agent fast-path must also run the
lookup_skills + submit_plan tool loop.

Background: ``_run_consensus`` (multi-agent path) already runs the R4
multi-turn loop via ``_call_agent_plan_tool``. When the round only has
one agent and consensus is skipped, the orchestrator falls back to
``_run_planning_phase``. Prior to this change, that fallback used a
pure-text LLM call (``_call_planning_llm``) and could not invoke
``lookup_skills`` — meaning single-agent rounds never populated
``repos[].skills`` from the catalog.

These tests assert that:
1. The single-agent path now wires the LLM call with both tools.
2. The shared tool schemas exist at module level so both paths use
   the same source of truth.
"""

import inspect


def test_run_planning_phase_uses_lookup_skills_tool():
    """The single-agent ``_call_planning_llm`` closure must reference
    ``lookup_skills`` + ``submit_plan`` tools (P-G.5 follow-up).
    """
    from orchestration.container_orchestrator import ContainerOrchestrator
    src = inspect.getsource(ContainerOrchestrator)
    # Locate _run_planning_phase body.
    idx = src.find('async def _run_planning_phase')
    assert idx != -1, '_run_planning_phase not found'
    # Find the single-agent log line as an anchor — the tool loop must
    # be wired before this point so the boards record the new plan.
    log_idx = src.find('Plan: %d subtasks', idx)
    assert log_idx != -1, (
        'single-agent "Plan: %d subtasks" log marker not found'
    )
    # Inspect a generous window around _call_planning_llm — the tool
    # loop should sit in or near this closure.
    window_start = src.find('async def _call_planning_llm', idx)
    assert window_start != -1, '_call_planning_llm closure not found'
    window_end = window_start + 8000
    window = src[window_start:window_end]
    assert 'lookup_skills' in window, (
        '_call_planning_llm must reference the lookup_skills tool '
        '(single-agent path should discover catalog like multi-agent)'
    )
    assert 'submit_plan' in window or 'tools=' in window, (
        '_call_planning_llm must pass tools to LLM for tool_use mode'
    )
    assert 'tool_use' in window or 'tool_result' in window, (
        '_call_planning_llm must handle the multi-turn tool_use loop'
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
