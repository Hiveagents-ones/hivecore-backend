# -*- coding: utf-8 -*-
"""Prepare a sidecar agent's home volume with installed skills.

Background
----------
Each sidecar mounts an EmptyDir volume ``home-{i}`` at
``/home/node/.claude/``.  The orchestrator container mounts the SAME
volume at ``/workspace/_agent-homes/{agent_id}/``.  So anything the
orchestrator writes to ``/workspace/_agent-homes/{agent_id}/skills/{name}/``
is immediately visible inside the sidecar at
``/home/node/.claude/skills/{name}/`` — no shell hooks, no reload.

This module gives the orchestrator a single entry point to populate that
home volume:

- **Baked layer** (P-G.1): image-baked content under ``/opt/agent/skills``
  and ``/opt/skills`` (~30 default skills).  Copied unconditionally so
  every agent gets the platform-wide baseline.
- **Dynamic layer** (P-G.2): project-level skills resolved from the OSS-
  backed ``SkillRelease`` registry via
  ``orchestration.composer.skill_registry.install_skill_bundle``.  Each
  skill is fetched and extracted on top of the baked baseline.
- **P-G.3 (Manager consensus)**: the Manager decides which skill names go
  into ``dynamic_skills``; this module only executes the install.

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
) -> dict:
    """Populate an agent's home volume with skills.

    Composes:
      - **Baked layer** (P-G.1): image-baked skill directories under
        ``baked_paths`` (defaults to ``DEFAULT_BAKED_PATHS``). Always
        copied as the platform-wide baseline.
      - **Dynamic layer** (P-G.2): names of skills registered in
        ``SkillRelease`` to be pulled from OSS and extracted on top.
        Resolved per-round by the Manager (P-G.3 consensus integration).

    Args:
        agent_id (`str`):
            The agent's identifier; used for logging.
        home_root (`str`):
            Absolute path to the agent's home volume root.
        baked_paths (`list[str] | None`, optional):
            Source dirs containing image-baked skills. Missing paths
            are silently skipped. Defaults to :data:`DEFAULT_BAKED_PATHS`.
        dynamic_skills (`list[str] | None`, optional):
            Names of registry skills to install on top of the baked
            baseline. Each entry resolves to the current production
            ``SkillRelease`` for that name. Unknown names go into
            ``missing_skills``; install errors go into ``failed_skills``;
            neither aborts the call.

    Returns:
        `dict` with keys:
          - ``installed_count`` (int): total skills copied/extracted
            (baked + successful dynamic).
          - ``missing_skills`` (list[str]): dynamic skill names with no
            current SkillRelease row in the requested tier.
          - ``failed_skills`` (list[str]): dynamic skill names that
            raised during fetch/extract (OSS error, corrupt tarball,
            etc.). Distinct from ``missing_skills`` so callers can tell
            "未注册" from "注册了但拉不到".
    """
    if baked_paths is None:
        baked_paths = DEFAULT_BAKED_PATHS

    skills_dir = os.path.join(home_root, "skills")
    os.makedirs(skills_dir, exist_ok=True)

    installed = 0

    # ---- Baked layer (P-G.1) ----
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

    # ---- Dynamic layer (P-G.2) ----
    missing: list[str] = []
    failed: list[str] = []

    if dynamic_skills:
        import orchestration.composer.skill_registry as _skill_registry
        for sname in dynamic_skills:
            try:
                ok = _skill_registry.install_skill_bundle(
                    name=sname, dest_dir=skills_dir, tier="production",
                )
            except Exception:
                logger.exception(
                    "[%s] dynamic skill %s install raised; recording in failed",
                    agent_id, sname,
                )
                failed.append(sname)
                continue
            if ok:
                installed += 1
                logger.info(
                    "[%s] dynamic skill %s installed", agent_id, sname,
                )
            else:
                logger.warning(
                    "[%s] dynamic skill %s not registered; recording in missing",
                    agent_id, sname,
                )
                missing.append(sname)

    logger.info(
        "[%s] prepared home at %s (%d installed, %d missing, %d failed)",
        agent_id, skills_dir, installed, len(missing), len(failed),
    )
    return {
        "installed_count": installed,
        "missing_skills": missing,
        "failed_skills": failed,
    }
