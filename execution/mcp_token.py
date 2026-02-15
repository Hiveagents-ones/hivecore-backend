# -*- coding: utf-8 -*-
"""HMAC token generation and verification for MCP Server authentication.

Token format: ``{round_id}:{timestamp}:{signature}``
Signature: HMAC-SHA256(SECRET_KEY, ``{round_id}:{timestamp}``)
Validity: 24 hours from issuance.
"""
import hashlib
import hmac
import logging
import time

logger = logging.getLogger(__name__)

_TOKEN_TTL_SECONDS = 86400  # 24 hours


def generate_mcp_token(round_id: str) -> str:
    """Generate an HMAC-SHA256 signed token for MCP Server access.

    Args:
        round_id (`str`):
            UUID of the ExecutionRound.

    Returns:
        `str`:
            Token in format ``{round_id}:{timestamp}:{signature}``.
    """
    from django.conf import settings

    timestamp = str(int(time.time()))
    payload = f"{round_id}:{timestamp}"
    signature = hmac.new(
        settings.SECRET_KEY.encode(),
        payload.encode(),
        hashlib.sha256,
    ).hexdigest()
    return f"{payload}:{signature}"


def verify_mcp_token(token: str) -> dict | None:
    """Verify HMAC token and return execution context.

    Checks signature validity and expiration (24h).

    Args:
        token (`str`):
            Token string in format ``{round_id}:{timestamp}:{signature}``.

    Returns:
        `dict | None`:
            ``{"round_id": str, "execution_round": ..., "tenant": ...}``
            or ``None`` if verification fails.
    """
    from django.conf import settings

    parts = token.split(":")
    if len(parts) != 3:
        logger.warning("[MCP Token] Invalid token format")
        return None

    round_id, timestamp_str, signature = parts

    # Check signature
    payload = f"{round_id}:{timestamp_str}"
    expected = hmac.new(
        settings.SECRET_KEY.encode(),
        payload.encode(),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(signature, expected):
        logger.warning("[MCP Token] Invalid signature")
        return None

    # Check expiration
    try:
        issued_at = int(timestamp_str)
    except ValueError:
        logger.warning("[MCP Token] Invalid timestamp")
        return None

    if time.time() - issued_at > _TOKEN_TTL_SECONDS:
        logger.warning("[MCP Token] Token expired")
        return None

    # Look up ExecutionRound → Tenant
    from execution.models import ExecutionRound

    try:
        execution_round = ExecutionRound.objects.select_related(
            "tenant",
            "project",
        ).get(pk=round_id)
    except ExecutionRound.DoesNotExist:
        logger.warning(f"[MCP Token] ExecutionRound not found: {round_id}")
        return None

    tenant = execution_round.tenant
    if not tenant:
        logger.warning(f"[MCP Token] No tenant for round: {round_id}")
        return None

    return {
        "round_id": round_id,
        "execution_round": execution_round,
        "tenant": tenant,
    }
