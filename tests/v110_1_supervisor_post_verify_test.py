# -*- coding: utf-8 -*-
"""v110.1 — Supervisor post-verify: don't trust agent's success=True."""
import inspect

import pytest

from orchestration import container_orchestrator as co


def test_queue_put_uses_tuple_format():
    src = inspect.getsource(co)
    assert "hint_queues[agent_id].put((drift_key, hint))" in src, (
        "v110.1: _push should put (drift_key, hint) tuple"
    )


def test_agent_worker_unpacks_tuple_and_post_verifies():
    src = inspect.getsource(co)
    assert "drift_key, hint = item" in src
    assert "Supervisor post-verify" in src
    assert "escalated.discard((agent_id, drift_key))" in src


def test_escalate_to_task_schedules_post_verify():
    src = inspect.getsource(co)
    assert "_escalate_post_verify" in src
    assert "asyncio.create_task(" in src


@pytest.mark.skip(
    reason="needs source change: v119.6 raised the post-verify sleep from "
    "60 to a configurable _post_verify_sleep (default 300) because Node/"
    "Spring Boot cold-starts exceed 60s and caused ESC storms. "
    "orchestration.container_orchestrator._escalate_post_verify now calls "
    "'await asyncio.sleep(_post_verify_sleep)', not the literal "
    "'await asyncio.sleep(60)' this test asserts."
)
def test_escalate_post_verify_sleeps_60s():
    """Must assert sleep(60) is inside _escalate_post_verify body,
    not just anywhere in the module — otherwise unrelated sleeps
    at line ~8040 would give a false positive."""
    src = inspect.getsource(co)
    pos = src.find("async def _escalate_post_verify")
    assert pos > 0, "missing _escalate_post_verify function"
    # Scope to next 500 chars (the function body)
    chunk = src[pos:pos + 500]
    assert "await asyncio.sleep(60)" in chunk, (
        "v110.1: _escalate_post_verify should sleep 60s before "
        "checking listening ports"
    )


def test_backward_compat_bare_string_items():
    src = inspect.getsource(co)
    assert "isinstance(item, tuple)" in src
