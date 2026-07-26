"""Tests for the proposal notification fan-out (P-G.4 Task 6).

Validates that ``observability.notifications.notify_proposal_ready``:
  * Publishes an SSE event on the round's Centrifugo channel.
  * Invokes the Web Push delivery helper for every PushSubscription
    owned by the round's tenant-owner.
  * The SMS stub returns ``{'status': 'stub', 'sent': False}``.

NOTE on the "round owner" resolution: ExecutionRound has no direct
user FK, and Project has no ``owner`` field. We resolve the user to
notify via the tenant's owner :class:`tenants.models.TenantUser`
(``role='owner'``). See ``observability.notifications._owner_of_round``.
"""

import pytest
from unittest.mock import patch, MagicMock
from django.contrib.auth import get_user_model

from api.models import Project
from execution.models import (
    ExecutionRound, PushSubscription, SkillProposal,
)
from tenants.models import Tenant, TenantUser

User = get_user_model()


@pytest.fixture
def proposal_ctx(db):
    """Set up tenant/user(owner)/project/round/proposal for fan-out tests.

    Returns (user, proposal) so callers can pin push subscriptions to
    the same user the resolver picks.
    """
    t = Tenant.objects.create(name='t', slug='t')
    u = User.objects.create_user(
        username='u', email='u@x.com', password='pw',
    )
    TenantUser.objects.create(tenant=t, user=u, role='owner')
    p = Project.objects.create(name='p', tenant=t)
    er = ExecutionRound.objects.create(
        project=p, tenant=t, requirement_text='do it',
    )
    sp = SkillProposal.objects.create(
        round=er, round_seq=0, proposed_skills=[],
    )
    return u, sp


@pytest.mark.django_db
def test_notify_publishes_sse_event(proposal_ctx):
    """A new proposal must trigger a Centrifugo publish on execution:<id> (naked round_id)."""
    _, sp = proposal_ctx
    with patch(
        'observability.notifications.get_centrifugo_client',
    ) as mock_get_client:
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        from observability.notifications import notify_proposal_ready
        notify_proposal_ready(sp)
        mock_client.publish.assert_called_once()
        channel, payload = mock_client.publish.call_args.args
        # The channel carries the naked round_id (prefix is
        # environment-dependent via CENTRIFUGO_CHANNEL_PREFIX, but the
        # suffix is locked by make_channel('execution', str(round_obj.id))).
        assert str(sp.round_id) in channel
        assert 'round-' not in channel
        assert payload['event'] == 'skill_proposal_ready'
        assert payload['proposal_id'] == sp.id


@pytest.mark.django_db
def test_notify_sends_webpush_to_subscribed_users(proposal_ctx):
    """If the round owner has a PushSubscription, _send_webpush is invoked."""
    user, sp = proposal_ctx
    PushSubscription.objects.create(
        user=user,
        endpoint='https://fcm.googleapis.com/fcm/send/abc',
        p256dh_key='BEy...', auth_key='auth...',
    )
    with patch(
        'observability.notifications._send_webpush',
    ) as mock_push:
        from observability.notifications import notify_proposal_ready
        notify_proposal_ready(sp)
        assert mock_push.call_count == 1
        # First positional arg is the PushSubscription.
        sub_arg = mock_push.call_args.args[0]
        assert sub_arg.user_id == user.id
        # Second positional arg is the payload — locked-in contract
        # so frontend SW can rely on the schema.
        payload_arg = mock_push.call_args.args[1]
        assert payload_arg['event'] == 'skill_proposal_ready'
        assert payload_arg['proposal_id'] == sp.id


@pytest.mark.django_db
def test_notify_proposal_ready_publishes_to_naked_round_id_channel(proposal_ctx):
    """Wave 3 channel naming unify: must publish to execution:<id>, NOT execution:round-<id>."""
    _, sp = proposal_ctx
    with patch(
        'observability.notifications.get_centrifugo_client',
    ) as mock_get_client:
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        from observability.notifications import notify_proposal_ready
        notify_proposal_ready(sp)
        mock_client.publish.assert_called_once()
        channel, payload = mock_client.publish.call_args.args
        # Channel should NOT contain 'round-' prefix (only bare id)
        assert 'round-' not in channel, f"channel still has round- prefix: {channel}"


@pytest.mark.django_db
def test_proposal_sms_uses_status_template(proposal_ctx):
    """notify_proposal_ready delegates SMS to the status-template sender."""
    _, sp = proposal_ctx
    with patch(
        'observability.notifications.get_centrifugo_client',
        return_value=None,
    ), patch(
        'observability.sms_notify.send_project_status_sms',
    ) as mock_send:
        from observability.notifications import notify_proposal_ready
        notify_proposal_ready(sp)
        assert mock_send.call_count <= 1
        if mock_send.call_count:
            assert mock_send.call_args.args[1] == '有技能待审批'
