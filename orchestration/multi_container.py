# -*- coding: utf-8 -*-
"""Multi-container ECI ContainerGroup configuration builder.

Constructs the Volume and Container definitions for a ContainerGroup that
runs one orchestrator container alongside N agent sidecar containers.

Volume layout
-------------
- ``repos``   (EmptyDir) — bare git repos; mounted by orchestrator only.
- ``shared``  (EmptyDir) — inter-agent shared directory; mounted by all containers.
- ``logs``    (EmptyDir) — agent log files; agents write, orchestrator reads/uploads.
- ``ws-{i}``  (EmptyDir) — per-agent workspace; orchestrator writes, agent reads/writes.
- ``home-{i}``(EmptyDir) — per-agent ``/home/node/.claude``; orchestrator writes skills,
                            agent reads.

Orchestrator mounts
-------------------
- ``repos``    → ``/workspace/repos/``
- ``shared``   → ``/workspace/shared/``
- ``ws-{i}``   → ``/workspace/agent-{agent_id}/``
- ``home-{i}`` → ``/workspace/_agent-homes/{agent_id}/``

Agent-{i} mounts
----------------
- ``ws-{i}``   → ``/workspace/``
- ``shared``   → ``/shared/``
- ``home-{i}`` → ``/home/node/.claude/``

Note: Agents do **not** mount ``repos``.  They access bare repos via
``git://localhost:9418/`` (git daemon running on the orchestrator).

Agent ports: ``48001 + i`` (agent-0 → 8001, agent-1 → 8002, …).
"""
from __future__ import annotations

import json
from typing import Any


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def build_multi_container_group(
    *,
    agent_configs: list[dict[str, Any]],
    orchestrator_image: str,
    agent_image: str = "",
    orchestrator_env: dict[str, str],
    agent_base_env: dict[str, str],
    orchestrator_cpu: float = 4.0,
    orchestrator_memory: float = 8.0,
    agent_cpu: float = 2.0,
    # Bumped from 4 GiB → 8 GiB: v97 round 1a5b64c9 showed npm run build
    # being OOM-killed ~20 times in a row during R3/R4 frontend fix-
    # verify-deliver. Vite production build of 150+ files needs ~4-6
    # GB RSS, and with node_modules + ancillary processes 4 GB caps
    # too low. 8 GiB leaves headroom without exceeding the 24 GiB ECI
    # instance budget (orchestrator 8 + 3 agents × 8 = 32 → instance
    # autoscales).
    agent_memory: float = 8.0,
) -> dict[str, Any]:
    """Build ECI Volume + Container configuration for a multi-container group.

    All containers use the same image (``orchestrator_image``) but with
    different startup commands.  The orchestrator runs
    ``/opt/orchestrator/start.sh`` while agent sidecars run
    ``/opt/agent/start.sh``.  This ensures code version consistency and
    allows a single ``CODE_BUNDLE_URL`` hot update to cover both roles.

    If ``agent_image`` is provided it is used for agent containers instead
    (useful for testing or when a lighter agent image is available).

    Args:
        agent_configs (`list[dict[str, Any]]`):
            List of per-agent configuration dicts.  Each dict must contain
            at least ``agent_id`` (``str``) and ``role`` (``str``).
        orchestrator_image (`str`):
            Full container image URL.  Used for both orchestrator and
            agent containers unless ``agent_image`` is specified.
        agent_image (`str`, optional):
            Override image for agent containers.  Defaults to
            ``orchestrator_image`` (recommended).
        orchestrator_env (`dict[str, str]`):
            Base environment variables injected into the orchestrator.
            ``AGENT_SIDECAR_MODE`` and ``AGENT_SIDECAR_MAP`` are appended
            automatically.
        agent_base_env (`dict[str, str]`):
            Base environment variables injected into every agent container.
            Per-agent vars (``AGENT_ID``, ``AGENT_ROLE``, ``A2A_PORT``,
            ``WORKSPACE_DIR``) are appended automatically.
        orchestrator_cpu (`float`, optional):
            vCPU allocation for the orchestrator container.  Defaults to 4.0.
        orchestrator_memory (`float`, optional):
            Memory (GiB) for the orchestrator container.  Defaults to 8.0.
        agent_cpu (`float`, optional):
            vCPU allocation per agent container.  Defaults to 2.0.
        agent_memory (`float`, optional):
            Memory (GiB) per agent container.  Defaults to 4.0.

    Returns:
        `dict[str, Any]`:
            A dict with two keys:

            - ``"volumes"``: list of
              ``CreateContainerGroupRequestVolume`` instances.
            - ``"containers"``: list of
              ``CreateContainerGroupRequestContainer`` instances
              (orchestrator first, then agents in order).
    """
    volumes = _build_volumes(agent_configs)
    orchestrator = _build_orchestrator_container(
        agent_configs=agent_configs,
        image=orchestrator_image,
        env=orchestrator_env,
        cpu=orchestrator_cpu,
        memory=orchestrator_memory,
    )
    effective_agent_image = agent_image or orchestrator_image
    agents = [
        _build_agent_container(
            index=i,
            agent_id=cfg["agent_id"],
            role=cfg["role"],
            template=cfg.get("template", ""),
            persona=cfg.get("persona", ""),
            persona_body=cfg.get("persona_body", ""),
            image=effective_agent_image,
            base_env=agent_base_env,
            cpu=agent_cpu,
            memory=agent_memory,
        )
        for i, cfg in enumerate(agent_configs)
    ]
    return {
        "volumes": volumes,
        "containers": [orchestrator, *agents],
        "total_vcpu": orchestrator_cpu + len(agent_configs) * agent_cpu,
        "total_memory_gb": (
            orchestrator_memory + len(agent_configs) * agent_memory
        ),
    }


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _build_volumes(agent_configs: list[dict[str, Any]]):
    """Create all EmptyDir volumes for the ContainerGroup.

    Args:
        agent_configs (`list[dict[str, Any]]`):
            List of agent config dicts (only length is needed).

    Returns:
        `list[CreateContainerGroupRequestVolume]`:
            One ``repos`` + one ``shared`` + N ``ws-{i}`` + N ``home-{i}``.
    """
    from alibabacloud_eci20180808.models import (
        CreateContainerGroupRequestVolume as Volume,
        CreateContainerGroupRequestVolumeEmptyDirVolume as EmptyDirVolume,
    )

    def _emptydir(name: str) -> Volume:
        return Volume(
            name=name,
            type="EmptyDirVolume",
            empty_dir_volume=EmptyDirVolume(),
        )

    volumes = [
        _emptydir("repos"),
        _emptydir("shared"),
        _emptydir("logs"),
    ]
    for i in range(len(agent_configs)):
        volumes.append(_emptydir(f"ws-{i}"))
        volumes.append(_emptydir(f"home-{i}"))
    return volumes


