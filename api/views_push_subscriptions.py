"""Web Push subscription endpoints (P-G.4 P4).

Sibling-module style to ``api/views_skills.py`` / ``api/views_skill_proposal.py``.

Source references:
  * :class:`execution.models.PushSubscription` — ``execution/models.py:1531``.
"""

from __future__ import annotations

from rest_framework import permissions, serializers, viewsets

from execution.models import PushSubscription


class _PushSubscriptionSerializer(serializers.ModelSerializer):
    """Serialize a browser PushSubscription row.

    The fields mirror the shape returned by the browser's
    ``serviceWorkerRegistration.pushManager.subscribe()`` result
    (``endpoint`` + ``keys.p256dh`` + ``keys.auth``), flattened to
    snake_case so the frontend doesn't need a transformer.
    """

    class Meta:
        model = PushSubscription
        fields = ['id', 'endpoint', 'p256dh_key', 'auth_key', 'user_agent']
        read_only_fields = ['id']


class PushSubscriptionViewSet(viewsets.ModelViewSet):
    """Manage the current user's Web Push subscriptions.

    Frontend obtains a ``PushSubscription`` object via the browser's
    ``serviceWorkerRegistration.pushManager.subscribe()`` call, then
    POSTs ``{endpoint, p256dh_key, auth_key, user_agent}`` here.
    Backend uses these rows to fan out skill-proposal notifications
    (see :func:`observability.notifications.notify_proposal_ready`).
    """

    serializer_class = _PushSubscriptionSerializer
    permission_classes = [permissions.IsAuthenticated]
    lookup_field = 'id'

    def get_queryset(self):
        return PushSubscription.objects.filter(user=self.request.user)

    def perform_create(self, serializer):
        """Collapse duplicate-endpoint POSTs into a single row.

        ``PushSubscription.endpoint`` is globally unique
        (``execution/models.py:1545``). A browser that re-subscribes
        (e.g. after permission revoke + re-grant, or switching users
        on a shared device) can hit this endpoint with the same
        ``endpoint`` URL: we reassign ownership to the current user
        and refresh the keys instead of letting the unique constraint
        explode.

        Uses ``update_or_create`` so the lookup-then-write is a single
        atomic DB call. A plain filter-then-conditional is TOCTOU-racy:
        two parallel POSTs (rapid retries, SW re-subscribe lifecycle,
        double-clicks) can both observe ``existing is None`` and the
        second insert raises ``IntegrityError`` on the unique constraint,
        which DRF surfaces as HTTP 500.
        """
        endpoint = serializer.validated_data['endpoint']
        obj, _created = PushSubscription.objects.update_or_create(
            endpoint=endpoint,
            defaults={
                'user': self.request.user,
                'p256dh_key': serializer.validated_data['p256dh_key'],
                'auth_key': serializer.validated_data['auth_key'],
                'user_agent': serializer.validated_data.get(
                    'user_agent', '',
                ),
            },
        )
        serializer.instance = obj
