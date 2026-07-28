"""v165: execution/observability fixes.

Covers three fixes:
- Problem 7a: cycle-breaking cuts BOTH directions of a back-edge so a
  mutual 2-cycle never leaves a peer phantom-blocked.
- Problem 7b: the phantom-dep stall watchdog default threshold lowered
  to 600s.
- Problem 10: orchestrator log archive rolls tail snapshots and merges
  them (de-duped, timestamp-ordered) so R2/R3 segments are no longer
  dropped by ECI's 1 MiB tail cap.
"""
import inspect


# ── Problem 7a: bidirectional back-edge removal ───────────────────────

def test_bidirectional_back_edges_adds_reverse():
    from orchestration.container_orchestrator import _bidirectional_back_edges
    out = _bidirectional_back_edges([("A", "B")])
    assert out == {("A", "B"), ("B", "A")}


def test_bidirectional_back_edges_multi_and_dedup():
    from orchestration.container_orchestrator import _bidirectional_back_edges
    out = _bidirectional_back_edges([("A", "B"), ("B", "A"), ("X", "Y")])
    assert out == {("A", "B"), ("B", "A"), ("X", "Y"), ("Y", "X")}


def test_bidirectional_back_edges_empty():
    from orchestration.container_orchestrator import _bidirectional_back_edges
    assert _bidirectional_back_edges([]) == set()


def test_cycle_removal_calls_bidirectional_helper():
    # Guard the wiring: the R5 cycle-break block must use the helper,
    # not the old single-direction ``set(_back_edges)``.
    from orchestration import container_orchestrator as co
    src = inspect.getsource(co)
    # After cycle-negotiation landed, only un-negotiated cycles reach the
    # mechanical cut, so the helper now consumes ``_cut_edges``.
    assert "_back_set = _bidirectional_back_edges(_cut_edges)" in src


# ── Problem 7b: stall watchdog threshold ──────────────────────────────

def test_stall_watchdog_default_600():
    from orchestration import container_orchestrator as co
    src = inspect.getsource(co)
    assert 'os.environ.get("WATCHDOG_STALL_SECONDS", "600")' in src


def test_dependency_failure_closure_is_recursive_and_case_insensitive():
    from orchestration.container_orchestrator import (
        _dependency_failure_closure,
    )

    dependents = {
        "agent-a/task-1": [("Agent-B/task-2", "Agent-B")],
        "agent-b/task-2": [("Agent-C/task-3", "Agent-C")],
    }

    assert _dependency_failure_closure("Agent-A/TASK-1", dependents) == [
        ("Agent-B/task-2", "Agent-B"),
        ("Agent-C/task-3", "Agent-C"),
    ]


def test_dependency_failure_closure_deduplicates_cycles():
    from orchestration.container_orchestrator import (
        _dependency_failure_closure,
    )

    dependents = {
        "a/one": [("b/two", "b"), ("b/two", "b")],
        "b/two": [("a/one", "a")],
    }

    assert _dependency_failure_closure("a/one", dependents) == [
        ("b/two", "b"),
    ]


def test_board_callbacks_refresh_watchdog_and_propagate_failure():
    from orchestration.container_orchestrator import ContainerOrchestrator

    src = inspect.getsource(ContainerOrchestrator._execute_task_graph)
    assert src.count("_last_recv_at[0] = time.monotonic()") >= 3
    assert "_on_board_task_complete_wrapped" not in src
    assert "_dependency_failure_closure(" in src
    assert 'status="cancelled"' in src


def test_watchdog_does_not_cancel_while_a_task_is_active():
    from orchestration.container_orchestrator import ContainerOrchestrator

    src = inspect.getsource(ContainerOrchestrator._execute_task_graph)
    assert '"in_progress", "running", "working"' in src
    assert "if _pending or _active:" in src


def test_board_retry_tracking_allows_same_task_id_to_emit_again():
    from orchestration.container_orchestrator import (
        _reset_board_retry_tracking,
    )

    seen = {"task-1", "task-other"}
    done = {"task-1", "task-other"}
    results = [
        {"board_task_id": "task-other", "success": True},
        {"board_task_id": "task-1", "success": False},
    ]

    _reset_board_retry_tracking("task-1", seen, done, results)

    assert seen == {"task-other"}
    assert done == {"task-other"}
    assert results == [{"board_task_id": "task-other", "success": True}]


# ── Problem 10: log archive rolling snapshots + merge ─────────────────

def test_orchestrator_log_key_canonical_and_parts():
    from orchestration.tasks import _orchestrator_log_key
    assert _orchestrator_log_key("t", "p", "r") == (
        "deliveries/t/p/r/logs/orchestrator-r.log.gz"
    )
    assert _orchestrator_log_key("t", "p", "r", 1) == (
        "deliveries/t/p/r/logs/orchestrator-r.part001.log.gz"
    )
    assert _orchestrator_log_key("t", "p", "r", 42) == (
        "deliveries/t/p/r/logs/orchestrator-r.part042.log.gz"
    )


def test_merge_log_snapshots_dedups_overlap_and_orders():
    from orchestration.tasks import _merge_log_snapshots
    snap1 = (
        "2026-01-01T00:00:01Z line-a\n"
        "2026-01-01T00:00:02Z line-b"
    )
    snap2 = (
        "2026-01-01T00:00:02Z line-b\n"
        "2026-01-01T00:00:03Z line-c"
    )
    merged = _merge_log_snapshots([snap1, snap2])
    assert merged == (
        "2026-01-01T00:00:01Z line-a\n"
        "2026-01-01T00:00:02Z line-b\n"
        "2026-01-01T00:00:03Z line-c"
    )


def test_merge_log_snapshots_orders_across_disjoint_tails():
    # Simulates R2 (early) captured in snap1 before it scrolled out, and
    # R3 (late) in snap2 — the completion merge must retain both.
    from orchestration.tasks import _merge_log_snapshots
    snap_early = "2026-01-01T00:00:01Z R2-work"
    snap_late = "2026-01-01T00:05:00Z R3-work"
    merged = _merge_log_snapshots([snap_late, snap_early])
    lines = merged.splitlines()
    assert lines == ["2026-01-01T00:00:01Z R2-work", "2026-01-01T00:05:00Z R3-work"]


def test_merge_log_snapshots_empty():
    from orchestration.tasks import _merge_log_snapshots
    assert _merge_log_snapshots([]) == ""
    assert _merge_log_snapshots(["", ""]) == ""


def test_eci_log_limit_is_real_1mib_cap():
    from orchestration import tasks
    assert tasks._ECI_LOG_LIMIT_BYTES == 1_048_576
    src = inspect.getsource(tasks)
    # The misleading over-cap must no longer be passed to the API.
    assert "limit_bytes=10_000_000" not in src
    assert "limit_bytes=_ECI_LOG_LIMIT_BYTES" in src


def test_snapshot_helper_wired_into_poll_loop():
    from orchestration import tasks
    src = inspect.getsource(tasks)
    assert "_v165_snapshot_orchestrator_log" in src
    # invoked periodically inside the poll loop
    assert "poll_count % 20 == 0" in src
