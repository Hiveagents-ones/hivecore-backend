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
            # Duplicate-name validation error is a 409 (P-G.5 P1).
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

        is_public = s.validated_data.get('is_public', True)

        # Phase B Track C: semantic dedup gate (public pool only).
        from django.conf import settings as dj_settings
        if (
            is_public
            and getattr(dj_settings, 'SKILL_DEDUP_ENABLED', True)
        ):
            try:
                from orchestration.composer.skill_dedup import check_duplicate_sync
                from orchestration._coupling_estimator import _llm_client_and_model

                judge_client, judge_model = _llm_client_and_model()
                dedup = check_duplicate_sync(
                    new_skill_metadata={
                        'name': s.validated_data['name'],
                        'description_short': s.validated_data.get('description_short', '')
                                              or s.validated_data.get('description', '')[:500],
                        'hivecore_type': s.validated_data['hivecore_type'],
                        'for_templates': s.validated_data.get('for_templates') or [],
                    },
                    judge_client=judge_client,
                    judge_model=judge_model,
                )
            except Exception as e:  # noqa: BLE001 — Phase B U2 fail-open
                logger.warning(
                    '[skill-dedup] failure, fail-open: %s', e,
                )
                dedup = {'is_duplicate': False}

            if dedup.get('is_duplicate'):
                similar = dedup['similar_to']
                return Response(
                    {
                        'error': 'duplicate_or_similar',
                        'code': 'SEMANTIC_DUPLICATE',
                        'similar_to': {
                            'name': similar.name,
                            'version': similar.version,
                            'description_short': (
                                similar.description_short
                                or similar.description[:500]
                            ),
                            'tier': similar.tier,
                            'cosine_similarity': round(
                                float(dedup['cosine_similarity']), 3,
                            ),
                        },
                        'judge_reason': dedup['judge_reason'],
                        'suggestion': (
                            'Use the existing skill by setting source=catalog, '
                            'OR refine the new skill to focus on a distinct '
                            'subarea not already covered.'
                        ),
                    },
                    status=status.HTTP_409_CONFLICT,
                )

        try:
            rel = SkillRelease.objects.create(
                **s.validated_data,
                tier=SkillRelease.Tier.EXPERIMENTAL,  # Phase B: enter experimental
                is_current=True,
                author_user=None,
                created_by_tenant=None,
            )
        except IntegrityError:
            # TOCTOU race on name (P-G.5 P1).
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

        # Phase B: trigger background embed + evaluation
        if is_public:
            from execution.services.skill_embedding import trigger_embed_skill
            trigger_embed_skill(rel)

        if getattr(dj_settings, 'SKILL_EVALUATION_ENABLED', True):
            try:
                from orchestration.tasks import evaluate_skill_release_task
                evaluate_skill_release_task.delay(rel.id)
            except ImportError:
                logger.warning(
                    '[skill-creator] evaluate_skill_release_task not yet '
                    'defined (Phase B Task 15) — skipping eval trigger'
                )

        logger.info(
            '[skill-creator] registered: %s@%s (id=%s, tier=%s, is_public=%s)',
            rel.name, rel.version, rel.id, rel.tier, rel.is_public,
        )
        return Response(
            {'id': rel.id, 'name': rel.name, 'version': rel.version,
             'tier': rel.tier, 'is_current': rel.is_current,
             'is_public': rel.is_public},
            status=status.HTTP_201_CREATED,
        )

    def attach_evaluation(self, request, name=None, *args, **kwargs):
        """PATCH /api/v1/skills/by-name/<name>/evaluation/

        Attach post-create evaluation metadata to the current
        SkillRelease for ``name``. Body accepts any subset of:

        * ``test_run_summary`` (dict): aggregated test report.
        * ``scenarios_dump`` (list): scenarios fed into the test.
        * ``quality_score`` (float 0-1): LLM judge overall score.
        * ``preview_md`` (str): markdown preview shown to catalog UI.
        * ``promote_to`` ('beta' | 'production'): if test_run_summary's
          ``pass_rate`` and ``quality_score`` cross the gate, promote
          the release tier so the catalog filter exposes it.

        Used by the in-container post-create evaluation pipeline (see
        ``orchestration.composer.skill_creator_trigger``).
        """
        rel = (
            SkillRelease.objects
            .filter(name=name, is_current=True)
            .order_by('-created_at')
            .first()
        )
        if rel is None:
            return Response(
                {'error': f'no current release for name={name!r}'},
                status=status.HTTP_404_NOT_FOUND,
            )
        body = request.data or {}
        updates: dict = {}
        for k in ('test_run_summary', 'scenarios_dump',
                  'quality_score', 'preview_md'):
            if k in body:
                updates[k] = body[k]
        if updates:
            from django.utils import timezone
            for k, v in updates.items():
                setattr(rel, k, v)
            rel.evaluated_at = timezone.now()
            rel.save(update_fields=list(updates.keys()) + ['evaluated_at'])

        # Auto-promote: experimental -> beta when both gates pass.
        promote_to = body.get('promote_to')
        if (
            rel.tier == SkillRelease.Tier.EXPERIMENTAL
            and (rel.quality_score or 0) >= 0.6
            and isinstance(rel.test_run_summary, dict)
            and (rel.test_run_summary.get('pass_rate') or 0) >= 0.6
            and promote_to in (None, SkillRelease.Tier.BETA)
        ):
            rel.tier = SkillRelease.Tier.BETA
            rel.is_public = True
            rel.save(update_fields=['tier', 'is_public'])
            logger.info(
                '[skill-creator] promoted %s@%s experimental -> beta '
                '(quality=%.2f pass_rate=%.2f)',
                rel.name, rel.version,
                rel.quality_score or 0,
                (rel.test_run_summary or {}).get('pass_rate') or 0,
            )

        return Response(
            {
                'id': rel.id,
                'name': rel.name,
                'tier': rel.tier,
                'quality_score': rel.quality_score,
                'evaluated_at': rel.evaluated_at,
            },
            status=status.HTTP_200_OK,
        )
