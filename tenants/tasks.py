"""Periodic tasks for tenant subscription management."""

import logging

from celery import shared_task

logger = logging.getLogger(__name__)


@shared_task(name='tenants.tasks.check_subscription_expiry')
def check_subscription_expiry():
    """Check and downgrade expired subscriptions.

    Runs hourly via Celery Beat. Finds tenants whose subscription
    has expired and downgrades them to the free tier.

    Returns:
        `int`:
            Number of tenants downgraded.
    """
    from django.utils import timezone

    from .models import Tenant

    now = timezone.now()
    expired_tenants = Tenant.objects.filter(
        subscription_expires_at__lte=now,
        is_active=True,
    ).exclude(tier='free')

    count = 0
    for tenant in expired_tenants:
        old_tier = tenant.tier
        tenant.tier = 'free'
        tenant.subscription_expires_at = None
        tenant.save(update_fields=['tier', 'subscription_expires_at', 'updated_at'])
        count += 1
        logger.info(
            f"[Subscription] Downgraded tenant {tenant.id} "
            f"from {old_tier} to free (expired)"
        )

    if count:
        logger.info(f"[Subscription] Downgraded {count} expired subscriptions")

    return count


@shared_task(name='tenants.tasks.send_expiry_reminders')
def send_expiry_reminders():
    """Send reminders to tenants whose subscription expires within 3 days.

    Runs daily via Celery Beat.

    Returns:
        `int`:
            Number of reminders sent.
    """
    from datetime import timedelta

    from django.utils import timezone

    from .models import Tenant

    now = timezone.now()
    reminder_cutoff = now + timedelta(days=3)

    expiring = Tenant.objects.filter(
        subscription_expires_at__gt=now,
        subscription_expires_at__lte=reminder_cutoff,
        is_active=True,
    ).exclude(tier='free')

    count = 0
    for tenant in expiring:
        days_left = (tenant.subscription_expires_at - now).days
        logger.info(
            f"[Subscription] Reminder: tenant {tenant.id} ({tenant.tier}) "
            f"expires in {days_left} days"
        )
        # TODO: Send email/in-app notification when notification system is ready
        count += 1

    return count
