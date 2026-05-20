"""SkillProposal API -- CRUD + decide for ExecutionRound skill proposals.

Sibling-module to ``api/views_skills.py``; same rationale (see Task 3 review):
keeping new endpoints out of the 3.5k-line ``api/views.py`` while not
restructuring the existing import surface.

Route is nested under ``/api/v1/rounds/<round_id>/skill-proposals/`` via
hand-routed URLs in ``api/urls.py`` (DRF's ``DefaultRouter`` doesn't
support nested resources directly).

Source references:
  * :class:`execution.models.SkillProposal` -- ``execution/models.py:1386``.
  * :class:`execution.models.ProjectSkillGrant` -- ``execution/models.py:1494``.
  * :meth:`execution.models.SkillProposal.decide` -- ``execution/models.py:1462``.
"""

from __future__ import annotations

import logging

from django.db import transaction
from django.http import Http404
from django.utils import timezone
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response

from execution.models import (
    ExecutionRound,
    ProjectSkillGrant,
    SkillProposal,
)

from ._tenant_utils import resolve_tenant
from .serializers_skill_proposal import (
    SkillProposalCreateSerializer,
    SkillProposalDecideSerializer,
    SkillProposalSerializer,
)

logger = logging.getLogger(__name__)


class _ProposalPagination(PageNumberPagination):
    """Pagination defaults for proposal lists."""

    page_size = 50


