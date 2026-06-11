# -*- coding: utf-8 -*-
"""Centrifugo real-time messaging client.

Handles JWT token generation and message publishing via Centrifugo's HTTP API.
Centrifugo acts as a dedicated real-time message broker, decoupling connection
management from Django's request-response cycle.

Usage:
    from observability.centrifugo import get_centrifugo_client, make_channel

    client = get_centrifugo_client()
    if client:
        client.publish(make_channel("execution", round_id), {"status": "running"})
"""
import json
import logging
import time
from typing import Any

from django.conf import settings

logger = logging.getLogger(__name__)

# Module-level singleton
_client = None
_client_initialized = False


def _get_channel_prefix() -> str:
    """Return the environment-aware channel prefix.

    Returns:
        `str`:
            Prefix string, e.g. "staging." or "" for production.
    """
    return getattr(settings, 'CENTRIFUGO_CHANNEL_PREFIX', '')


def make_channel(namespace: str, *parts: str) -> str:
    """Build a Centrifugo channel name with environment prefix.

    Ensures staging and production channels never collide when sharing
    the same Centrifugo instance.

    Args:
        namespace (`str`):
            Channel namespace (e.g. "execution", "sse", "chat").
        *parts (`str`):
            Channel identifier parts joined by ":".

    Returns:
        `str`:
            Full channel name, e.g. "staging.execution:round-123" or
            "execution:round-123" (production).
    """
    prefix = _get_channel_prefix()
    suffix = ':'.join(parts)
    return f"{prefix}{namespace}:{suffix}"


def get_centrifugo_client():
    """Get the singleton Centrifugo client.

    Returns:
        CentrifugoClient | None:
            Client instance or None if Centrifugo is not configured.
    """
    global _client, _client_initialized
    if _client_initialized:
        return _client

    _client_initialized = True
    api_url = getattr(settings, 'CENTRIFUGO_API_URL', '')
    api_key = getattr(settings, 'CENTRIFUGO_API_KEY', '')
    secret = getattr(settings, 'CENTRIFUGO_TOKEN_SECRET', '')

    if not api_url or not api_key or not secret:
        logger.info("[Centrifugo] Not configured, disabled")
        return None

    _client = CentrifugoClient(api_url=api_url, api_key=api_key, secret=secret)
    logger.info("[Centrifugo] Client initialized: %s", api_url)
    return _client


class CentrifugoClient:
    """Client for publishing messages to Centrifugo.

    Publishes messages via Centrifugo's HTTP API and generates JWT tokens
    for client authentication.

    Args:
        api_url (`str`):
            Centrifugo internal API URL (e.g. http://127.0.0.1:8601/api)
        api_key (`str`):
            Centrifugo API key for server-to-server auth
        secret (`str`):
            HMAC secret for signing JWT tokens
    """

    def __init__(self, api_url: str, api_key: str, secret: str):
        self._api_url = api_url.rstrip('/')
        self._api_key = api_key
        self._secret = secret

    def generate_connection_token(
        self,
        user_id: str,
        tenant_id: str = '',
        expire_minutes: int = 60,
    ) -> str:
        """Generate a JWT connection token for client authentication.

        Args:
            user_id (`str`):
                The user identifier
            tenant_id (`str`, optional):
                Tenant identifier for multi-tenant isolation
            expire_minutes (`int`, optional):
                Token expiration in minutes. Defaults to 60.

        Returns:
            `str`:
                Signed JWT token string
        """
        import jwt as pyjwt
        import random

        claims = {
            "sub": str(user_id),
            "exp": int(time.time()) + expire_minutes * 60 + random.randint(0, 300),
        }
        if tenant_id:
            claims["info"] = {"tenant_id": str(tenant_id)}

        return pyjwt.encode(claims, self._secret, algorithm="HS256")

    def generate_subscription_token(
        self,
        user_id: str,
        channel: str,
        expire_minutes: int = 60,
    ) -> str:
        """Generate a JWT subscription token for channel access.

        Args:
            user_id (`str`):
                The user identifier
            channel (`str`):
                The channel to authorize subscription for
            expire_minutes (`int`, optional):
                Token expiration in minutes. Defaults to 60.

        Returns:
            `str`:
                Signed JWT token string
        """
        import jwt as pyjwt
        import random

        claims = {
            "sub": str(user_id),
            "channel": channel,
            "exp": int(time.time()) + expire_minutes * 60 + random.randint(0, 300),
        }
        return pyjwt.encode(claims, self._secret, algorithm="HS256")

    def publish(self, channel: str, data: dict[str, Any]) -> bool:
        """Publish a message to a Centrifugo channel.

        Args:
            channel (`str`):
                The target channel name (e.g. "execution:round-123")
            data (`dict`):
                The message payload

        Returns:
            `bool`:
                True if published successfully
        """
        try:
            import httpx

            resp = httpx.post(
                f"{self._api_url}/publish",
                json={"channel": channel, "data": data},
                headers={
                    "Content-Type": "application/json",
                    "X-API-Key": self._api_key,
                },
                timeout=5.0,
            )
            if resp.status_code != 200:
                logger.warning(
                    "[Centrifugo] Publish failed: %d %s",
                    resp.status_code,
                    resp.text[:200],
                )
                return False
            return True

        except Exception as e:
            logger.warning("[Centrifugo] Publish error: %s", e)
            return False

    def broadcast(self, channels: list[str], data: dict[str, Any]) -> bool:
        """Broadcast a message to multiple channels.

        Args:
            channels (`list[str]`):
                List of target channel names
            data (`dict`):
                The message payload

        Returns:
            `bool`:
                True if published successfully
        """
        try:
            import httpx

            resp = httpx.post(
                f"{self._api_url}/broadcast",
                json={"channels": channels, "data": data},
                headers={
                    "Content-Type": "application/json",
                    "X-API-Key": self._api_key,
                },
                timeout=5.0,
            )
            if resp.status_code != 200:
                logger.warning(
                    "[Centrifugo] Broadcast failed: %d %s",
                    resp.status_code,
                    resp.text[:200],
                )
                return False
            return True

        except Exception as e:
            logger.warning("[Centrifugo] Broadcast error: %s", e)
            return False


def mint_subscription_token(channel: str, *, user_id: str) -> str:
    """Mint a Centrifugo JWT for the given channel.

    Centrifugo's subscribe token uses HS256 with a shared secret
    (env: CENTRIFUGO_TOKEN_SECRET). The token contains:
        sub: user_id (so Centrifugo can authenticate),
        channel: the channel name the user may subscribe to,
        exp: 1 hour from now.

    Args:
        channel (`str`):
            The Centrifugo channel name.
        user_id (`str`):
            The authenticated user's ID string.

    Returns:
        `str`:
            Signed JWT string.
    """
    import os
    import time

    import jwt

    secret = os.environ.get('CENTRIFUGO_TOKEN_SECRET', '')
    if not secret:
        raise RuntimeError('CENTRIFUGO_TOKEN_SECRET env not set')
    return jwt.encode(
        {
            'sub': user_id,
            'channel': channel,
            'exp': int(time.time()) + 3600,
        },
        secret,
        algorithm='HS256',
    )
