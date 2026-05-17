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