def _build_orchestrator_container(
    *,
    agent_configs: list[dict[str, Any]],
    image: str,
    env: dict[str, str],
    cpu: float,
    memory: float,
):
    """Build the orchestrator ``CreateContainerGroupRequestContainer``.

    Args:
        agent_configs (`list[dict[str, Any]]`):
            List of agent config dicts used to build mounts and sidecar map.
        image (`str`):
            Full container image URL.
        env (`dict[str, str]`):
            Base env vars; sidecar-specific vars are appended.
        cpu (`float`):
            vCPU allocation.
        memory (`float`):
            Memory (GiB).

    Returns:
        `CreateContainerGroupRequestContainer`:
            Fully configured orchestrator container definition.
    """
    from alibabacloud_eci20180808.models import (
        CreateContainerGroupRequestContainer as Container,
        CreateContainerGroupRequestContainerEnvironmentVar as EnvVar,
        CreateContainerGroupRequestContainerVolumeMount as VolumeMount,
    )

    # ---- Mounts ----
    mounts = [
        VolumeMount(name="repos", mount_path="/workspace/repos/"),
        VolumeMount(name="shared", mount_path="/workspace/shared/"),
        VolumeMount(name="logs", mount_path="/workspace/_logs/"),
    ]
    for i, cfg in enumerate(agent_configs):
        agent_id = cfg["agent_id"]
        mounts.append(
            VolumeMount(
                name=f"ws-{i}",
                mount_path=f"/workspace/agent-{agent_id}",
            )
        )
        mounts.append(
            VolumeMount(
                name=f"home-{i}",
                mount_path=f"/workspace/_agent-homes/{agent_id}",
            )
        )

    # ---- Sidecar map ----
    sidecar_map: dict[str, Any] = {}
    for i, cfg in enumerate(agent_configs):
        agent_id = cfg["agent_id"]
        sidecar_map[agent_id] = {
            "port": 48001 + i,
            "role": cfg["role"],
            "index": i,
            "ws_mount": f"/workspace/agent-{agent_id}",
            "home_mount": f"/workspace/_agent-homes/{agent_id}",
        }

    # ---- Env vars ----
    merged_env = {**env, "AGENT_SIDECAR_MODE": "true", "AGENT_SIDECAR_MAP": json.dumps(sidecar_map)}
    env_vars = [EnvVar(key=k, value=v) for k, v in merged_env.items()]

    return Container(
        name="orchestrator",
        image=image,
        image_pull_policy="Always",
        volume_mount=mounts,
        environment_var=env_vars,
        cpu=cpu,
        memory=memory,
    )


