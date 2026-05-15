"""Test B+ T6: regression revert falls back to glob match when
git grep finds no tracked files in best.

Background: 7307377b R3 实证 — regression 检测到 req-3409.c /
req-3411.c 出现新失败, 但 git grep -l <hint> best 找不到任何
tracked file → 日志 'Hints extracted but no matching tracked
files in best for N regressed reqs' → 无法回滚, R3 引入回归.

Fix: hint 没找到 tracked file 时, 用 req 的 files_hint glob
模式做 fallback 匹配 (只在原逻辑 empty 时触发, 不替换).
"""
import os
import tempfile


def test_glob_match_files_hint():
    """files_hint 命中: 返回相对路径列表."""
    from orchestration.container_orchestrator import _glob_match_in_workspace

    with tempfile.TemporaryDirectory() as wd:
        os.makedirs(os.path.join(wd, "frontend", "src", "pages"))
        open(os.path.join(wd, "frontend", "src", "pages", "Product.tsx"), "w").close()
        open(os.path.join(wd, "frontend", "src", "pages", "ProductDetail.tsx"), "w").close()
        open(os.path.join(wd, "README.md"), "w").close()

        result = _glob_match_in_workspace(
            wd, ["frontend/src/pages/Product*.tsx"], set(),
        )
        assert sorted(result) == [
            "frontend/src/pages/Product.tsx",
            "frontend/src/pages/ProductDetail.tsx",
        ]


def test_glob_empty_when_no_match():
    """无匹配: 返回空列表 (不抛)."""
    from orchestration.container_orchestrator import _glob_match_in_workspace

    with tempfile.TemporaryDirectory() as wd:
        result = _glob_match_in_workspace(
            wd, ["**/*.nonexistent"], set(),
        )
        assert result == []


def test_glob_rejects_path_traversal():
    """安全: ../ 模式必须被拒, 不能跳出 workspace."""
    from orchestration.container_orchestrator import _glob_match_in_workspace

    with tempfile.TemporaryDirectory() as wd:
        result = _glob_match_in_workspace(
            wd, ["../../etc/*"], set(),
        )
        assert result == []


def test_glob_nonexistent_workspace():
    """wd 不存在: 不崩, 返回空."""
    from orchestration.container_orchestrator import _glob_match_in_workspace

    result = _glob_match_in_workspace(
        "/nonexistent/path", ["**/*.py"], set(),
    )
    assert result == []
