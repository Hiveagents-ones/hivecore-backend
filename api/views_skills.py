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
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response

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

    def get_serializer_context(self):
        """Inject ``with_metrics`` flag from query param.

        When ``?with_metrics=true`` is present the serializer will
        include aggregated ``metrics`` dict and ``lifecycle`` label for
        each skill.  Omitting the param (or any other value) keeps the
        response lean.

        Returns:
            `dict`:
                Context dict with ``with_metrics`` (`bool`) added.
        """
        ctx = super().get_serializer_context()
        ctx['with_metrics'] = (
            self.request.query_params.get('with_metrics', '').lower() == 'true'
        )
        return ctx

    def get_queryset(self):
        tenant = resolve_tenant(self.request)
        # Phase B §3.3 + stage-2 redesign:
        #   * Public catalog: only beta + production are visible
        #     across tenants (vetted skills).
        #   * Same-tenant: also expose ``experimental`` so the R4 LLM
        #     can reuse a skill the same project just auto-created in
        #     a prior round (otherwise the catalog appears empty and
        #     the LLM creates yet another near-duplicate).
        #   * ``retired`` is always hidden.
        public_tiers = [
            SkillRelease.Tier.BETA,
            SkillRelease.Tier.PRODUCTION,
        ]
        all_active_tiers = public_tiers + [SkillRelease.Tier.EXPERIMENTAL]
        qs = SkillRelease.objects.filter(is_current=True)
        if tenant is not None:
            qs = qs.filter(
                Q(is_public=True, tier__in=public_tiers)
                | Q(created_by_tenant=tenant, tier__in=all_active_tiers),
            )
        else:
            qs = qs.filter(is_public=True, tier__in=public_tiers)
        names = self.request.query_params.getlist('name')
        if names:
            qs = qs.filter(name__in=names)
        search = self.request.query_params.get('search')
        if search:
            qs = qs.filter(
                Q(name__icontains=search)
                | Q(description_short__icontains=search)
            )
        # 波 1: ?mine=true 限定自己 tenant 创建的 skill
        if self.request.query_params.get('mine', '').lower() == 'true':
            mine_tenant = resolve_tenant(self.request)
            if mine_tenant is not None:
                qs = qs.filter(created_by_tenant=mine_tenant)
            else:
                qs = qs.none()
        return qs.order_by('name')

    @action(detail=False, methods=['get'], url_path=r'by-name/(?P<name>[^/.]+)/bundle')
    def bundle(self, request, name=None):
        """Stream the tar.gz bundle of the current SkillRelease named ``name``.

        Used by the ECI orchestrator container's ``install_skill_bundle``
        helper to fetch a skill bundle over HTTP — the container has no
        Django ORM access, so it can't resolve the OSS key on its own.

        Args:
            request: DRF request (auth required).
            name (`str`): Skill name to resolve.

        Returns:
            `HttpResponse`:
                ``application/gzip`` body containing the tar.gz bytes.
                404 if no current release for that name in the tenant's
                visible catalog.
        """
        from django.http import HttpResponse
        from backend.cloud_storage import download_object

        # Wider lookup than the catalog UI: a freshly-created
        # experimental skill needs to be installable on the very same
        # round that created it. We only require is_current; the
        # catalog UI's stricter tier filter (beta/production) does not
        # apply here.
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
        if not rel.oss_key:
            return Response(
                {'error': 'skill has no oss_key'},
                status=status.HTTP_404_NOT_FOUND,
            )
        blob = download_object(rel.oss_key)
        if blob is None:
            return Response(
                {'error': 'oss download failed'},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        resp = HttpResponse(blob, content_type='application/gzip')
        resp['Content-Length'] = str(len(blob))
        resp['X-Skill-Sha256'] = rel.sha256 or ''
        resp['X-Skill-Version'] = rel.version or ''
        return resp

    @action(detail=True, methods=['get'], url_path='usage-stats')
    def usage_stats(self, request, pk=None):
        """Skill usage statistics over a rolling window.

        Roadmap §3.3 G3 cold-start D4. Returns ``invocation_count_total``
        and ``helpful_count_total`` aggregated from
        :class:`execution.models.SkillDailyMetric` (rolled-up by the daily
        Celery task ``orchestration.tasks.daily_skill_evaluation_task``).
        When no daily metric exists yet (cold start), falls back to summing
        raw ``SkillAdoptionRecord`` rows so the API does not 404 on a
        fresh skill.
        """
        from datetime import date, timedelta

        from django.db.models import Sum

        from execution.models import SkillAdoptionRecord, SkillDailyMetric

        skill = self.get_object()
        try:
            days = int(request.query_params.get('days', 30))
        except (TypeError, ValueError):
            days = 30
        days = min(max(days, 1), 365)
        start = date.today() - timedelta(days=days)

        daily_qs = SkillDailyMetric.objects.filter(
            skill_release=skill, date__gte=start,
        ).order_by('date')
        totals = daily_qs.aggregate(
            total_inv=Sum('invocation_count'),
            total_help=Sum('helpful_count'),
        )
        total_inv = totals['total_inv'] or 0
        total_help = totals['total_help'] or 0
        # Fallback: if no daily metrics yet, sum from raw adoption records
        if total_inv == 0:
            adoption_qs = SkillAdoptionRecord.objects.filter(
                skill_release=skill, recorded_at__date__gte=start,
            )
            total_inv = (
                adoption_qs.aggregate(s=Sum('invocation_count'))['s']
                or adoption_qs.count()
            )
            total_help = adoption_qs.filter(was_helpful=True).count()

        daily_series = [
            {
                'date': m.date.isoformat(),
                'invocation_count': m.invocation_count,
                'helpful_count': m.helpful_count,
                'llm_score': m.llm_quality_score,
            }
            for m in daily_qs
        ]
        return Response({
            'invocation_count_total': total_inv,
            'helpful_count_total': total_help,
            'daily_series': daily_series,
        })

    @action(detail=True, methods=['get'], url_path='test-report')
    def test_report(self, request, pk=None):
        """Latest multi-scenario test report for a skill (G2).

        Returns the aggregated report from
        :func:`orchestration.composer.skill_scenario_test.aggregate_test_report`
        over up to the 50 most recent test runs across all scenarios for
        the skill. 404 when no scenarios or no runs exist yet.
        """
        from execution.models import SkillTestRun, SkillTestScenario
        from orchestration.composer.skill_scenario_test import (
            aggregate_test_report,
        )

        skill = self.get_object()
        scenarios = SkillTestScenario.objects.filter(skill_release=skill)
        if not scenarios.exists():
            return Response(
                {'error': 'no test scenarios'},
                status=status.HTTP_404_NOT_FOUND,
            )
        runs = list(
            SkillTestRun.objects
            .filter(scenario__in=scenarios)
            .select_related('scenario')
            .order_by('-completed_at')[:50]
        )
        if not runs:
            return Response(
                {'error': 'no test runs yet'},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(aggregate_test_report(runs))
