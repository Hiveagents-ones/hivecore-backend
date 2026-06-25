"""Write per-agent skill_invocation_meta.json into the agent home volume.

The orchestrator container shares a volume with each agent
container — orchestrator path ``/workspace/_agent-homes/{agent_id}/``
maps to the agent's ``/home/node/.claude/``. After
:func:`orchestration.agent_home_preparer.prepare_agent_home` finishes
installing skills, this helper writes a small JSON file the agent's
Claude Code Stop hook reads to authenticate its callback POST.

Companion: :class:`api.views_skill_invocations.SkillInvocationView` (the
endpoint the hook POSTs to) and ``api._skill_invocation_auth`` (token).
"""
from __future__ import annotations

import json
import logging
import os
from typing import Iterable

logger = logging.getLogger(__name__)

META_FILENAME = "skill_invocation_meta.json"
INVOCATION_PATH = "/api/v1/skill-invocations/"


def write_skill_invocation_meta(
    *,
    home_root: str,
    project_id: str,
    round_seq: int,
    agent_id: str,
    skill_names: Iterable[str],
    backend_url: str,
    token: str | None = None,
    token_ttl_seconds: int = 7200,
) -> str:
    """Write ``skill_invocation_meta.json`` under ``home_root``.

    Args:
        home_root (`str`):
            Absolute path to the agent's home volume root, e.g.
            ``/workspace/_agent-homes/agent-1``. Created if missing.
        project_id (`str`):
            Project the round belongs to. Stored as string in the file
            so the agent-side hook can send it back unchanged.
        round_seq (`int`):
            Round sequence number.
        agent_id (`str`):
            Agent runtime identifier; the token's scope is bound to it.
        skill_names (`Iterable[str]`):
            Skill names that were mounted for this agent in this round.
            The Stop hook iterates these when scanning the transcript.
        backend_url (`str`):
            Base URL of the backend (e.g. ``https://mainapi.yisuitec.com``).
            Trailing slash optional. The invocation endpoint path
            (``/api/v1/skill-invocations/``) is appended.
        token (`str | None`, optional):
            Pre-minted HMAC bearer. Pass this from the host-side Celery
            worker when calling from a context without Django (e.g. the
            ECI container orchestrator) — the container has no
            ``SECRET_KEY`` and cannot mint. When ``None``, the helper
            falls back to ``api._skill_invocation_auth.mint_token``
            (host-side use only).
        token_ttl_seconds (`int`, optional):
            TTL for the HMAC bearer when minted here. Default 7200
            (2 hours) — long enough for any conceivable round duration
            plus buffer. Ignored when ``token`` is provided.

    Returns:
        `str`:
            Absolute path of the meta file written.
    """
    os.makedirs(home_root, exist_ok=True)

    if token is None:
        from api._skill_invocation_auth import mint_token

        token = mint_token(
            project_id=project_id,
            round_seq=round_seq,
            agent_id=agent_id,
            ttl_seconds=token_ttl_seconds,
        )

    url = backend_url.rstrip("/") + INVOCATION_PATH

    meta = {
        "token": token,
        "url": url,
        "project_id": str(project_id),
        "round_seq": int(round_seq),
        "agent_id": str(agent_id),
        "skill_names": list(skill_names) if skill_names else [],
    }

    meta_path = os.path.join(home_root, META_FILENAME)
    with open(meta_path, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False, indent=2)
    logger.info(
        "[skill-invocation-meta] wrote %s (%d skills, ttl=%ds)",
        meta_path, len(meta["skill_names"]), token_ttl_seconds,
    )
    return meta_path
