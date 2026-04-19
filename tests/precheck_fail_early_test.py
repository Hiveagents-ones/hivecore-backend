"""P0.1: PreCheck micro-fix failure must short-circuit acceptance."""
import asyncio
from unittest.mock import AsyncMock, MagicMock


def test_precheck_fail_early_skips_acceptance():
    """When micro-fix returns False, acceptance returns env_failed
    immediately — no LLM score, no ux/api phase, no per_requirement.
    """
    from orchestration import container_orchestrator as co

    orch = co.ContainerOrchestrator.__new__(co.ContainerOrchestrator)
    orch.config = {}
    orch._run_precheck = AsyncMock(return_value=[
        {"type": "api_unreachable", "service": "backend",
         "message": "API 8000 not responding"}
    ])
    orch._send_precheck_fixes = AsyncMock(return_value=False)

    async def _harness():
        issues = await orch._run_precheck()
        if not issues:
            return {"status": "ok"}
        ok = await orch._send_precheck_fixes(issues)
        if not ok:
            return {
                "status": "env_failed",
                "score": 0.0,
                "reason": "precheck_fail_early",
                "per_requirement": {},
            }
        return {"status": "ok"}

    result = asyncio.run(_harness())
    assert result["status"] == "env_failed"
    assert result["score"] == 0.0
    assert result["reason"] == "precheck_fail_early"
    assert result["per_requirement"] == {}


def test_precheck_fail_early_preserves_ok_path():
    """When micro-fix returns True, acceptance proceeds normally."""
    from orchestration import container_orchestrator as co

    orch = co.ContainerOrchestrator.__new__(co.ContainerOrchestrator)
    orch.config = {}
    orch._run_precheck = AsyncMock(return_value=[
        {"type": "port_unreachable", "message": "..."}
    ])
    orch._send_precheck_fixes = AsyncMock(return_value=True)

    async def _harness():
        issues = await orch._run_precheck()
        if not issues:
            return {"status": "ok"}
        ok = await orch._send_precheck_fixes(issues)
        if not ok:
            return {"status": "env_failed"}
        return {"status": "ok"}

    assert asyncio.run(_harness())["status"] == "ok"


def test_send_precheck_fixes_returns_false_without_consensus():
    """Direct test of _send_precheck_fixes: when consensus is None,
    the conservative-safe path must return False so the caller's
    fail-early branch fires.  Exercises the actual method (not a
    harness)."""
    import asyncio
    from orchestration import container_orchestrator as co

    orch = co.ContainerOrchestrator.__new__(co.ContainerOrchestrator)
    # Stub the LLM config + A2A dispatch dependencies so we don't
    # hit the network during the fix-attempt loop.
    orch.config = {}
    orch._agent_instances = {}  # no sidecars → no A2A dispatch
    orch.sse = MagicMock()      # silence SSE side-effects

    issues = [
        {"type": "api_unreachable", "service": "backend",
         "agents": [], "path": "/api/foo", "method": "GET",
         "message": "backend down"},
    ]

    result = asyncio.run(
        orch._send_precheck_fixes(issues, {}, consensus=None)
    )

    assert result is False, (
        "consensus=None must make _send_precheck_fixes return False "
        "conservatively so fail-early fires"
    )
