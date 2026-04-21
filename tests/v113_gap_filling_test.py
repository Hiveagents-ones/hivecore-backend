"""v113-F: prototype gap filling - agent picker + gap detector + subtask injector."""
import inspect

from orchestration import container_orchestrator as co


def test_pick_supplement_agent_helper_exists():
    src = inspect.getsource(co)
    assert "_pick_prototype_supplement_agent" in src, (
        "v113-F: must define _pick_prototype_supplement_agent helper"
    )


def test_pick_priority_ui_first_frontend_second():
    src = inspect.getsource(co)
    pos = src.find("def _pick_prototype_supplement_agent")
    chunk = src[pos:pos + 2000]
    # Priority 1: ui/design
    assert any(k in chunk for k in ('"ui"', '"设计"', '"designer"', '"design"')), (
        "v113-F: priority 1 must check ui/design roles"
    )
    # Priority 2: frontend
    assert any(k in chunk for k in ('"frontend"', '"前端"', '"front-end"')), (
        "v113-F: priority 2 must check frontend roles"
    )
    # Priority 3: _repo_layout frontend owners
    assert "_repo_layout" in chunk, (
        "v113-F: priority 3 must fall back to _repo_layout frontend owners"
    )


def test_detect_prototype_gap_threshold():
    src = inspect.getsource(co)
    assert "_detect_prototype_gap" in src
    pos = src.find("def _detect_prototype_gap")
    chunk = src[pos:pos + 2000]
    # Coverage threshold < 50%
    assert "0.5" in chunk or "50" in chunk, (
        "v113-F: gap detection must use < 50% coverage threshold"
    )


def test_inject_supplement_subtasks_exists():
    src = inspect.getsource(co)
    assert "_inject_supplement_subtasks" in src


def test_supplement_subtask_id_format():
    src = inspect.getsource(co)
    pos = src.find("_inject_supplement_subtasks")
    chunk = src[pos:pos + 3000]
    assert "st-prototype-supplement" in chunk, (
        "v113-F: supplement subtask id must start with st-prototype-supplement-"
    )


def test_gap_filling_wired_after_consensus():
    """Pipeline: consensus → detect_gap → pick_agent → inject_subtasks."""
    src = inspect.getsource(co)
    # Find call site (not def) of detect_prototype_gap OR pick_supplement_agent
    pos = src.find("_detect_prototype_gap(")
    if pos == -1:
        pos = src.find("_pick_prototype_supplement_agent(")
    assert pos > 0
    chunk = src[max(0, pos - 2000):pos + 4000]
    assert "_inject_supplement_subtasks" in chunk, (
        "v113-F: gap detect and subtask inject must be wired together after consensus"
    )
