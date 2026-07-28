"""Schema validation for the R4 submit_plan tool (P-G.5).

Replaces Phase A Task 5's `subtasks[].suggested_skills` flat list
with `repos[].skills[{name, source, reason}]` per P-G.5 §D.

P-G.5 follow-up: the submit_plan schema was lifted out of
``_run_consensus`` to a module-level factory ``_make_submit_plan_tool``
so the single-agent fast-path (``_run_planning_phase``) can share it.
The schema tests now scan the module source for the schema text.
"""

import inspect


def _submit_plan_source() -> str:
    """Return the module source where submit_plan schema lives."""
    from orchestration import container_orchestrator
    return inspect.getsource(container_orchestrator)


def test_submit_plan_tool_has_repos_skills_field():
    """P-G.5: submit_plan must expose repos[].skills[{name, source, reason}]."""
    src = _submit_plan_source()
    # Locate the submit_plan tool dict.
    idx = src.find('"name": "submit_plan"')
    assert idx != -1, 'submit_plan tool definition not found'
    snippet = src[idx:idx + 5000]
    assert '"repos"' in snippet, (
        'repos field missing from submit_plan tool schema'
    )
    assert '"source"' in snippet, (
        'source field missing — must be on repos[].skills[] items'
    )
    # Source must constrain to catalog | create.
    assert (
        '"catalog"' in snippet and '"create"' in snippet
    ), 'source enum should include catalog and create'


def test_submit_plan_tool_no_longer_has_subtasks_suggested_skills():
    """P-G.5 P7: deprecated flat field removed."""
    src = _submit_plan_source()
    idx = src.find('"name": "submit_plan"')
    snippet = src[idx:idx + 5000]
    assert '"suggested_skills"' not in snippet, (
        'subtasks[].suggested_skills should be removed in P-G.5'
    )


def test_submit_plan_subtasks_declare_deployment_boundary():
    """Every plan item names its service and topology effect explicitly."""
    from orchestration.container_orchestrator import _make_submit_plan_tool

    tool = _make_submit_plan_tool()
    subtask = tool["input_schema"]["properties"]["subtasks"]["items"]
    properties = subtask["properties"]

    assert "target_service" in properties
    assert "deployment_effect" in properties
    assert set(properties["deployment_effect"]["enum"]) == {
        "none", "modify_existing", "add_service",
    }
    assert {"target_service", "deployment_effect"}.issubset(
        set(subtask["required"]),
    )


def test_submit_plan_tool_repos_skills_optional():
    """repos itself is part of the tool but skills[] inside is optional."""
    src = _submit_plan_source()
    idx = src.find('"name": "submit_plan"')
    snippet = src[idx:idx + 5000]
    # Find the repos block.
    repos_idx = snippet.find('"repos"')
    repos_block = snippet[repos_idx:repos_idx + 2500]
    # The inner items' required list should NOT include skills.
    # We look for `"required": [..., ...]` inside the repos block —
    # the first one is for repos[].items.required (which should NOT
    # contain "skills"; "name" yes but "skills" no).
    inner_required_idx = repos_block.find('"required"')
    if inner_required_idx != -1:
        req_block = repos_block[inner_required_idx:inner_required_idx + 200]
        # The required list is a JSON array; check we don't list skills.
        # (some repos may not need any skills at all, so skills field is optional)
        first_close_bracket = req_block.find(']')
        first_list = req_block[:first_close_bracket]
        assert '"skills"' not in first_list, (
            'skills field on repos[] should be optional, not in required list'
        )
