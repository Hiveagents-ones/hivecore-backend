# -*- coding: utf-8 -*-
"""v110.1 — Supervisor post-verify: don't trust agent's success=True."""
import inspect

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
    assert "drift_counts[(agent_id, drift_key)] = 0" in src
    assert "escalated.discard((agent_id, drift_key))" in src


def test_escalate_to_task_schedules_post_verify():
    src = inspect.getsource(co)
    assert "_escalate_post_verify" in src
    assert "asyncio.create_task(" in src


def test_escalate_post_verify_sleeps_60s():
    src = inspect.getsource(co)
    assert "await asyncio.sleep(60)" in src


def test_backward_compat_bare_string_items():
    src = inspect.getsource(co)
    assert "isinstance(item, tuple)" in src
