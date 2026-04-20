"""v112 #3: revert 后 package.json 变更自动 npm ci / pnpm install。"""
import inspect

from orchestration import container_orchestrator as co


def test_reinstall_helper_exists():
    """新增 _reinstall_if_package_json_changed helper 必须存在。"""
    src = inspect.getsource(co)
    assert "_reinstall_if_package_json_changed" in src, (
        "v112: must define _reinstall_if_package_json_changed helper"
    )


def test_helper_checks_package_json_diff():
    """helper 必须用 git diff 检查 package.json / lock file 是否变化。"""
    src = inspect.getsource(co)
    pos_body = src.find("def _reinstall_if_package_json_changed")
    assert pos_body > 0
    chunk = src[pos_body:pos_body + 2500]
    assert 'package.json' in chunk, (
        "v112: helper must check package.json"
    )
    assert (
        "package-lock.json" in chunk
        or "pnpm-lock.yaml" in chunk
    ), "v112: helper must check lock files"
    assert "git" in chunk and "diff" in chunk, (
        "v112: helper must use git diff to detect changes"
    )


def test_helper_runs_npm_or_pnpm_install():
    """helper 必须调用 npm ci 或 pnpm install。"""
    src = inspect.getsource(co)
    pos = src.find("def _reinstall_if_package_json_changed")
    assert pos > 0
    chunk = src[pos:pos + 2500]
    assert 'npm' in chunk and 'ci' in chunk, (
        "v112: helper must call npm ci"
    )
    assert 'pnpm' in chunk, (
        "v112: helper must support pnpm install"
    )


def test_regression_branch_calls_reinstall():
    """regression branch 的 selective 和 fallback 两条路径都要调 helper。"""
    src = inspect.getsource(co)
    pos = src.find("elif round_num > 1 and score < _best_score")
    assert pos > 0, "regression branch not found"
    chunk = src[pos:pos + 8000]
    calls = chunk.count("_reinstall_if_package_json_changed(")
    assert calls >= 2, (
        f"v112: regression branch must call helper in selective + "
        f"fallback paths (found {calls})"
    )
