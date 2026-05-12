# -*- coding: utf-8 -*-
"""Prepare a sidecar agent's home volume with installed skills.

P-G.1 background
----------------
Each sidecar mounts an EmptyDir volume ``home-{i}`` at
``/home/node/.claude/``.  The orchestrator container mounts the SAME
volume at ``/workspace/_agent-homes/{agent_id}/``.  So anything the
orchestrator writes to ``/workspace/_agent-homes/{agent_id}/skills/{name}/``
is immediately visible inside the sidecar at
``/home/node/.claude/skills/{name}/`` — no shell hooks, no reload.

This module gives the orchestrator a single entry point to populate that
home volume:

- **Baked skills**: image-baked content under ``/opt/agent/skills`` and
  ``/opt/skills`` (~30 default skills).  Copied unconditionally so every
  agent gets the platform-wide baseline.
- **Dynamic skills**: project-level skills resolved per-round by the
  Manager (P-G.3 consensus).  In P-G.1 the parameter is wired but the
  registry pull is a stub — P-G.2 fills it in.

Sidecar reload is implicit: Claude Code CLI re-scans the skills
directory each time it spawns (each task = fresh subprocess), so writing
the file before the next A2A task dispatch is sufficient.
"""
from __future__ import annotations

import logging
import os
import shutil

logger = logging.getLogger(__name__)


# Default paths inside the orchestrator container.  Equivalent paths
# exist in the sidecar (same image), but the sidecar reads them via the
# shared home volume, not directly.
DEFAULT_BAKED_PATHS: list[str] = [
    "/opt/agent/skills",
    "/opt/skills",
]


def prepare_agent_home(
    *,
    agent_id: str,
    home_root: str,
    baked_paths: list[str] | None = None,
    dynamic_skills: list[str] | None = None,
) -> int:
    """Populate an agent's home volume with skills.

    Args:
        agent_id (`str`):
            The agent's identifier; only used for logging.
        home_root (`str`):
            Absolute path to the agent's home volume root as visible to
            the orchestrator container (typically
            ``/workspace/_agent-homes/{agent_id}``).  ``skills/`` will be
            created beneath it.
        baked_paths (`list[str]`, optional):
            Source directories containing image-baked skills.  Each
            top-level entry under one of these paths is treated as a
            skill and copied verbatim.  Missing paths are silently
            skipped (some images may not have ``/opt/skills``).  Defaults
            to :data:`DEFAULT_BAKED_PATHS`.
        dynamic_skills (`list[str] | None`, optional):
            Names of registry skills to pull on top of the baked set
            (P-G.3 Manager output).  In P-G.1 the registry is a stub and
            unknown names are skipped without error; P-G.2 wires the
            real OSS-backed registry.

    Returns:
        `int`:
            Number of skill directories traversed and copied to the
            target — counts both fresh installs and refreshes (overwrites
            on rerun).  Useful for logging / assertions; matches the
            number of distinct top-level dirs across all ``baked_paths``
            (sum of dynamic skills not yet implemented in P-G.1).
    """
    if baked_paths is None:
        baked_paths = DEFAULT_BAKED_PATHS

    skills_dir = os.path.join(home_root, "skills")
    os.makedirs(skills_dir, exist_ok=True)

    installed = 0

    # ---- Baked layer ----
    for src in baked_paths:
        if not os.path.isdir(src):
            logger.debug(
                "[%s] baked path %s missing, skipping",
                agent_id, src,
            )
            continue
        for entry in os.listdir(src):
            entry_src = os.path.join(src, entry)
            if not os.path.isdir(entry_src):
                # Top-level files (e.g. README.md) are ignored — only
                # full skill directories are propagated.
                continue
            entry_dst = os.path.join(skills_dir, entry)
            shutil.copytree(entry_src, entry_dst, dirs_exist_ok=True)
            installed += 1

    # ---- Dynamic layer (P-G.1 stub) ----
    # Registry resolution lives in P-G.2 (orchestration.composer.skill_registry).
    # For now we log and skip, so callers can already pass dynamic_skills
    # without breaking.
    if dynamic_skills:
        logger.info(
            "[%s] dynamic skills requested but registry is P-G.2 stub: %s",
            agent_id, dynamic_skills,
        )

    logger.info(
        "[%s] prepared home volume at %s (%d skills installed)",
        agent_id, skills_dir, installed,
    )
    return installed
