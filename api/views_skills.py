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

from .serializers_skills import SkillCatalogSerializer


class SkillCatalogPagination(PageNumberPagination):
    """Pagination defaults for the catalog (100/page, cap 500)."""

    page_size = 100
    page_size_query_param = 'page_size'
    max_page_size = 500


def _resolve_tenant(request):
    """Resolve the tenant for the current request.

    Two-step lookup, mirroring the codebase's existing convention
    (see ``tenants.mixins.TenantQuerySetMixin`` + ``TenantMiddleware``):

    1. ``request.tenant`` — set by :class:`tenants.middleware.TenantMiddleware`
       for API-key / subdomain authenticated requests.
    2. ``request.user.tenant_profile.tenant`` — the
       :class:`tenants.models.TenantUser` ``OneToOneField`` with
       ``related_name='tenant_profile'`` (see ``tenants/models.py:198``).
       Used for session / JWT / ``force_authenticate`` flows where
       middleware doesn't run or doesn't have enough info.

    Args:
        request:
            The DRF request object.

    Returns:
        :class:`tenants.models.Tenant` or None when the user has no
        tenant association.
    """
    tenant = getattr(request, 'tenant', None)
    if tenant is not None:
        return tenant
    user = getattr(request, 'user', None)
    if user is None or not user.is_authenticated:
        return None
    profile = getattr(user, 'tenant_profile', None)
    if profile is None:
        return None
    return profile.tenant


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
        tenant = _resolve_tenant(self.request)
        qs = SkillRelease.objects.filter(
            is_current=True,
        ).exclude(tier=SkillRelease.Tier.RETIRED)
        if tenant is not None:
            qs = qs.filter(
                Q(created_by_tenant__isnull=True)
                | Q(created_by_tenant=tenant),
            )
        else:
            qs = qs.filter(created_by_tenant__isnull=True)
        return qs.order_by('name')
