"""Skill catalog viewset (P-G.4 Task 3).

Read-only ``GET /api/v1/skills/`` endpoint that returns every skill the
current tenant may pick from in the proposal UI (P7: "user can choose
any skill, not just proposed ones"). Publishing of skill releases is
governed by ``register_skill_release`` — this endpoint is strictly
read-only.

Kept in a sibling module (``views_skills.py``) rather than a ``views/``
subpackage so we don't have to restructure the 3.5k-line ``api/views.py``
and migrate all ``from api.views import ...`` callers.
"""
from django.db.models import Q
from rest_framework import permissions, viewsets
from rest_framework.pagination import PageNumberPagination

from execution.models import SkillRelease

from ._tenant_utils import resolve_tenant
from .serializers_skills import SkillCatalogSerializer


class SkillCatalogPagination(PageNumberPagination):
    """Pagination defaults for the catalog (100/page, cap 500)."""

    page_size = 100
    page_size_query_param = 'page_size'
    max_page_size = 500


class SkillCatalogViewSet(viewsets.ReadOnlyModelViewSet):
    """Read-only catalog of skills the current tenant may install.

    Returns the union of:
      * platform skills (``created_by_tenant IS NULL``)
      * skills authored by the user's tenant
    filtered to ``is_current=True`` and ``tier != retired``.

    Source references:
      * :class:`execution.models.SkillRelease` — model
        (``execution/models.py:1208``).
      * ``Tier.RETIRED`` — ``execution/models.py:1236``.
    """

    serializer_class = SkillCatalogSerializer
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = SkillCatalogPagination

    def get_queryset(self):
        tenant = resolve_tenant(self.request)
        # Phase B §3.3: only beta + production are LLM-visible.
        # experimental = evaluating; retired = withdrawn.
        qs = SkillRelease.objects.filter(
            is_current=True,
            tier__in=[
                SkillRelease.Tier.BETA,
                SkillRelease.Tier.PRODUCTION,
            ],
        )
        if tenant is not None:
            # Public pool (is_public=True) + tenant's own private skills.
            qs = qs.filter(
                Q(is_public=True)
                | Q(created_by_tenant=tenant),
            )
        else:
            qs = qs.filter(is_public=True)
        names = self.request.query_params.getlist('name')
        if names:
            qs = qs.filter(name__in=names)
        search = self.request.query_params.get('search')
        if search:
            qs = qs.filter(
                Q(name__icontains=search)
                | Q(description_short__icontains=search)
            )
        return qs.order_by('name')
