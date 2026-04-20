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


def test_split_helper_behavioral_boundaries():
    """直接调用 helper 验证 boundary 行为。"""
    from orchestration.container_orchestrator import _split_req_by_standards as f

    # Empty standards → original
    assert f("req-1", "X", []) == [("req-1", "X", "")]

    # 1 valid string standard → original with joined text
    assert f("req-1", "X", ["only"]) == [("req-1", "X", "only")]

    # 1 dict standard
    assert f("req-1", "X", [{"content": "only"}]) == [("req-1", "X", "only")]

    # Whitespace-only filtered → falls to ≤1 case
    assert f("req-1", "X", ["", "   ", "  "]) == [("req-1", "X", "")]

    # 3 standards → a/b/c
    out = f("req-2", "Y", ["a", "b", "c"])
    assert [t[0] for t in out] == ["req-2.a", "req-2.b", "req-2.c"]
    assert [t[2] for t in out] == ["a", "b", "c"]

    # 27 standards (boundary): a-z then 1
    standards = [f"std{i}" for i in range(27)]
    out = f("req-3", "Z", standards)
    assert out[0][0] == "req-3.a"
    assert out[25][0] == "req-3.z"
    assert out[26][0] == "req-3.1"  # 26 - 25 = 1

    # 28 standards: ... z, 1, 2
    out = f("req-4", "W", [f"std{i}" for i in range(28)])
    assert out[27][0] == "req-4.2"

    # Mixed dict/str/whitespace
    out = f("req-5", "V", [{"content": "x"}, "y", "  ", {"content": ""}])
    assert [t[0] for t in out] == ["req-5.a", "req-5.b"]
    assert [t[2] for t in out] == ["x", "y"]
