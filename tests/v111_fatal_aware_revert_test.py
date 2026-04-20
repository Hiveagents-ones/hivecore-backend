# -*- coding: utf-8 -*-
"""v111 — fatal-aware regression revert tests."""
import inspect

from orchestration import _acceptance, container_orchestrator as co


def test_submit_score_schema_has_fatal_files():
    """submit_score tool schema must include fatal_files: array."""
    src = inspect.getsource(_acceptance)
    # The submit_score tool definition lives near 'name': 'submit_score'
    pos = src.find('"name": "submit_score"')
    assert pos > 0, "submit_score tool not found"
    # Within ~3000 chars after submit_score declaration, fatal_files
    # should be defined as a property.
    chunk = src[pos:pos + 5000]
    assert '"fatal_files"' in chunk, (
        "v111: submit_score schema must add fatal_files property"
    )
    assert '"type": "array"' in chunk, (
        "v111: fatal_files must be array type"
    )


def test_scoring_prompt_mentions_fatal_files():
    """scoring_prompt must instruct LLM about fatal_files semantics."""
    src = inspect.getsource(_acceptance)
    # scoring_prompt = ( ... ) lives around line 3463
    pos = src.find("scoring_prompt = (")
    assert pos > 0
    # Look forward up to 4000 chars for the fatal_files guide
    chunk = src[pos:pos + 4000]
    assert "fatal_files" in chunk, (
        "v111: scoring_prompt missing fatal_files guidance"
    )
    # Should warn about not over-listing
    assert ("少数文件" in chunk or "1-3" in chunk), (
        "v111: scoring_prompt missing 'few files' guidance"
    )


def test_selective_revert_when_fatal_files_set():
    """container_orchestrator regression branch must check fatal_files."""
    src = inspect.getsource(co)
    # The new selective branch should iterate fatal_files and call
    # `git checkout best -- {fpath}` (templated string)
    assert 'fatal_files = acceptance.get("fatal_files"' in src, (
        "v111: regression handler must read fatal_files"
    )
    # Per-file checkout uses fpath variable (template arg of subprocess)
    assert '"git", "checkout", "best", "--", fpath' in src, (
        "v111: per-file revert via git checkout best -- fpath missing"
    )


def test_global_revert_fallback_when_empty():
    """When fatal_files is empty/missing, must fall back to global revert."""
    src = inspect.getsource(co)
    # Original 'git checkout best -- .' (the dot, full revert) must still
    # exist in the fallback branch
    assert '"git", "checkout", "best", "--", "."' in src, (
        "v111: full-revert fallback (checkout best -- .) must remain"
    )


def test_sanity_cap_branch_present():
    """The selective branch must guard against fatal_files > 10."""
    src = inspect.getsource(co)
    # Either a `len(fatal_files) <= 10` or `> 10` check must be present
    assert ("len(fatal_files) <= 10" in src
            or "len(fatal_files) > 10" in src), (
        "v111: missing sanity cap on fatal_files length"
    )


def test_selective_revert_logs_v111_marker():
    """Selective revert must log a [v111] marker for observability."""
    src = inspect.getsource(co)
    assert "[v111]" in src, (
        "v111: selective revert path missing [v111] log marker"
    )


def test_selective_branch_iterates_sub_repos():
    """v111 fix: per-file checkout must run inside each sub-repo
    (iter_repo_dirs), not at clone_dir root, so multi-repo agents
    actually see the revert."""
    src = inspect.getsource(co)
    # Find the selective branch
    pos = src.find("Selective revert: %d fatal_files")
    assert pos > 0, "selective branch log not found"
    chunk = src[pos:pos + 5000]
    # Must iterate iter_repo_dirs in selective branch
    assert "iter_repo_dirs" in chunk, (
        "v111 fix: selective branch must use iter_repo_dirs "
        "for multi-repo support"
    )
    # Must guard empty commits via `git diff --cached --quiet`
    # (tokens may be split across lines in subprocess list form).
    assert '"diff", "--cached"' in chunk or "diff --cached" in chunk, (
        "v111 fix: must check for staged changes before commit "
        "to avoid empty commits in untouched sub-repos"
    )


def test_selective_branch_strips_repo_prefix():
    """v111 fix: fpath like 'frontend/src/x.css' must strip
    'frontend/' prefix when checkout runs in frontend/ sub-repo."""
    src = inspect.getsource(co)
    pos = src.find("Selective revert: %d fatal_files")
    assert pos > 0
    chunk = src[pos:pos + 5000]
    # Look for prefix-stripping pattern
    assert "startswith(prefix)" in chunk or "fpath[len(prefix):" in chunk, (
        "v111 fix: must strip repo prefix from fatal_files paths "
        "before per-sub-repo checkout"
    )
