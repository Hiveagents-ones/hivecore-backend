"""v109 B — unit tests for R5.5 grant_repo_access sync helper."""

from unittest.mock import MagicMock

from orchestration.container_orchestrator import _grant_repos_for_plan
from orchestration.workspace_manager import WorkspaceManager


def _mock_workspace():
    ws = MagicMock()
    ws.grant_repo_access = MagicMock(return_value=True)
    return ws


def test_grant_parses_repo_prefix():
    """Files under frontend/ should trigger grant_repo_access('frontend', ...)."""
    ws = _mock_workspace()
    _grant_repos_for_plan(
        ws, "Agent-1", ["frontend/src/x.css", "frontend/src/y.tsx"],
    )
    ws.grant_repo_access.assert_called_once_with("frontend", "Agent-1")


def test_grant_dedupes_multi_files_per_repo():
    """10 files all under frontend/ should produce exactly 1 call."""
    ws = _mock_workspace()
    _grant_repos_for_plan(
        ws, "Agent-1",
        [f"frontend/src/file-{i}.tsx" for i in range(10)],
    )
    assert ws.grant_repo_access.call_count == 1
    ws.grant_repo_access.assert_called_with("frontend", "Agent-1")


def test_grant_multi_repo_plan():
    """Files split across frontend/ and backend/ should produce 2 calls."""
    ws = _mock_workspace()
    _grant_repos_for_plan(
        ws, "Agent-2",
        ["frontend/x.tsx", "backend/y.py", "backend/z.py"],
    )
    calls = {c.args for c in ws.grant_repo_access.call_args_list}
    assert calls == {
        ("frontend", "Agent-2"),
        ("backend", "Agent-2"),
    }, f"unexpected calls: {calls}"


def test_grant_skips_paths_without_slash():
    """Top-level files (no repo prefix) should be ignored."""
    ws = _mock_workspace()
    _grant_repos_for_plan(ws, "Agent-3", ["README.md", "LICENSE"])
    ws.grant_repo_access.assert_not_called()


def test_grant_skips_empty_list():
    """Empty estimated_files → no-op."""
    ws = _mock_workspace()
    _grant_repos_for_plan(ws, "Agent-4", [])
    ws.grant_repo_access.assert_not_called()


def test_grant_repo_access_public_wrapper_exists():
    """WorkspaceManager must expose grant_repo_access as a public API
    so ContainerOrchestrator can call it without reaching into _update_repo_access."""
    assert hasattr(WorkspaceManager, "grant_repo_access")
    assert callable(getattr(WorkspaceManager, "grant_repo_access"))


def test_grant_continues_on_single_repo_exception():
    """If grant_repo_access raises for one repo, other repos
    still get granted (best-effort per-repo)."""
    from unittest.mock import MagicMock
    from orchestration.container_orchestrator import (
        _grant_repos_for_plan,
    )

    ws = MagicMock()
    # first call raises, second succeeds
    def side_effect(repo, agent):
        if repo == "backend":
            raise IOError("disk full")
        return True
    ws.grant_repo_access = MagicMock(side_effect=side_effect)
    # should not crash even though backend grant raises
    _grant_repos_for_plan(
        ws, "Agent-X",
        ["backend/server.py", "frontend/app.tsx"],
    )
    # both repos attempted
    attempted = {c.args[0] for c in ws.grant_repo_access.call_args_list}
    assert attempted == {"backend", "frontend"}


def test_grant_normalizes_leading_slash_and_backslash():
    from unittest.mock import MagicMock
    from orchestration.container_orchestrator import (
        _grant_repos_for_plan,
    )

    ws = MagicMock()
    ws.grant_repo_access = MagicMock(return_value=True)
    _grant_repos_for_plan(
        ws, "Agent-Y",
        ["/frontend/x.css", "backend\\server.py"],
    )
    attempted = {c.args[0] for c in ws.grant_repo_access.call_args_list}
    assert attempted == {"frontend", "backend"}


def test_grant_skips_unknown_repo_quietly():
    """When grant_repo_access returns False (unknown repo), no log
    claims success and no exception raised."""
    from unittest.mock import MagicMock
    from orchestration.container_orchestrator import (
        _grant_repos_for_plan,
    )

    ws = MagicMock()
    ws.grant_repo_access = MagicMock(return_value=False)
    # should run to completion, no exception
    _grant_repos_for_plan(
        ws, "Agent-Z", ["shared/utils.py"],
    )
    ws.grant_repo_access.assert_called_once_with("shared", "Agent-Z")
