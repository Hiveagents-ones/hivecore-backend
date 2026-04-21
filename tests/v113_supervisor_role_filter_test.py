# -*- coding: utf-8 -*-
"""v113 fix: Supervisor skip UI/design agents from port drift attribution."""
import inspect

from orchestration import container_orchestrator as co


def test_supervisor_skips_ui_design_roles():
    """_detect_drifts Rule 1 must filter out UI/设计 agents from port drift."""
    src = inspect.getsource(co)
    pos = src.find("Rule 1: port drift")
    assert pos > 0, "port drift rule marker not found"
    chunk = src[pos:pos + 3500]
    # Must contain role filter before drift.append
    assert "不 run services" in chunk or "not a service runner" in chunk or \
           "skip port drift" in chunk, (
        "v113 fix: Supervisor port-drift loop must skip UI/design agents"
    )
    # Must check role keywords
    assert any(k in chunk for k in ('"ui"', '"设计"', '"designer"')), (
        "v113 fix: role filter must check ui/设计/designer keywords"
    )
    # Must use _agent_instances for role lookup
    assert "_agent_instances" in chunk, (
        "v113 fix: must look up agent role via _agent_instances"
    )
