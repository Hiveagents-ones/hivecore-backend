"""Skill creation endpoint (P-G.5).

Sibling-module style. Used by ECI orchestrator container's
skillscreator pipeline. Creates SkillRelease as platform-owned
(author_user=None, created_by_tenant=None, tier=production,
is_current=True).

Routing note: this viewset is wired to the flat ``skills/`` path in
``api/urls.py`` BEFORE the router-included catalog viewset. Because
Django resolves urlpatterns top-down and matches by URL only (not
verb), a path that only declares ``{"post": "create"}`` would shadow
``GET /skills/`` and return 405. To keep the catalog endpoint working,
this viewset also implements ``list`` and delegates to
:class:`api.views_skills.SkillCatalogViewSet` for the queryset/serializer
logic. The router-registered catalog still handles ``GET /skills/<pk>/``.
"""

from __future__ import annotations

import logging

from rest_framework import permissions, status, viewsets
from rest_framework.response import Response

from api.serializers_skill_creator import SkillCreateSerializer
from execution.models import SkillRelease

logger = logging.getLogger(__name__)


class SkillCreatorViewSet(viewsets.GenericViewSet):
    """Platform-skill registration via HTTP, plus catalog list passthrough.

    The catalog viewset (api/views_skills.py:SkillCatalogViewSet) is
    read-only by design; this one handles writes from the ECI container.
    Authentication is required but the actor is the system user driving
    the round (or a service identity in the future).

    ``list`` is forwarded to the catalog viewset so that the flat path
    in ``api/urls.py`` (which shadows the router's ``GET /skills/`` by
    URL order) preserves the catalog behaviour.
    """

    serializer_class = SkillCreateSerializer
    permission_classes = [permissions.IsAuthenticated]

    def list(self, request, *args, **kwargs):
        """Delegate to the catalog viewset's list semantics."""
        # Lazy import to avoid module-level cycle with views_skills.
        from api.views_skills import SkillCatalogViewSet

        view = SkillCatalogViewSet()
        view.request = request
        view.kwargs = kwargs
        view.format_kwarg = None
        view.action = 'list'
        return view.list(request, *args, **kwargs)

    def create(self, request):
        s = SkillCreateSerializer(data=request.data)
        if not s.is_valid():
            # Duplicate-name validation error is a 409 (P1).
            name_errors = s.errors.get('name', [])
            is_duplicate = any(
                'already exists' in str(e) for e in name_errors
            )
            return Response(
                s.errors,
                status=(
                    status.HTTP_409_CONFLICT
                    if is_duplicate
                    else status.HTTP_400_BAD_REQUEST
                ),
            )
        rel = SkillRelease.objects.create(
            **s.validated_data,
            tier='production',
            is_current=True,
            author_user=None,
            created_by_tenant=None,
        )
        logger.info(
            '[skill-creator] platform skill registered: %s@%s (id=%s)',
            rel.name, rel.version, rel.id,
        )
        return Response(
            {'id': rel.id, 'name': rel.name, 'version': rel.version,
             'tier': rel.tier, 'is_current': rel.is_current},
            status=status.HTTP_201_CREATED,
        )
