"""Resolve the CODE_BUNDLE_URL for an ExecutionRound at launch time.

Replaces the legacy ``os.environ.get('CODE_BUNDLE_URL')`` lookup so
bundle switching no longer needs systemd restart (which killed
in-flight ``execute_project_a2a`` tasks).

Priority order:

1. **Per-round pin** — ``ExecutionRound.bundle_version`` is non-empty and
   matches a ``BundleRelease.version``. Used by fire-and-forget tests.
2. **Current production** — ``BundleRelease.objects.filter(tier='production',
   is_current=True)``.
3. **Legacy env fallback** — ``os.environ.get('CODE_BUNDLE_URL', '')``.
   Kept temporarily so day-zero deploys with unseeded DB still work.
4. **Empty string** — container falls back to image default.

All error paths log a warning and fall through. A missing DB row or a
DB outage must not block round launch; the ECI container image itself
has sane defaults.
"""
from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    pass

logger = logging.getLogger(__name__)


def resolve_bundle_url(execution_round_id: str) -> str:
    """Return the CODE_BUNDLE_URL to inject into the round's containers.

    Args:
        execution_round_id: ``ExecutionRound.id`` (UUID string).

    Returns:
        HTTPS URL to the bundle tarball, or empty string if none
        resolved. Empty string lets the container image fall back to
        its baked-in code (``sudo tar xzf`` skipped in ``start.sh``).
    """
    # Local imports to avoid Django app-registry issues at import time
    # for callers that import this module before Django is ready.
    from execution.models import BundleRelease, ExecutionRound

    # 1. Per-round pin
    try:
        er = ExecutionRound.objects.only('bundle_version').get(
            id=execution_round_id,
        )
    except ExecutionRound.DoesNotExist:
        logger.warning(
            'resolve_bundle_url: round %s not found, '
            'falling back to production tier',
            execution_round_id,
        )
        er = None

    if er and er.bundle_version:
        try:
            release = BundleRelease.objects.only('url', 'tier').get(
                version=er.bundle_version,
            )
            logger.info(
                'Round %s pinned to bundle %s (tier=%s)',
                execution_round_id, er.bundle_version, release.tier,
            )
            return release.url
        except BundleRelease.DoesNotExist:
            logger.warning(
                'Round %s pins bundle_version=%s but no such release; '
                'falling back to production tier',
                execution_round_id, er.bundle_version,
            )

    # 2. Current production
    try:
        release = (
            BundleRelease.objects
            .only('url', 'version')
            .get(tier=BundleRelease.Tier.PRODUCTION, is_current=True)
        )
        logger.debug(
            'Round %s using current production bundle %s',
            execution_round_id, release.version,
        )
        return release.url
    except BundleRelease.DoesNotExist:
        logger.warning(
            'No current production BundleRelease registered; '
            'falling back to env CODE_BUNDLE_URL',
        )
    except Exception as exc:  # pragma: no cover — defensive
        logger.warning(
            'BundleRelease lookup failed (%s); falling back to env',
            exc,
        )

    # 3. Legacy env fallback
    env_url = os.environ.get('CODE_BUNDLE_URL', '').strip()
    if env_url:
        logger.info(
            'Round %s using legacy CODE_BUNDLE_URL env var',
            execution_round_id,
        )
        return env_url

    # 4. Final fallback: empty string → container uses image default.
    logger.warning(
        'Round %s has no bundle URL (no pin, no production release, '
        'no env); container will run on image default',
        execution_round_id,
    )
    return ''
