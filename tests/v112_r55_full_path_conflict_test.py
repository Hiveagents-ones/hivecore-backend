"""v112 #6a: R5.5 conflict detection 用 full path。"""
import inspect

from orchestration import container_orchestrator as co


def test_qualify_file_path_exists():
    """必须有 _qualify_file_path helper 把 bare filename 补上 repo prefix。"""
    src = inspect.getsource(co)
    assert "_qualify_file_path" in src, (
        "v112: must define _qualify_file_path helper"
    )


def test_qualify_adds_repo_prefix_for_bare_filename():
    """_qualify_file_path 对无 '/' 的 filename 补 repo prefix。"""
    src = inspect.getsource(co)
    pos = src.find("def _qualify_file_path")
    assert pos > 0
    chunk = src[pos:pos + 1200]
    assert '"/" in' in chunk or "'/' in" in chunk, (
        "v112: _qualify_file_path must check for '/' in the filename"
    )
    assert "_repo_layout" in chunk, (
        "v112: _qualify_file_path must use self._repo_layout to resolve"
    )


def test_conflict_detection_uses_qualified_path():
    """all_plan_files 必须以 qualified path 作 key。"""
    src = inspect.getsource(co)
    pos = src.find("all_plan_files: dict[str, list[str]] = {}")
    assert pos > 0
    chunk = src[pos:pos + 800]
    assert "_qualify_file_path" in chunk, (
        "v112: conflict detection must call _qualify_file_path"
    )