class SkillProposalViewSet(viewsets.GenericViewSet):
    """SkillProposal nested resource viewset.

    URL is nested under ``/api/v1/rounds/<round_id>/skill-proposals/``.
    Tenant scoping piggybacks on the round (the round itself is
    tenant-isolated via :class:`tenants.mixins.TenantModelMixin`).
    Requires the caller to be associated with a tenant; un-tenanted
    callers get Http404 from :meth:`_get_round_or_404` (there is no
    "platform proposals" concept, so degrading to a global view would
    leak rounds across tenants).
    """

    serializer_class = SkillProposalSerializer
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = _ProposalPagination

    def _get_round_or_404(self):
        """Fetch the parent ExecutionRound for the URL kwarg.

        Raises:
            Http404:
                If the caller has no tenant association, or if the round
                does not exist or does not belong to the caller's tenant.
        """
        round_id = self.kwargs.get('round_id')
        tenant = resolve_tenant(self.request)
        if tenant is None:
            # Hard-fail: no "platform proposals", so a tenant-less caller
            # has no legitimate view of any ExecutionRound here. Unlike
            # ``views_skills.py``, we cannot downgrade to platform-only.
            raise Http404('caller has no tenant association')
        er = ExecutionRound.objects.filter(pk=round_id, tenant=tenant).first()
        if er is None:
            raise Http404('round not found or not in your tenant')
        return er

    def list(self, request, round_id=None):
        """List all proposals for this round, ordered by ``round_seq``."""
        er = self._get_round_or_404()
        qs = er.skill_proposals.all().order_by('round_seq')
        page = self.paginate_queryset(qs)
        return self.get_paginated_response(
            SkillProposalSerializer(page, many=True).data,
        )

    def create(self, request, round_id=None):
        """Create a new proposal (orchestrator-side endpoint)."""
        er = self._get_round_or_404()
        s = SkillProposalCreateSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        sp = SkillProposal.objects.create(round=er, **s.validated_data)
        # Task 6 will add SSE/pywebpush/SMS dependencies to notifications.py;
        # keep this import local so that future module-import failures don't
        # break the unrelated proposal-create code path.
        from observability.notifications import notify_proposal_ready
        try:
            notify_proposal_ready(sp)
        except Exception:
            logger.exception(
                'notify_proposal_ready failed for proposal=%s', sp.id,
            )
        return Response(
            SkillProposalSerializer(sp).data,
            status=status.HTTP_201_CREATED,
        )

    def _apply_decision(self, proposal, action_str, user, final_skills=None):
        """Apply approve/reject to one proposal atomically.

        Shared by single-:meth:`decide` and :meth:`decide_batch`.  Handles
        idempotency, status transitions, ``ProjectSkillGrant`` writes on
        approve (P6), and row-level locking so concurrent deciders are
        serialised safely.

        Args:
            proposal (:class:`execution.models.SkillProposal`):
                The proposal to decide. Only ``pk`` is used; the row is
                re-fetched under ``select_for_update()`` inside the
                transaction.
            action_str (`str`):
                ``'approve'`` or ``'reject'``.
            user:
                The requesting user (stored as ``decided_by``).
            final_skills (`list[str] | None`, optional):
                Explicit skill-name list for approve. When provided, overrides
                the default of extracting names from ``proposed_skills``. This
                lets the single-decide endpoint honour the user's custom subset.
                Ignored when ``action_str == 'reject'``.

        Returns:
            `tuple[bool, str | None]`:
                ``(True, None)`` on success; ``(False, error_msg)`` if the
                proposal was already decided or another constraint failed.
        """
        with transaction.atomic():
            locked = (
                SkillProposal.objects
                .select_for_update()
                .filter(pk=proposal.pk)
                .first()
            )
            if locked is None:
                return False, 'not found'
            if locked.decided_at is not None:
                return False, 'already decided'
            if action_str == 'approve':
                if final_skills is not None:
                    # Caller supplied an explicit list (single-decide path).
                    approved_skills = list(final_skills)
                else:
                    # Batch path: approve all proposed skills.
                    approved_skills = [
                        s['name'] for s in (locked.proposed_skills or [])
                    ]
                locked.final_skills = approved_skills
                locked.status = (
                    SkillProposal.Status.APPROVED
                    if approved_skills
                    else SkillProposal.Status.REJECTED
                )
            else:
                approved_skills = []
                locked.final_skills = []
                locked.status = SkillProposal.Status.REJECTED
            locked.decided_at = timezone.now()
            locked.decided_by = user
            locked.save(update_fields=[
                'final_skills', 'status', 'decided_at', 'decided_by',
            ])
            if approved_skills:
                # P6: write ProjectSkillGrant rows so the same skills are
                # auto-permitted in subsequent rounds for this project.
                project = locked.round.project
                for name in approved_skills:
                    ProjectSkillGrant.objects.get_or_create(
                        project=project,
                        skill_name=name,
                        defaults={'granted_by_proposal': locked},
                    )
        return True, None

    @action(detail=True, methods=['post'], url_path='decide')
    def decide(self, request, round_id=None, pk=None):
        """Apply the user's decision (approve / reject) to this proposal.

        Returns 409 if the proposal has already been decided. On approve,
        writes :class:`ProjectSkillGrant` rows so the same skill is
        auto-permitted in subsequent rounds for this project (P6).

        Concurrency: the ``decided_at`` recheck and the write both run
        inside a single ``transaction.atomic()`` block via
        :meth:`_apply_decision`, with the proposal row fetched via
        ``select_for_update()`` to serialise concurrent deciders. This
        matters in Task 7 where the orchestrator's auto-reject timeout
        can fire concurrently with a user manually deciding at the
        deadline.
        """
        er = self._get_round_or_404()
        # Cheap pre-check so we don't open a transaction for an obviously
        # missing pk; the authoritative existence/decided checks run under
        # the row lock inside _apply_decision.
        if not er.skill_proposals.filter(pk=pk).exists():
            return Response({'detail': 'not found'}, status=404)
        s = SkillProposalDecideSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        final_skills = s.validated_data['final_skills']
        action_str = 'approve' if final_skills else 'reject'
        sp = er.skill_proposals.filter(pk=pk).first()
        if sp is None:
            return Response({'detail': 'not found'}, status=404)
        # Pass the user's explicit final_skills list so _apply_decision
        # honours custom subsets (vs. the batch path which uses proposed_skills).
        ok, err = self._apply_decision(
            sp, action_str, request.user, final_skills=final_skills,
        )
        if not ok:
            if err == 'already decided':
                return Response({'detail': 'already decided'}, status=409)
            return Response({'detail': err or 'error'}, status=404)
        sp.refresh_from_db()
        return Response(SkillProposalSerializer(sp).data, status=200)

    @action(detail=False, methods=['post'], url_path='decide-batch')
    def decide_batch(self, request, round_id=None):
        """Batch approve/reject multiple proposals in this round.

        Body:
            ``{ids: [int, ...], action: "approve" | "reject"}``

        Always returns 200 with per-id success/failure in ``results``.
        Concurrency: each id reuses :meth:`_apply_decision`'s transactional
        recheck — partial failure is graceful; one failed id does not
        abort the rest.

        Returns:
            ``{decided: N, results: [{id, ok, error?}, ...]}``
        """
        ids = request.data.get('ids') or []
        action_str = request.data.get('action')
        if not isinstance(ids, list) or not ids:
            return Response(
                {'error': 'ids (non-empty list) required'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if action_str not in ('approve', 'reject'):
            return Response(
                {'error': 'action must be approve|reject'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        er = self._get_round_or_404()
        results = []
        for pid in ids:
            try:
                proposal = SkillProposal.objects.get(round=er, pk=pid)
            except SkillProposal.DoesNotExist:
                results.append({'id': pid, 'ok': False, 'error': 'not found'})
                continue
            try:
                ok, err = self._apply_decision(proposal, action_str, request.user)
                if ok:
                    results.append({'id': pid, 'ok': True})
                else:
                    results.append({'id': pid, 'ok': False, 'error': err})
            except Exception:  # noqa: BLE001
                logger.exception('decide_batch id=%s failed', pid)
                results.append({
                    'id': pid, 'ok': False, 'error': 'internal error',
                })
        return Response({'decided': len(ids), 'results': results})
