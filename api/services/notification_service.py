"""Notification service layer.

Handles notification creation, Centrifugo push, and broadcast logic.
Provides a clean interface for views, admin, and system events to create
notifications without duplicating push logic.

Usage:
    from api.services.notification_service import send_notification, broadcast_notification

    # Send to a single user
    send_notification(
        recipient_id=42,
        title="Your project is ready",
        notification_type="execution",
        link="/projects/123",
    )

    # Broadcast to all users in a tenant
    broadcast_notification(
        title="Scheduled maintenance tonight",
        notification_type="announcement",
        tenant_id="abc-123",
    )
"""

import logging
from typing import Any

from django.contrib.auth.models import User
from django.utils import timezone

logger = logging.getLogger(__name__)


def send_notification(
    recipient_id: int,
    title: str,
    content: str = "",
    notification_type: str = "system",
    link: str = "",
    metadata: dict[str, Any] | None = None,
    tenant_id: str | None = None,
    created_by_id: int | None = None,
) -> "Notification":
    """Create a notification and push it via Centrifugo.

    Args:
        recipient_id (`int`):
            Target user ID.
        title (`str`):
            Notification title.
        content (`str`, optional):
            Notification body.
        notification_type (`str`, optional):
            One of system/execution/payment/announcement.
        link (`str`, optional):
            Frontend route to navigate on click.
        metadata (`dict`, optional):
            Extra JSON data.
        tenant_id (`str`, optional):
            Tenant UUID string.
        created_by_id (`int`, optional):
            Admin user who sent it.

    Returns:
        `Notification`:
            The created notification instance.
    """
    from api.models import Notification

    notification = Notification.objects.create(
        recipient_id=recipient_id,
        title=title,
        content=content,
        notification_type=notification_type,
        link=link,
        metadata=metadata or {},
        tenant_id=tenant_id,
        created_by_id=created_by_id,
    )

    _push_to_centrifugo(notification)
    return notification


def broadcast_notification(
    title: str,
    content: str = "",
    notification_type: str = "announcement",
    link: str = "",
    metadata: dict[str, Any] | None = None,
    tenant_id: str | None = None,
    created_by_id: int | None = None,
) -> int:
    """Broadcast notification to all users (or all users in a tenant).

    Creates individual Notification records per user and pushes each
    via Centrifugo.

    Args:
        title (`str`):
            Notification title.
        content (`str`, optional):
            Notification body.
        notification_type (`str`, optional):
            Defaults to "announcement".
        link (`str`, optional):
            Frontend route to navigate.
        metadata (`dict`, optional):
            Extra JSON data.
        tenant_id (`str`, optional):
            If provided, only broadcast to users in this tenant.
        created_by_id (`int`, optional):
            Admin user who sent it.

    Returns:
        `int`:
            Number of notifications created.
    """
    from api.models import Notification

    if tenant_id:
        from tenants.models import TenantUser
        user_ids = list(
            TenantUser.objects.filter(
                tenant_id=tenant_id,
            ).values_list('user_id', flat=True)
        )
    else:
        user_ids = list(
            User.objects.filter(is_active=True).values_list('id', flat=True)
        )

    if not user_ids:
        return 0

    notifications = Notification.objects.bulk_create([
        Notification(
            recipient_id=uid,
            title=title,
            content=content,
            notification_type=notification_type,
            link=link,
            metadata=metadata or {},
            tenant_id=tenant_id,
            created_by_id=created_by_id,
        )
        for uid in user_ids
    ])

    # Push to Centrifugo for each user
    for notif in notifications:
        _push_to_centrifugo(notif)

    logger.info(
        "[Notification] Broadcast '%s' to %d users (tenant=%s)",
        title, len(notifications), tenant_id,
    )
    return len(notifications)


def get_unread_count(user_id: int) -> int:
    """Get unread notification count for a user.

    Args:
        user_id (`int`):
            The user ID.

    Returns:
        `int`:
            Number of unread notifications.
    """
    from api.models import Notification
    return Notification.objects.filter(
        recipient_id=user_id, is_read=False,
    ).count()


def mark_all_read(user_id: int) -> int:
    """Mark all notifications as read for a user.

    Args:
        user_id (`int`):
            The user ID.

    Returns:
        `int`:
            Number of notifications updated.
    """
    from api.models import Notification
    return Notification.objects.filter(
        recipient_id=user_id, is_read=False,
    ).update(is_read=True, read_at=timezone.now())


def _push_to_centrifugo(notification: "Notification") -> None:
    """Push a notification event to the user's Centrifugo channel.

    Args:
        notification (`Notification`):
            The notification to push.
    """
    from observability.centrifugo import get_centrifugo_client

    client = get_centrifugo_client()
    if not client:
        return

    channel = f"notification:{notification.recipient_id}"
    data = {
        "type": "new_notification",
        "notification": {
            "id": str(notification.id),
            "notification_type": notification.notification_type,
            "title": notification.title,
            "content": notification.content,
            "link": notification.link,
            "metadata": notification.metadata,
            "created_at": notification.created_at.isoformat()
            if notification.created_at else None,
        },
    }
    client.publish(channel, data)
