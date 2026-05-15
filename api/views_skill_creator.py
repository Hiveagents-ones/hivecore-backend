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

from django.db import IntegrityError
from rest_framework import permissions, status, viewsets
from rest_framework.response import Response

from api.serializers_skill_creator import (
    DUPLICATE_SKILL_NAME_CODE,
    SkillCreateSerializer,
)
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

    def create(self, request, *args, **kwargs):
        s = SkillCreateSerializer(data=request.data)
        if not s.is_valid():
            # Duplicate-name validation error is a 409 (P1). Key off the
            # error ``code`` (set by the serializer with
            # ``DUPLICATE_SKILL_NAME_CODE``) rather than the message
            # text so the 409 contract survives copy edits. DRF preserves
            # the ``code`` attribute on each child ``ErrorDetail`` even
            # after wrapping in the outer ``ValidationError``.
            name_errors = s.errors.get('name', [])
            is_duplicate = any(
                getattr(e, 'code', None) == DUPLICATE_SKILL_NAME_CODE
                for e in name_errors
            )
            return Response(
                s.errors,
                status=(
                    status.HTTP_409_CONFLICT
                    if is_duplicate
                    else status.HTTP_400_BAD_REQUEST
                ),
            )
        try:
            rel = SkillRelease.objects.create(
                **s.validated_data,
                tier='production',
                is_current=True,
                author_user=None,
                created_by_tenant=None,
            )
        except IntegrityError:
            # TOCTOU race: ``validate_name`` saw the name was free but a
            # concurrent writer registered it before our ``create()``
            # landed. ``skill_one_current_per_name_tier`` (the unique
            # constraint at execution/models.py:1354) rejects the
            # insert. Surface as 409 with the same structured payload
            # ``validate_name`` would have produced so the LLM
            # rename-and-retry loop is uniform across both code paths.
            name = s.validated_data.get('name', '')
            logger.info(
                '[skill-creator] race lost on duplicate name=%s', name,
            )
            return Response(
                {'name': [
                    f"Skill name '{name}' already exists. "
                    f"Propose a more specific name and retry."
                ]},
                status=status.HTTP_409_CONFLICT,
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
