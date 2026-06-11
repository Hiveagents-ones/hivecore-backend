"""Resolve the CODE_BUNDLE_URL for an ExecutionRound at launch time.

Replaces the legacy ``os.environ.get('CODE_BUNDLE_URL')`` lookup so
bundle switching no longer needs systemd restart (which killed
in-flight ``execute_project_a2a`` tasks).

Priority order:

1. **Per-round pin** — ``ExecutionRound.bundle_version`` is non-empty and
   matches a ``BundleRelease.version``. Used by fire-and-forget tests.
2. **Current bundle in the deploy tier** — ``BundleRelease.objects.filter(
   tier=<deploy_tier>, is_current=True)`` where ``<deploy_tier>`` is read
   from the ``BUNDLE_DEFAULT_TIER`` env var (defaults to ``production``).
   Staging ECS sets ``BUNDLE_DEFAULT_TIER=beta`` so that
   ``push_code_staging.sh --promote`` (which sets ``tier=beta,
   is_current=True``) actually takes effect without manual per-round pins
   or a DB-side ``tier=production`` hack.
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

    # The tier resolver should look at for ``is_current=True``.
    # ``BUNDLE_DEFAULT_TIER`` env var, default ``production`` so prod
    # behavior is unchanged. Staging ECS sets it to ``beta``.
    deploy_tier = os.environ.get(
        'BUNDLE_DEFAULT_TIER',
        BundleRelease.Tier.PRODUCTION,
    ).strip() or BundleRelease.Tier.PRODUCTION

    # 1. Per-round pin
    try:
        er = ExecutionRound.objects.only('bundle_version').get(
            id=execution_round_id,
        )
    except ExecutionRound.DoesNotExist:
        logger.warning(
            'resolve_bundle_url: round %s not found, '
            'falling back to tier=%s',
            execution_round_id, deploy_tier,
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
                'falling back to tier=%s',
                execution_round_id, er.bundle_version, deploy_tier,
            )

    # 2. Current bundle within the deploy tier
    try:
        release = (
            BundleRelease.objects
            .only('url', 'version')
            .get(tier=deploy_tier, is_current=True)
        )
        logger.debug(
            'Round %s using current %s bundle %s',
            execution_round_id, deploy_tier, release.version,
        )
        return release.url
    except BundleRelease.DoesNotExist:
        logger.warning(
            'No current BundleRelease registered for tier=%s; '
            'falling back to env CODE_BUNDLE_URL',
            deploy_tier,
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
