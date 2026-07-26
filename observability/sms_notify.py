"""Project-status SMS notification via Tencent Cloud SMS (P3 offline notify).

Uses the approved notification template ``TENCENT_SMS_NOTIFY_TEMPLATE_ID``
(default 2611089)::

    [ONES]用户{1}，您好！您的项目「项目名称」当前状态：{2}，请登录平台查看详情。

Variables: ``{1}`` = user display name, ``{2}`` = status phrase. Both are
truncated to 12 chars to satisfy Tencent's per-variable length limit.

Entry points:
  * :func:`resolve_phone` — extract the CN mobile number from the
    ``phone_<number>`` username convention
    (source: authentication/views.py:880).
  * :func:`send_project_status_sms` — synchronous best-effort send.
  * :func:`queue_round_status_sms` — resolve the round owner and enqueue
    the Celery task after commit; used by ``ExecutionRound`` transitions.

Every path is best-effort: missing config, missing phone, or SDK errors
degrade to a log line and never raise into the caller.
"""

import logging
import re

logger = logging.getLogger(__name__)

_PHONE_USERNAME_RE = re.compile(r'^phone_(1[3-9]\d{9})$')

# Tencent notification templates cap each variable at 12 chars.
_VAR_MAX_LEN = 12


def resolve_phone(user) -> str | None:
    """Extract the mobile number encoded in a phone-login username.

    Args:
        user (`django.contrib.auth.models.User`):
            The user whose username may follow the ``phone_<number>``
            convention created by the phone-login flow.

    Returns:
        `str | None`:
            The bare 11-digit CN mobile number, or ``None`` when the
            username does not encode one (social/email accounts).
    """
    match = _PHONE_USERNAME_RE.match(getattr(user, 'username', '') or '')
    return match.group(1) if match else None


def _display_name(user, phone: str) -> str:
    """Pick the template ``{1}`` value: first_name, else phone tail."""
    name = (getattr(user, 'first_name', '') or '').strip()
    return (name or phone[-4:])[:_VAR_MAX_LEN]


def _notify_config():
    """Return the Tencent notify-SMS settings, or ``None`` if incomplete."""
    from django.conf import settings
    cfg = {
        'secret_id': getattr(settings, 'TENCENT_SMS_SECRET_ID', ''),
        'secret_key': getattr(settings, 'TENCENT_SMS_SECRET_KEY', ''),
        'sdk_app_id': getattr(settings, 'TENCENT_SMS_SDK_APP_ID', ''),
        'sign_name': getattr(settings, 'TENCENT_SMS_SIGN_NAME', ''),
        'template_id': getattr(settings, 'TENCENT_SMS_NOTIFY_TEMPLATE_ID', ''),
        'region': getattr(settings, 'TENCENT_SMS_REGION', 'ap-guangzhou'),
    }
    if all(cfg[k] for k in
           ('secret_id', 'secret_key', 'sdk_app_id', 'sign_name',
            'template_id')):
        return cfg
    return None


def send_project_status_sms(user, status_text: str) -> bool:
    """Send the project-status notification SMS to ``user``.

    Args:
        user (`django.contrib.auth.models.User`):
            Recipient; must be a phone-login account, otherwise skipped.
        status_text (`str`):
            Template ``{2}`` value, e.g. ``等待您确认`` / ``已交付``.
            Truncated to 12 chars.

    Returns:
        `bool`:
            ``True`` only when Tencent acknowledged the send with
            ``Code == "Ok"``.
    """
    cfg = _notify_config()
    if cfg is None:
        logger.info('[sms-notify] config incomplete; skip (status=%s)',
                    status_text)
        return False
    phone = resolve_phone(user)
    if not phone:
        logger.info('[sms-notify] user %s has no phone username; skip',
                    getattr(user, 'id', '?'))
        return False

    import json
    try:
        from tencentcloud.common import credential
        from tencentcloud.common.profile.client_profile import ClientProfile
        from tencentcloud.common.profile.http_profile import HttpProfile
        from tencentcloud.sms.v20210111 import sms_client, models

        cred = credential.Credential(cfg['secret_id'], cfg['secret_key'])
        http_profile = HttpProfile()
        http_profile.endpoint = 'sms.tencentcloudapi.com'
        client_profile = ClientProfile()
        client_profile.httpProfile = http_profile
        client = sms_client.SmsClient(cred, cfg['region'], client_profile)

        req = models.SendSmsRequest()
        req.from_json_string(json.dumps({
            'PhoneNumberSet': [f'+86{phone}'],
            'SmsSdkAppId': cfg['sdk_app_id'],
            'SignName': cfg['sign_name'],
            'TemplateId': cfg['template_id'],
            'TemplateParamSet': [
                _display_name(user, phone),
                (status_text or '')[:_VAR_MAX_LEN],
            ],
        }))
        resp = client.SendSms(req)
        result = json.loads(resp.to_json_string())
        status_set = result.get('SendStatusSet') or []
        if status_set and status_set[0].get('Code') == 'Ok':
            logger.info('[sms-notify] sent to %s***%s status=%s SerialNo=%s',
                        phone[:3], phone[-4:], status_text,
                        status_set[0].get('SerialNo'))
            return True
        logger.error('[sms-notify] rejected for %s***%s: %s',
                     phone[:3], phone[-4:], status_set)
        return False
    except Exception:
        logger.exception('[sms-notify] send failed (status=%s)', status_text)
        return False


def queue_round_status_sms(round_obj, status_text: str) -> None:
    """Enqueue a status SMS for the owner of ``round_obj`` after commit.

    Resolves the recipient via
    :func:`observability.notifications._owner_of_round` (tenant-owner
    walk), then schedules
    :func:`execution.tasks.send_round_status_sms` on transaction commit
    so a rolled-back transition never notifies. All failures are logged
    and swallowed — callers are model state transitions that must not
    break on notification issues.

    Args:
        round_obj (:class:`execution.models.ExecutionRound`):
            The round whose owner should be notified.
        status_text (`str`):
            Template ``{2}`` value describing the new state.
    """
    try:
        if _notify_config() is None:
            return
        from observability.notifications import _owner_of_round
        owner = _owner_of_round(round_obj)
        if owner is None or resolve_phone(owner) is None:
            return

        from django.db import transaction
        from execution.tasks import send_round_status_sms
        owner_id = owner.id
        transaction.on_commit(
            lambda: send_round_status_sms.delay(owner_id, status_text)
        )
    except Exception:
        logger.exception('[sms-notify] queue failed for round=%s',
                         getattr(round_obj, 'id', '?'))
