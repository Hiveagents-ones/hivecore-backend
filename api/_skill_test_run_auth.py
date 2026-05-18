"""HMAC-signed one-shot token scoped to a single SkillTestRun.

Used by the ephemeral skill-test ECI container to authenticate its POST
callback to /api/v1/skill-test-runs/<run_id>/result/. Token TTL is
short (default 900s = 15 min) — long enough for the container's claude
CLI to finish but short enough that a leaked token expires fast.

Companion: api.views_skill_test_runs.SkillTestRunResultView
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
    """Raised when verify_token rejects a token."""


def mint_token(*, run_id: str, ttl_seconds: int = 900) -> str:
    """Mint a token bound to a single SkillTestRun.id.

    Args:
        run_id (`str`):
            Primary key of the SkillTestRun. Coerced to str.
        ttl_seconds (`int`, optional):
            Validity window. Default 900 (15 minutes).

    Returns:
        `str`:
            ``base64url(payload).base64url(signature)`` opaque bearer.

    Raises:
        ValueError:
            ``ttl_seconds`` is not strictly positive (would mint an
            already-expired token).
    """
    if ttl_seconds <= 0:
        raise ValueError('ttl_seconds must be positive')
    payload = {
        'run_id': str(run_id),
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
            ``{run_id, exp}`` on success.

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
