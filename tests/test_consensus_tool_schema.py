"""Schema validation for the R2 submit_consensus tool (P-G.5 §D).

R2 Manager no longer decides skills — that's R4's job per P-G.5 §D.
Phase A Task B.6 had repos[].skills on this tool; this test pins it
removed.
"""

import inspect


def test_consensus_tool_has_no_skills_field():
    """P-G.5 §D: R2 _consensus_tool repos[].skills removed (decision moved to R4)."""
    from orchestration.container_orchestrator import ContainerOrchestrator
    src = inspect.getsource(ContainerOrchestrator)
    idx = src.find('"name": "submit_consensus"')
    assert idx != -1, 'submit_consensus tool definition not found'
    # Look only at the consensus tool block (next 8000 chars — schema is large).
    snippet = src[idx:idx + 8000]
    # Find the repos block:
    repos_idx = snippet.find('"repos"')
    if repos_idx == -1:
        # Tool may not expose repos at all — that's also fine.
        return
    repos_block = snippet[repos_idx:repos_idx + 4000]
    # Inside repos.items.properties:
    properties_idx = repos_block.find('"properties"')
    if properties_idx == -1:
        return
    # Constrain to the repos[].items.properties block — stop at the closing
    # "required" sibling so we don't bleed into api_contracts.
    properties_block = repos_block[properties_idx:]
    required_idx = properties_block.find('"required"')
    if required_idx != -1:
        properties_block = properties_block[:required_idx]
    assert '"skills"' not in properties_block, (
        '_consensus_tool repos[].skills should be removed per P-G.5 §D'
    )
