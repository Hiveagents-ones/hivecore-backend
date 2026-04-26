"""Periodic tasks for tenant subscription management."""
import logging
from celery import shared_task

logger = logging.getLogger(__name__)


@shared_task(name='tenants.tasks.check_subscription_expiry')
def check_subscription_expiry():
    """Audit task: log subscription buckets that have just expired.

    Effective tier is derived from timestamps, so no state mutation needed.
    This task exists for visibility/notification (followup: actual user notice).

    Runs hourly via Celery Beat.

    Returns:
        `int`:
            Number of expired buckets observed.
    """
    from django.db.models import Q
    from django.utils import timezone

    from .models import Tenant

    now = timezone.now()
    expired_qs = Tenant.objects.filter(
        Q(pro_expires_at__lte=now) | Q(max_expires_at__lte=now),
        is_active=True,
    )

    count = 0
    for tenant in expired_qs:
        logger.info(
            f"[Subscription] Tenant {tenant.id} bucket expired "
            f"(pro={tenant.pro_expires_at}, max={tenant.max_expires_at})"
        )
        count += 1

    if count:
        logger.info(f"[Subscription] {count} expired buckets observed")
    return count


@shared_task(name='tenants.tasks.send_expiry_reminders')
def send_expiry_reminders():
    """Find tenants whose pro_expires_at or max_expires_at is within 3 days.

    Logs only (followup: real notification channel — email/SMS/in-app).

    Runs daily via Celery Beat.

    Returns:
        `int`:
            Number of buckets approaching expiry.
    """
    from datetime import timedelta
    from django.db.models import Q
    from django.utils import timezone

    from .models import Tenant

    now = timezone.now()
    cutoff = now + timedelta(days=3)

    qs = Tenant.objects.filter(
        Q(pro_expires_at__gt=now, pro_expires_at__lte=cutoff) |
        Q(max_expires_at__gt=now, max_expires_at__lte=cutoff),
        is_active=True,
    )

    count = 0
    for tenant in qs:
        logger.info(
            f"[Subscription] Reminder: tenant {tenant.id} "
            f"(pro={tenant.pro_expires_at}, max={tenant.max_expires_at})"
        )
        count += 1

    return count
