"""v112 #1: scaffold clone 必须按 _repo_layout 限制到 owner repo。"""
import inspect

from orchestration import container_orchestrator as co


def test_scaffold_call_passes_repos_by_layout():
    """scaffold 的 create_agent_clone 必须传 repos 参数，按 layout 过滤。"""
    src = inspect.getsource(co)
    # Locate the scaffold_dir assignment near 7225-7229
    pos = src.find("# Start scaffold agent")
    assert pos > 0, "scaffold agent start section not found"
    chunk = src[pos:pos + 1500]
    assert "scaffold_repos" in chunk, (
        "v112: scaffold_repos variable must be computed from _repo_layout"
    )
    assert "repos=scaffold_repos" in chunk, (
        "v112: create_agent_clone must be called with repos=scaffold_repos"
    )


def test_scaffold_repos_respects_layout():
    """scaffold_repos 计算必须同时检查 role in roles 和 agent_id in roles。"""
    src = inspect.getsource(co)
    pos = src.find("# Start scaffold agent")
    assert pos > 0
    chunk = src[pos:pos + 1500]
    assert "self._repo_layout" in chunk, (
        "v112: scaffold_repos must reference self._repo_layout"
    )
    # Same filter semantics as the main agent clone path
    assert (
        "in roles or agent_id in roles" in chunk
        or "or not roles" in chunk
    ), (
        "v112: scaffold_repos must reuse the role/aid matching semantics"
    )


def test_scaffold_fallback_when_no_layout():
    """_repo_layout 为 None 时 scaffold_repos 保持 None（单 repo 模式）。"""
    src = inspect.getsource(co)
    pos = src.find("# Start scaffold agent")
    chunk = src[pos:pos + 1500]
    # A None fallback must exist so single-repo mode continues to work
    assert "scaffold_repos = None" in chunk, (
        "v112: scaffold_repos must default to None for single-repo mode"
    )
