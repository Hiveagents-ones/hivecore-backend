"""HMAC-signed one-shot token for sidecar → backend skill-invocation POSTs.

The Stop hook running inside the agent ECI container holds this token
in its per-agent meta file (``/home/node/.claude/skill_invocation_meta.json``).
It carries the scope (``project_id``, ``round_seq``, ``agent_id``) it is
allowed to write for, signed with the Django ``SECRET_KEY``. Tokens
expire after ``ttl_seconds`` from mint time.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any

from django.conf import settings


class TokenInvalid(Exception):
    """Raised when ``verify_token`` rejects a token."""


def mint_token(
    *,
    project_id: str | int,
    round_seq: int,
    agent_id: str,
    ttl_seconds: int,
) -> str:
    """Mint a signed token bound to ``(project_id, round_seq, agent_id)``.

    Args:
        project_id (`str | int`):
            HiveCore project this round belongs to. Coerced to str.
        round_seq (`int`):
            Round sequence within the project.
        agent_id (`str`):
            Agent runtime identifier the token is bound to.
        ttl_seconds (`int`):
            Token validity window from mint time.

    Returns:
        `str`:
            ``base64url(payload).base64url(signature)`` — opaque bearer.

    Raises:
        ValueError:
            ``ttl_seconds`` is not strictly positive (would mint an
            already-expired token).
    """
    if ttl_seconds <= 0:
        raise ValueError('ttl_seconds must be positive')
    payload = {
        'project_id': str(project_id),
        'round_seq': int(round_seq),
        'agent_id': str(agent_id),
        'exp': int(time.time()) + int(ttl_seconds),
    }
    payload_bytes = json.dumps(payload, sort_keys=True).encode('utf-8')
    sig = hmac.new(
        settings.SECRET_KEY.encode('utf-8'),
        payload_bytes,
        hashlib.sha256,
    ).digest()
    return (
        base64.urlsafe_b64encode(payload_bytes).rstrip(b'=').decode('ascii')
        + '.'
        + base64.urlsafe_b64encode(sig).rstrip(b'=').decode('ascii')
    )


def verify_token(token: str) -> dict[str, Any]:
    """Decode and verify a token minted by ``mint_token``.

    Args:
        token (`str`):
            Opaque bearer from a request header.

    Returns:
        `dict`:
            ``{project_id, round_seq, agent_id, exp}`` on success.

    Raises:
        TokenInvalid:
            Bad shape, bad signature, or expired.
    """
    if not token or not isinstance(token, str):
        raise TokenInvalid('empty or non-string token')
    if token.count('.') != 1:
        raise TokenInvalid('malformed token')
    payload_b64, sig_b64 = token.split('.')

    def _pad(s: str) -> bytes:
        return (s + '=' * (-len(s) % 4)).encode('ascii')

    try:
        payload_bytes = base64.urlsafe_b64decode(_pad(payload_b64))
        sig = base64.urlsafe_b64decode(_pad(sig_b64))
    except Exception as exc:  # noqa: BLE001
        raise TokenInvalid('base64 decode failed') from exc

    expected_sig = hmac.new(
        settings.SECRET_KEY.encode('utf-8'),
        payload_bytes,
        hashlib.sha256,
    ).digest()
    if not hmac.compare_digest(sig, expected_sig):
        raise TokenInvalid('signature mismatch')

    try:
        payload = json.loads(payload_bytes.decode('utf-8'))
    except Exception as exc:  # noqa: BLE001
        raise TokenInvalid('payload not JSON') from exc

    exp = int(payload.get('exp', 0))
    if exp < int(time.time()):
        raise TokenInvalid('expired')
    return payload
