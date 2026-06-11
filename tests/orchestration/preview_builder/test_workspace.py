"""Workspace lifecycle tests (Phase C Task 8)."""
import os
import shutil
import pytest


def test_create_workspace_returns_unique_path(tmp_path):
    from orchestration.preview_builder.workspace import create_workspace

    p1 = create_workspace(parent=str(tmp_path))
    p2 = create_workspace(parent=str(tmp_path))

    assert p1 != p2
    assert os.path.isdir(p1)
    assert os.path.isdir(p2)
    # subdirs created
    assert os.path.isdir(os.path.join(p1, 'materials'))
    assert os.path.isdir(os.path.join(p1, 'skill'))
    assert os.path.isdir(os.path.join(p1, 'iteration-1'))


def test_write_skill_md_creates_file(tmp_path):
    from orchestration.preview_builder.workspace import (
        create_workspace, write_skill_md,
    )
    ws = create_workspace(parent=str(tmp_path))
    write_skill_md(ws, '---\nname: test\n---\n# Body')
    p = os.path.join(ws, 'skill', 'SKILL.md')
    assert os.path.isfile(p)
    with open(p) as f:
        assert f.read() == '---\nname: test\n---\n# Body'


def test_cleanup_workspace_removes_dir(tmp_path):
    from orchestration.preview_builder.workspace import (
        create_workspace, cleanup_workspace,
    )
    ws = create_workspace(parent=str(tmp_path))
    assert os.path.isdir(ws)
    cleanup_workspace(ws)
    assert not os.path.isdir(ws)


def test_cleanup_workspace_idempotent(tmp_path):
    from orchestration.preview_builder.workspace import cleanup_workspace
    # cleanup nonexistent path must not raise
    cleanup_workspace(os.path.join(str(tmp_path), 'nope'))
