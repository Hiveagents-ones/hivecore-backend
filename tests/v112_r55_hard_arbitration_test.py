"""v112 #6b: R5.5 硬仲裁兜底 + Task 6 helper 加固。"""
import inspect

from orchestration import container_orchestrator as co


def test_hard_arbitration_branch_exists():
    """R5.5 post-review 必须有硬仲裁分支，按 repo owner 强制归属。"""
    src = inspect.getsource(co)
    assert (
        "hard arbitration" in src.lower()
        or "硬仲裁" in src
    ), (
        "v112: hard arbitration branch missing from R5.5 post-review"
    )


def test_arbitration_uses_repo_layout_owner():
    src = inspect.getsource(co)
    pos = max(src.find("hard arbitration"), src.find("硬仲裁"))
    assert pos > 0
    chunk = src[pos:pos + 2500]
    assert "_repo_layout" in chunk, (
        "v112: arbitration must consult _repo_layout for the owner"
    )
    assert "winner" in chunk.lower(), (
        "v112: arbitration must assign a winner agent"
    )


def test_non_winner_plan_stripped():
    """非 winner 的 plan 必须移除冲突 file。"""
    src = inspect.getsource(co)
    pos = max(src.find("hard arbitration"), src.find("硬仲裁"))
    assert pos > 0
    chunk = src[pos:pos + 2500]
    assert (
        'st["files"] =' in chunk
        or "st['files'] =" in chunk
    ), (
        "v112: arbitration must rewrite non-winner plan files"
    )


def test_qualify_file_path_handles_dot_relative():
    """Task 6 helper 加固：./package.json 应被识别为 bare 而非 qualified。"""
    src = inspect.getsource(co)
    pos = src.find("def _qualify_file_path")
    assert pos > 0
    chunk = src[pos:pos + 1500]
    # Must normalize dot-relative paths (e.g. ./foo, ../bar) before
    # checking '/' membership
    assert (
        "lstrip" in chunk
        or "normpath" in chunk
        or "startswith" in chunk and "./" in chunk
    ), (
        "v112: _qualify_file_path must handle dot-relative paths"
    )


def test_qualify_file_path_warns_on_multi_owner():
    """Task 6 helper 加固：agent 在多 repo 的 roles 里时不能静默选首。"""
    src = inspect.getsource(co)
    pos = src.find("def _qualify_file_path")
    chunk = src[pos:pos + 1500]
    # Must detect multi-owner case (collect all matches, not just first)
    assert (
        "matching_repos" in chunk
        or "matches" in chunk
        or "len(" in chunk and "> 1" in chunk
    ), (
        "v112: _qualify_file_path must detect multi-owner agents"
    )


def test_qualify_strips_dot_slash_correctly():
    """C1 fix: ./.hidden 不应被 lstrip 字符集 mangle。"""
    from orchestration.container_orchestrator import ContainerOrchestrator
    orch = ContainerOrchestrator.__new__(ContainerOrchestrator)
    orch._repo_layout = {"frontend": ["a1"]}
    # Bare filename: should be qualified
    assert orch._qualify_file_path("a1", "package.json") == "frontend/package.json"
    # Already qualified: untouched
    assert orch._qualify_file_path("a1", "frontend/foo.tsx") == "frontend/foo.tsx"
    # ./foo: dot-prefix should be stripped, then qualified
    assert orch._qualify_file_path("a1", "./foo.tsx") == "frontend/foo.tsx"
    # ./.hidden (the C1 footgun case): leading "./" stripped to ".hidden",
    # which has no '/', so it's qualified to frontend/.hidden
    assert orch._qualify_file_path("a1", "./.hidden") == "frontend/.hidden"
    # No layout: returns bare
    orch2 = ContainerOrchestrator.__new__(ContainerOrchestrator)
    orch2._repo_layout = None
    assert orch2._qualify_file_path("a1", "package.json") == "package.json"
    # Multi-owner: returns bare with warning
    orch3 = ContainerOrchestrator.__new__(ContainerOrchestrator)
    orch3._repo_layout = {"frontend": ["a1"], "backend": ["a1"]}
    assert orch3._qualify_file_path("a1", "package.json") == "package.json"
