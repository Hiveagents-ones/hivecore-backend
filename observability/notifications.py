"""Skill-proposal notification fan-out (P-G.4 Task 6).

Called by :class:`api.views_skill_proposal.SkillProposalViewSet.create`
after a new ``SkillProposal`` is persisted. Performs three best-effort
side-effects in order — each failure is logged but does NOT propagate:

1. Centrifugo SSE publish to ``execution:<round_id>`` channel (naked round_id)
2. Web Push to every ``PushSubscription`` owned by the round's owner
3. SMS via the Tencent stub (currently a no-op TODO)

Source references:
  * :func:`observability.centrifugo.get_centrifugo_client` —
    ``observability/centrifugo.py:61``
  * :func:`observability.centrifugo.make_channel` —
    ``observability/centrifugo.py:39``
  * :class:`execution.models.PushSubscription` —
    ``execution/models.py:1531``
  * :class:`tenants.models.TenantUser` —
    ``tenants/models.py:182`` (owner resolution uses ``role='owner'``)
"""

import json
import logging

from execution.models import PushSubscription
from observability.centrifugo import get_centrifugo_client, make_channel
from observability.sms_tencent_stub import _send_sms

logger = logging.getLogger(__name__)


def _send_webpush(sub: PushSubscription, payload: dict) -> None:
    """Deliver ``payload`` via Web Push.

    Lazy-imports ``pywebpush`` so the orchestrator/Celery process can
    start even if the package isn't installed yet (Task 6 declares
    the dependency, but rolling deploys may lag a few minutes). A
    missing module or missing VAPID key degrades to a structured log
    rather than an exception.

    Args:
        sub (:class:`execution.models.PushSubscription`):
            The browser subscription row to deliver to.
        payload (`dict`):
            JSON-serialisable notification body.
    """
    from django.conf import settings
    try:
        from pywebpush import webpush as _webpush
    except ImportError:
        logger.warning('[push] pywebpush not installed; skipping')
        return

    vapid_priv = getattr(settings, 'VAPID_PRIVATE_KEY', '') or ''
    vapid_contact = getattr(settings, 'VAPID_CONTACT_EMAIL', '') or ''
    if not vapid_priv:
        logger.warning('[push] VAPID_PRIVATE_KEY not set; skipping')
        return
    try:
        _webpush(
            subscription_info={
                'endpoint': sub.endpoint,
                'keys': {
                    'p256dh': sub.p256dh_key,
                    'auth': sub.auth_key,
                },
            },
            data=json.dumps(payload),
            vapid_private_key=vapid_priv,
            vapid_claims=(
                {'sub': f'mailto:{vapid_contact}'}
                if vapid_contact else None
            ),
        )
    except Exception:
        logger.exception('[push] failed for sub=%s', sub.id)


def _owner_of_round(round_obj):
    """Pick the user to notify for a given ExecutionRound.

    Strategy (best-effort, no exceptions raised — falls through to
    ``None`` so callers no-op gracefully):
      1. If the ExecutionRound model gains a ``created_by`` / ``user`` /
         ``owner`` field later, prefer that directly.
      2. Else fall back to the tenant's owner via
         :class:`tenants.models.TenantUser` with ``role='owner'``.
         TenantUser is a OneToOne on the user side, so each user belongs
         to at most one tenant; conversely a tenant may have many
         TenantUsers. We pick the first 'owner' deterministically by
         ``joined_at`` (id as stable tiebreaker).
      3. Else any tenant member (any role) so single-member tenants
         created without an explicit owner role still get notified.
      4. ``None`` if nothing resolves (notify only via SSE then).

    NOTE: Project model has no ``owner`` field (verified during
    Task 2-4 review of ``api/models.py:199``); ExecutionRound has no
    user FK either (verified at ``execution/models.py:13``). The
    tenant-owner walk is the canonical resolution path until an
    explicit FK is added.
    """
    # Future-proof: prefer round-level user if the model ever gains one.
    for attr in ('created_by', 'user', 'owner'):
        u = getattr(round_obj, attr, None)
        if u is not None:
            return u

    # Tenant-owner walk. ExecutionRound is TenantModelMixin so
    # ``tenant`` is always present (may be None for migration leftovers).
    tenant = getattr(round_obj, 'tenant', None)
    if tenant is None:
        return None

    # Lazy import to keep this module light at orchestrator-import time.
    from tenants.models import TenantUser
    tu = (
        TenantUser.objects
        .filter(tenant=tenant, role=TenantUser.Role.OWNER)
        .order_by('joined_at', 'id')
        .select_related('user')
        .first()
    )
    if tu is not None:
        return tu.user

    # Fall back to any member if no explicit owner is recorded.
    tu = (
        TenantUser.objects
        .filter(tenant=tenant)
        .order_by('joined_at', 'id')
        .select_related('user')
        .first()
    )
    return tu.user if tu is not None else None


def notify_proposal_ready(proposal) -> None:
    """Fan-out a 'new proposal' notification across SSE / push / SMS.

    Best-effort: each side-effect's exceptions are logged, not raised.
    The caller (``SkillProposalViewSet.create``) wraps this in another
    try/except — defense in depth — but each branch must still self-heal
    so a single broken channel doesn't starve the others.

    Args:
        proposal (:class:`execution.models.SkillProposal`):
            The freshly-created proposal to announce.
    """
    round_obj = proposal.round
    payload = {
        'event': 'skill_proposal_ready',
        'proposal_id': proposal.id,
        'round_id': str(round_obj.id),
        'round_seq': proposal.round_seq,
        'proposed_count': len(proposal.proposed_skills or []),
    }

    # 1. SSE
    try:
        client = get_centrifugo_client()
        if client is not None:
            client.publish(
                make_channel('execution', str(round_obj.id)),
                payload,
            )
    except Exception:
        logger.exception(
            '[notify] SSE publish failed for proposal=%s', proposal.id,
        )

    # 2. Web Push (to round-owner's subscriptions)
    owner = _owner_of_round(round_obj)
    if owner is not None:
        try:
            for sub in PushSubscription.objects.filter(user=owner):
                _send_webpush(sub, payload)
        except Exception:
            logger.exception(
                '[notify] webpush fan-out failed for proposal=%s',
                proposal.id,
            )

    # 3. SMS stub (only if the user has a phone configured on their
    # profile; the User model in this codebase may or may not — fall
    # back gracefully to skipping).
    if owner is not None:
        phone = getattr(owner, 'phone', '') or ''
        if phone:
            try:
                _send_sms(
                    phone=phone,
                    message=(
                        f'HiveCore: 项目 {round_obj.project_id} '
                        f'第 {proposal.round_seq} 轮有 '
                        f'{len(proposal.proposed_skills or [])} '
                        f'个 skill 待审批 (24h 内有效)。'
                    ),
                )
            except Exception:
                logger.exception(
                    '[notify] SMS stub failed for proposal=%s',
                    proposal.id,
                )
