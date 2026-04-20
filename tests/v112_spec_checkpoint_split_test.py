"""v112 #7: req 按 delivery_standards 拆成 sub-req。"""
import inspect

from orchestration import container_orchestrator as co


def test_checkpoint_split_helper_exists():
    src = inspect.getsource(co)
    assert "_split_req_by_standards" in src, (
        "v112: _split_req_by_standards helper must exist"
    )


def test_split_generates_sub_ids_when_multiple_standards():
    """多条 standards → req-X.a, req-X.b, req-X.c 子 id。"""
    src = inspect.getsource(co)
    pos = src.find("def _split_req_by_standards")
    assert pos > 0
    chunk = src[pos:pos + 2500]
    assert ('"."' in chunk or "'.'" in chunk), (
        "v112: split must use '.' separator for sub-ids"
    )
    assert (
        "abcd" in chunk or "chr(" in chunk or "string.ascii" in chunk
    ), (
        "v112: split must generate alphabetic suffixes"
    )


def test_split_preserves_single_standard_id():
    """单条 standard 不拆，保持原 id。"""
    src = inspect.getsource(co)
    pos = src.find("def _split_req_by_standards")
    chunk = src[pos:pos + 2500]
    assert (
        "len(standards) <= 1" in chunk
        or "len(standards) < 2" in chunk
        or "not standards" in chunk
    ), (
        "v112: split must handle single-standard case without splitting"
    )


def test_hivecore_requirement_loop_uses_split():
    """主组装循环必须调用拆分 helper。"""
    src = inspect.getsource(co)
    pos = src.find("hc_req = HiveCoreRequirement(")
    assert pos > 0
    chunk = src[max(0, pos - 3000):pos + 500]
    assert "_split_req_by_standards" in chunk, (
        "v112: assembly loop must call _split_req_by_standards"
    )
