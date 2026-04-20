"""v112 #5: blocked_by_other_req 字段 + 权重 0.5。"""
import inspect

from orchestration import _acceptance


def test_submit_requirements_schema_has_blocked_by_other_req():
    src = inspect.getsource(_acceptance)
    pos = src.find('"name": "submit_requirements"')
    assert pos > 0
    chunk = src[pos:pos + 6000]
    assert '"blocked_by_other_req"' in chunk, (
        "v112: submit_requirements must add blocked_by_other_req"
    )
    b_pos = chunk.find('"blocked_by_other_req"')
    b_chunk = chunk[b_pos:b_pos + 500]
    assert '"type": "string"' in b_chunk, (
        "v112: blocked_by_other_req must be string type"
    )


def test_scoring_prompt_explains_blocked_rule():
    src = inspect.getsource(_acceptance)
    pos = src.find("scoring_prompt = (")
    assert pos > 0
    chunk = src[pos:pos + 6000]
    assert "blocked_by_other_req" in chunk, (
        "v112: scoring_prompt must mention blocked_by_other_req"
    )
    assert (
        "白屏" in chunk or "blocked" in chunk.lower()
        or "阻塞" in chunk
    ), "v112: scoring_prompt must describe when a req is blocked"


def test_post_process_adjusts_blocked_scores():
    src = inspect.getsource(_acceptance)
    pos = src.find("_post_process_per_requirement")
    assert pos > 0
    chunk = src[pos:pos + 6000]
    assert "blocked_by_other_req" in chunk, (
        "v112: post_process must read blocked_by_other_req"
    )
    assert "blocked_adjustment" in chunk, (
        "v112: post_process must set blocked_adjustment audit flag"
    )
    assert "0.5" in chunk, (
        "v112: post_process must lift blocked scores to at least 0.5"
    )


def test_post_process_skips_chained_blocker():
    """Blocker 自身被另一 req 阻塞时，不再向下传染（防 LLM 链式滥用）。"""
    src = inspect.getsource(_acceptance)
    pos = src.find("_post_process_per_requirement")
    chunk = src[pos:pos + 6000]
    # Must check that blocker itself doesn't carry blocked_by_other_req
    assert "_blocker_data" in chunk or "blocker" in chunk.lower(), (
        "v112: blocked floor must guard against chained blockers"
    )
    # Must skip when blocker has its own blocked_by_other_req
    assert (
        "blocker_data.get(\"blocked_by_other_req\")" in chunk
        or "blocker_data.get('blocked_by_other_req')" in chunk
    ), (
        "v112: blocked floor must skip when blocker is itself blocked"
    )
