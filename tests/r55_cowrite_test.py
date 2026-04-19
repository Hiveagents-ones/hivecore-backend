# -*- coding: utf-8 -*-
"""v105 P4.12: R5.5 cowrite vs split strategy."""
import os
import tempfile


def test_decide_conflict_strategy_small_file_cowrite():
    """Small file (<100 lines) -> cowrite is fine."""
    from orchestration.container_orchestrator import (
        _decide_file_conflict_strategy,
    )
    with tempfile.TemporaryDirectory() as repo:
        fpath = os.path.join(repo, "app.tsx")
        with open(fpath, "w") as f:
            f.write("x\n" * 30)
        strategy = _decide_file_conflict_strategy(
            repo, "app.tsx", conflict_count_so_far=0,
        )
        assert strategy == "cowrite"


def test_decide_conflict_strategy_large_file_split():
    """Large file (>=300 lines) -> force split."""
    from orchestration.container_orchestrator import (
        _decide_file_conflict_strategy,
    )
    with tempfile.TemporaryDirectory() as repo:
        fpath = os.path.join(repo, "big.tsx")
        with open(fpath, "w") as f:
            f.write("x\n" * 500)
        strategy = _decide_file_conflict_strategy(
            repo, "big.tsx", conflict_count_so_far=0,
        )
        assert strategy == "split"


def test_decide_conflict_strategy_high_conflict_frequency_splits():
    """Same file re-conflicted >=3 times -> force split regardless of size."""
    from orchestration.container_orchestrator import (
        _decide_file_conflict_strategy,
    )
    with tempfile.TemporaryDirectory() as repo:
        fpath = os.path.join(repo, "small.tsx")
        with open(fpath, "w") as f:
            f.write("x\n" * 30)
        strategy = _decide_file_conflict_strategy(
            repo, "small.tsx", conflict_count_so_far=3,
        )
        assert strategy == "split"


def test_decide_conflict_strategy_missing_file_defaults_cowrite():
    """File doesn't exist yet (new file conflict) -> cowrite default."""
    from orchestration.container_orchestrator import (
        _decide_file_conflict_strategy,
    )
    with tempfile.TemporaryDirectory() as repo:
        strategy = _decide_file_conflict_strategy(
            repo, "does-not-exist.tsx", conflict_count_so_far=0,
        )
        assert strategy == "cowrite"


def test_decide_conflict_strategy_exactly_300_lines_splits():
    """Boundary: exactly 300 lines -> split."""
    from orchestration.container_orchestrator import (
        _decide_file_conflict_strategy,
    )
    with tempfile.TemporaryDirectory() as repo:
        fpath = os.path.join(repo, "edge.tsx")
        with open(fpath, "w") as f:
            f.write("x\n" * 300)
        strategy = _decide_file_conflict_strategy(
            repo, "edge.tsx", conflict_count_so_far=0,
        )
        assert strategy == "split"


def test_decide_conflict_strategy_freq_2_cowrite_still_allowed():
    """Boundary: 2 prior conflicts on small file -> still cowrite."""
    from orchestration.container_orchestrator import (
        _decide_file_conflict_strategy,
    )
    with tempfile.TemporaryDirectory() as repo:
        fpath = os.path.join(repo, "small2.tsx")
        with open(fpath, "w") as f:
            f.write("x\n" * 30)
        strategy = _decide_file_conflict_strategy(
            repo, "small2.tsx", conflict_count_so_far=2,
        )
        assert strategy == "cowrite"