def _build_agent_container(
    *,
    index: int,
    agent_id: str,
    role: str,
    template: str = "",
    persona: str = "",
    persona_body: str = "",
    image: str,
    base_env: dict[str, str],
    cpu: float,
    memory: float,
):
    """Build a single agent sidecar ``CreateContainerGroupRequestContainer``.

    Args:
        index (`int`):
            Zero-based index; determines port (``48001 + index``) and
            volume names (``ws-{index}``, ``home-{index}``).
        agent_id (`str`):
            Unique agent identifier injected as ``AGENT_ID``.
        role (`str`):
            Agent role injected as ``AGENT_ROLE``.
        template (`str`, optional):
            P-G躯壳模板 (code-frontend/code-backend/design/research). Injected
            as ``AGENT_TEMPLATE``. Empty string when V1 caller has not migrated.
        persona (`str`, optional):
            User-selected persona identifier (P-G装配阶段). Injected as
            ``AGENT_PERSONA`` and ``AGENT_PERSONA_ID``. Sidecar executor wraps
            it into the system prompt.
        persona_body (`str`, optional):
            Resolved markdown body for the persona (looked up by ``persona`` id).
            Empty when no persona is selected or id is unknown — sidecar then
            skips writing ~/.claude/agents/active-persona.md and Claude uses
            its default system prompt.
        image (`str`):
            Full container image URL.
        base_env (`dict[str, str]`):
            Base env vars shared across all agents.
        cpu (`float`):
            vCPU allocation.
        memory (`float`):
            Memory (GiB).

    Returns:
        `CreateContainerGroupRequestContainer`:
            Fully configured agent sidecar container definition.
    """
    from alibabacloud_eci20180808.models import (
        CreateContainerGroupRequestContainer as Container,
        CreateContainerGroupRequestContainerEnvironmentVar as EnvVar,
        CreateContainerGroupRequestContainerPort as ContainerPort,
        CreateContainerGroupRequestContainerVolumeMount as VolumeMount,
    )

    port = 48001 + index

    # ---- Mounts ----
    # Mount shared at /shared (NOT /workspace/shared/) to avoid
    # ECI nested-mount issue where writes to an overlay path fall
    # through to the parent volume.  Agent start.sh creates a
    # symlink /workspace/shared → /shared for code compatibility.
    # NOTE: repos-vol is NOT mounted here.  Agents access bare repos
    # via git://localhost:9418/ (git daemon on orchestrator), so they
    # don't need local filesystem access to the bare repo volume.
    mounts = [
        VolumeMount(name=f"ws-{index}", mount_path="/workspace/"),
        VolumeMount(name="shared", mount_path="/shared/"),
        VolumeMount(name=f"home-{index}", mount_path="/home/node/.claude/"),
        VolumeMount(name="logs", mount_path="/logs/"),
    ]

    # ---- Env vars ----
    # P-G note: AGENT_TEMPLATE / AGENT_PERSONA are always present (empty
    # string when caller has not migrated) so sidecar can safely use
    # ``os.environ.get("AGENT_TEMPLATE", "")`` without conditional logic.
    merged_env = {
        **base_env,
        "AGENT_ID": agent_id,
        "AGENT_ROLE": role,
        "AGENT_TEMPLATE": template,
        "AGENT_PERSONA": persona,
        "AGENT_PERSONA_ID": persona,             # alias for back-compat parity
        "AGENT_PERSONA_BODY": persona_body,      # resolved markdown body
        "A2A_PORT": str(port),
        "WORKSPACE_DIR": "/workspace",
    }
    env_vars = [EnvVar(key=k, value=v) for k, v in merged_env.items()]

    return Container(
        name=f"agent-{index}",
        image=image,
        image_pull_policy="Always",
        # Override CMD — inline bootstrap (NOT baked-in start.sh) so the
        # bundle's start.sh always runs, even when image-baked
        # /opt/agent/start.sh is old (e.g. missing svc-* wrapper install).
        # Old behavior: bash loads /opt/agent/start.sh into memory, bundle
        # extract overwrites the file but the running bash continues with
        # the old version → bundle changes to start.sh never take effect.
        # New behavior: this inline bash downloads + extracts the bundle
        # synchronously, THEN exec's /opt/agent/start.sh which is now the
        # new bundle version. Image-baked content becomes a no-op.
        command=["/bin/bash", "-c"],
        arg=[
            'if [ -n "$CODE_BUNDLE_URL" ]; then '
            'BUNDLE=/tmp/_b.tar.gz; '
            'if curl -sfL -o "$BUNDLE" "$CODE_BUNDLE_URL"; then '
            '  sudo tar xzf "$BUNDLE" -C /opt 2>/dev/null || true; '
            '  sudo chmod -R a+rX /opt/agent /opt/orchestrator /opt/packages 2>/dev/null || true; '
            '  sudo chmod +x /opt/agent/start.sh /opt/agent/*.sh 2>/dev/null || true; '
            '  rm -f "$BUNDLE"; '
            'fi; '
            'fi; '
            'sudo chmod +x /opt/agent/start.sh 2>/dev/null || true; '
            'exec /opt/agent/start.sh'
        ],
        port=[ContainerPort(port=port, protocol="TCP")],
        volume_mount=mounts,
        environment_var=env_vars,
        cpu=cpu,
        memory=memory,
    )
