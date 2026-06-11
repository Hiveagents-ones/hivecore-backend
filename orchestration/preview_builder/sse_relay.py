"""SSE event relay via Centrifugo (P-G.5 Stage 3).

Worker invokes ``publish_event(channel, stage, payload)`` at each
stage boundary. ECI path passes ``channel=None`` to skip SSE
(orchestrator polls DB instead). Centrifugo failures are swallowed
with a warning so a flaky pubsub layer cannot kill the pipeline.
"""
import datetime
import logging
import os

logger = logging.getLogger(__name__)


def _centrifugo_publish(channel: str, body: dict) -> None:
    """Send one event to Centrifugo. Raises on transport failure."""
    import httpx
    api_url = os.environ.get('CENTRIFUGO_URL', '').rstrip('/')
    api_key = os.environ.get('CENTRIFUGO_API_KEY', '')
    if not api_url or not api_key:
        raise RuntimeError('CENTRIFUGO_URL / CENTRIFUGO_API_KEY not set')

    prefix = os.environ.get('CENTRIFUGO_CHANNEL_PREFIX', '')
    full_channel = f"{prefix}{channel}" if prefix else channel

    resp = httpx.post(
        f"{api_url}/api/publish",
        headers={"X-API-Key": api_key},
        json={"channel": full_channel, "data": body},
        timeout=5.0,
    )
    resp.raise_for_status()


def publish_event(
    *,
    channel: str | None,
    stage: str,
    payload: dict | None = None,
) -> None:
    """Publish one stage event to Centrifugo channel.

    Args:
        channel (`str | None`):
            Centrifugo channel name (e.g. wizard-preview:abc).
            ``None`` means skip (ECI path, no SSE consumer).
        stage (`str`):
            Stage identifier (drafting_evals, running_with_skill, ...).
        payload (`dict | None`, optional):
            Extra fields to merge into the event body.

    Never raises — errors are logged as warnings.
    """
    if channel is None:
        return

    body = {"stage": stage, "ts": datetime.datetime.utcnow().isoformat() + "Z"}
    if payload:
        body.update(payload)

    try:
        _centrifugo_publish(channel, body)
    except Exception as exc:  # noqa: BLE001 — must not crash pipeline
        logger.warning(
            'SSE publish failed (channel=%s, stage=%s): %s',
            channel, stage, exc,
        )
