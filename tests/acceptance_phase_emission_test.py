"""Verify _run_prep_phase emits the SSE event with phase='acceptance_prep'."""
import asyncio
from unittest.mock import MagicMock

import pytest

from orchestration._acceptance import AcceptanceValidator


@pytest.mark.asyncio
async def test_prep_phase_sse_carries_acceptance_prep():
    sse = MagicMock()
    av = AcceptanceValidator(
        config={"skip_acceptance": False},
        workspace=MagicMock(list_files=lambda d: []),
        sse=sse,
        task_board=MagicMock(global_tasks={}),
        requirement="dummy",
        current_inner_round=2,
    )
    # Stub the heavy LLM-driven work — we only care the first SSE fires correctly
    av._auto_install_deps = MagicMock(return_value=asyncio.sleep(0))
    av._check_playwright = MagicMock(return_value=asyncio.sleep(0, result="ok"))

    try:
        await av._run_prep_phase({}, "file_list", "artifact_desc", max_turns=1)
    except Exception:
        pass  # We expect failures inside; SSE call should have happened first.

    # Inspect: first sse.on_agent_status call should carry phase='acceptance_prep'
    # and inner_round=2.
    prep_calls = [
        c for c in sse.on_agent_status.call_args_list
        if c.kwargs.get("phase") == "acceptance_prep"
        and c.kwargs.get("inner_round") == 2
    ]
    assert prep_calls, (
        f"Expected an on_agent_status call with phase='acceptance_prep' "
        f"and inner_round=2, got: {sse.on_agent_status.call_args_list}"
    )


@pytest.mark.asyncio
async def test_scoring_phase_sse_carries_acceptance_scoring():
    sse = MagicMock()
    av = AcceptanceValidator(
        config={"skip_acceptance": False},
        workspace=MagicMock(),
        sse=sse,
        task_board=MagicMock(global_tasks={}),
        requirement="dummy",
        current_inner_round=4,
    )
    # The method calls an LLM internally — we just need to confirm the first
    # SSE call carries the scoring phase.
    try:
        await av._score_via_tool_call(
            "validation full_text", "requirements_block", [], {},
        )
    except Exception:
        pass  # We expect downstream failures; the SSE emission must come first.

    scoring_calls = [
        c for c in sse.on_agent_status.call_args_list
        if c.kwargs.get("phase") == "acceptance_scoring"
        and c.kwargs.get("inner_round") == 4
    ]
    assert scoring_calls, (
        f"Expected an on_agent_status call with phase='acceptance_scoring' "
        f"and inner_round=4, got: {sse.on_agent_status.call_args_list}"
    )
