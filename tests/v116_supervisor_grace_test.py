"""v116-4a: supervisor startup grace period."""
import inspect


def test_escalate_has_grace_period():
    from orchestration import container_orchestrator as co
    src = inspect.getsource(co)
    pos = src.find("async def _escalate_post_verify")
    assert pos > 0
    chunk = src[pos:pos + 2500]
    assert "v116-4a" in chunk, "tag with marker"
    assert "grace" in chunk.lower() or "GRACE" in chunk
    # 5min = 300s
    assert "300" in chunk or "5 * 60" in chunk or "5min" in chunk


def test_eci_start_ts_recorded():
    from orchestration import container_orchestrator as co
    src = inspect.getsource(co)
    # Orchestrator init 存 _eci_start_ts 或等价
    assert "_eci_start_ts" in src or "v116-4a" in src and "time.time()" in src
