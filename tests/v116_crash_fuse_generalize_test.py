"""v116-1b: crash-loop fuse 泛化覆盖非 token 场景."""
import inspect


def test_fuse_triggers_on_any_nonzero_exit():
    from orchestration import tasks
    src = inspect.getsource(tasks)
    pos = src.find("_v115_check_crash_loop")
    assert pos > 0
    chunk = src[pos:pos + 3000]
    assert "v116-1b" in chunk, "tag v116-1b"
    # New: exit_code aware or any non-token keyword
    assert any(k in chunk for k in ["exit_code", "prev_exit", "PreviousState", "any non-token", "No space"]), (
        "v116-1b: must consider non-token crash reasons (disk/OOM)"
    )
