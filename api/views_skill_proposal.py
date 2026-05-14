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

    @action(detail=True, methods=['post'], url_path='decide')
    def decide(self, request, round_id=None, pk=None):
        """Apply the user's decision (approve / reject) to this proposal.

        Returns 409 if the proposal has already been decided. On approve,
        writes :class:`ProjectSkillGrant` rows so the same skill is
        auto-permitted in subsequent rounds for this project (P6).

        Concurrency: the ``decided_at`` recheck and the call to
        :meth:`SkillProposal.decide` both run inside a single
        ``transaction.atomic()`` block, with the proposal row fetched via
        ``select_for_update()`` to serialise concurrent deciders. This
        matters in Task 7 where the orchestrator's auto-reject timeout
        can fire concurrently with a user manually deciding at the
        deadline.
        """
        er = self._get_round_or_404()
        # Cheap pre-check so we don't open a transaction for an obviously
        # missing pk; the authoritative existence/decided checks run under
        # the row lock below.
        if not er.skill_proposals.filter(pk=pk).exists():
            return Response({'detail': 'not found'}, status=404)
        s = SkillProposalDecideSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        final_skills = s.validated_data['final_skills']
        with transaction.atomic():
            # ``select_for_update()`` must run inside a transaction; Django
            # raises ``TransactionManagementError`` otherwise.
            sp = (
                er.skill_proposals
                .select_for_update()
                .filter(pk=pk)
                .first()
            )
            if sp is None:
                return Response({'detail': 'not found'}, status=404)
            if sp.decided_at is not None:
                return Response({'detail': 'already decided'}, status=409)
            sp.decide(final_skills=final_skills, decided_by=request.user)
            if final_skills:
                project = er.project
                for name in final_skills:
                    ProjectSkillGrant.objects.get_or_create(
                        project=project,
                        skill_name=name,
                        defaults={'granted_by_proposal': sp},
                    )
        return Response(SkillProposalSerializer(sp).data, status=200)
