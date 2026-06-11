"""Tencent Cloud SMS — stub for P-G.4 Phase A.

The full Tencent Cloud SDK integration is TODO. This stub logs the
intent and returns a structured "stub" response so callers can be
written end-to-end and switched on later by replacing the body of
:func:`_send_sms`.
"""

import logging

logger = logging.getLogger(__name__)


def _send_sms(phone: str, message: str) -> dict:
    """Stub: pretend to send an SMS via Tencent Cloud SMS.

    Args:
        phone (`str`):
            E.164 phone number, e.g. "+8613800000000".
        message (`str`):
            UTF-8 message body (Tencent template params are resolved
            upstream once the real impl lands).

    Returns:
        `dict`:
            ``{"status": "stub", "sent": False}`` — always.

    TODO(P-G.4-followup):
        Wire to ``tencentcloud-sdk-python-sms`` once a template ID is
        registered. Read ``TENCENT_SMS_SECRET_ID`` /
        ``TENCENT_SMS_SECRET_KEY`` / ``TENCENT_SMS_SDK_APP_ID`` /
        ``TENCENT_SMS_TEMPLATE_ID`` from settings.
    """
    logger.info(
        '[sms-stub] would send to %s: %r', phone, message[:200],
    )
    return {'status': 'stub', 'sent': False}
