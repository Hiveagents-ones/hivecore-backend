import pytest


@pytest.mark.django_db
def test_submit_plan_tool_schema_contains_suggested_skills():
    """The R4 submit_plan tool must expose subtasks[].suggested_skills."""
    from orchestration.container_orchestrator import ContainerOrchestrator
    import inspect
    src = inspect.getsource(ContainerOrchestrator)
    # The tool schema appears as a Python dict literal; check the
    # subtasks.items.properties block contains the key.
    assert "'suggested_skills'" in src or '"suggested_skills"' in src, (
        'submit_plan tool schema must include suggested_skills field'
    )


@pytest.mark.django_db
def test_submit_plan_schema_suggested_skills_is_optional():
    """suggested_skills must NOT appear in subtasks.items.required."""
    from orchestration.container_orchestrator import ContainerOrchestrator
    import inspect
    src = inspect.getsource(ContainerOrchestrator)
    # Find the submit_plan tool block + verify the subtasks items
    # required list does NOT include 'suggested_skills'.
    snippet = src[src.find('submit_plan'):src.find('submit_plan') + 4000]
    # The required list may be inline OR multi-line; try both shapes.
    m = snippet.find('"required": ["id", "description"')
    if m == -1:
        m = snippet.find('"required": [\n')
    assert m != -1, 'expected to find submit_plan required list'
    # The required list ends at the first ']' after m.
    end = snippet.find(']', m)
    assert end != -1, 'malformed required list'
    required_block = snippet[m:end + 1]
    assert 'suggested_skills' not in required_block, (
        'suggested_skills must be optional, not in subtasks.items.required'
    )
