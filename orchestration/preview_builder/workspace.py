"""Workspace lifecycle for unified_skill_pipeline (P-G.5 Stage 3).

A workspace is a temp directory the Claude Code agent runs in. Layout:

    workspace/
        materials/           # mode=create: user-uploaded materials
        skill/SKILL.md       # mode=evaluate: input skill being tested
        iteration-1/         # agent writes test outputs here
            eval-N/{with_skill,without_skill}/outputs/...
        benchmark.json       # agent writes via scripts.aggregate_benchmark
        review.html          # agent writes via eval-viewer --static
"""
import os
import shutil
import tempfile
import uuid


def create_workspace(*, parent: str | None = None) -> str:
    """Create a fresh workspace directory with required subdirs.

    Args:
        parent (`str | None`, optional):
            Optional parent dir. Defaults to system temp.

    Returns:
        `str`:
            Absolute path to the new workspace.
    """
    parent = parent or tempfile.gettempdir()
    ws = os.path.join(parent, f"preview-build-{uuid.uuid4().hex}")
    os.makedirs(ws, exist_ok=False)
    for sub in ("materials", "skill", "iteration-1"):
        os.makedirs(os.path.join(ws, sub), exist_ok=False)
    return ws


def write_skill_md(workspace: str, skill_md_body: str) -> str:
    """Write SKILL.md into workspace/skill/SKILL.md.

    Args:
        workspace (`str`):
            Absolute path to the workspace directory.
        skill_md_body (`str`):
            Content to write into SKILL.md.

    Returns:
        `str`:
            Absolute path to the written file.
    """
    p = os.path.join(workspace, "skill", "SKILL.md")
    with open(p, "w", encoding="utf-8") as f:
        f.write(skill_md_body)
    return p


def cleanup_workspace(workspace: str) -> None:
    """Remove the workspace directory. Idempotent — no error if missing.

    Args:
        workspace (`str`):
            Absolute path to the workspace directory to remove.
    """
    shutil.rmtree(workspace, ignore_errors=True)
