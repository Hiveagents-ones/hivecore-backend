"""Creator Dashboard API (Roadmap §3.3 创作者仪表盘, API 套 3).

User-scoped dashboard endpoints for skill authors. Three actions exposed
as flat ``/api/v1/me/...`` paths:

* ``GET /me/authored-skills/`` — list skills the current user authored,
  with per-skill aggregate adoption + helpful rate.
* ``GET /me/skill-adoption-curve/`` — daily series + overall totals +
  top skills over a rolling window.
* ``GET /me/skill-failure-modes/`` — aggregated failure descriptions
  (from ``SkillDailyMetric.common_failure_modes`` and low-scoring test
  runs) with sample outputs.

All endpoints scope results to ``SkillRelease.author_user == request.user``
so a user can only see their own skills' analytics.
"""
from __future__ import annotations

from datetime import date, timedelta

from django.db.models import Sum
from rest_framework import permissions, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from execution.models import (
    SkillAdoptionRecord,
    SkillDailyMetric,
    SkillRelease,
    SkillTestRun,
)


class CreatorDashboardViewSet(viewsets.GenericViewSet):
    """Read-only dashboard scoped to ``request.user`` as skill author."""

    permission_classes = [permissions.IsAuthenticated]

    @action(detail=False, methods=['get'], url_path='authored-skills')
    def authored_skills(self, request):
        """List skills authored by the current user.

        Optional query params:
            * ``tier``: filter by SkillRelease tier
              (``production``/``beta``/``experimental``/``retired``).
        """
        skills = SkillRelease.objects.filter(author_user=request.user)
        tier_filter = request.query_params.get('tier')
        if tier_filter:
            skills = skills.filter(tier=tier_filter)
        items = []
        for sk in skills.order_by('-created_at'):
            total_inv = (
                SkillAdoptionRecord.objects
                .filter(skill_release=sk)
                .aggregate(s=Sum('invocation_count'))['s']
                or 0
            )
            helpful = SkillAdoptionRecord.objects.filter(
                skill_release=sk, was_helpful=True,
            ).count()
            helpful_rate = (helpful / total_inv) if total_inv else 0.0
            items.append({
                'skill_release_id': sk.id,
                'name': sk.name,
                'version': sk.version,
                'tier': sk.tier,
                'is_public': sk.is_public,
                'created_at': sk.created_at.isoformat(),
                'total_invocations': total_inv,
                'helpful_rate': round(helpful_rate, 3),
                'quality_score': sk.quality_score,
            })
        return Response({'count': len(items), 'results': items})

    @action(detail=False, methods=['get'], url_path='skill-adoption-curve')
    def adoption_curve(self, request):
        """Aggregate adoption curve over a rolling window.

        Query params:
            * ``days`` (default 30, clamped to [1, 365]): window size.
            * ``skill_id``: limit to one of the user's authored skills.
        """
        try:
            days = int(request.query_params.get('days', 30))
        except (TypeError, ValueError):
            days = 30
        days = min(max(days, 1), 365)
        skill_id = request.query_params.get('skill_id')

        skills_q = SkillRelease.objects.filter(author_user=request.user)
        if skill_id:
            skills_q = skills_q.filter(id=skill_id)
        skill_ids = list(skills_q.values_list('id', flat=True))
        if not skill_ids:
            return Response({
                'overall': {'invocations_total': 0, 'helpful_rate': 0.0},
                'per_day': [],
                'top_skills': [],
            })

        start = date.today() - timedelta(days=days)
        daily = (
            SkillDailyMetric.objects
            .filter(skill_release_id__in=skill_ids, date__gte=start)
            .values('date')
            .annotate(
                invocations=Sum('invocation_count'),
                helpful=Sum('helpful_count'),
            )
            .order_by('date')
        )
        per_day = []
        for d in daily:
            inv = d['invocations'] or 0
            helpful = d['helpful'] or 0
            per_day.append({
                'date': d['date'].isoformat(),
                'invocations': inv,
                'helpful_rate': round(helpful / inv, 3) if inv > 0 else 0.0,
            })

        agg = SkillDailyMetric.objects.filter(
            skill_release_id__in=skill_ids, date__gte=start,
        ).aggregate(
            total_inv=Sum('invocation_count'),
            total_help=Sum('helpful_count'),
        )
        total_inv = agg['total_inv'] or 0
        total_help = agg['total_help'] or 0

        top_q = (
            SkillDailyMetric.objects
            .filter(skill_release_id__in=skill_ids, date__gte=start)
            .values('skill_release_id', 'skill_release__name')
            .annotate(invocations=Sum('invocation_count'))
            .order_by('-invocations')[:5]
        )
        top_skills = [
            {
                'skill_id': item['skill_release_id'],
                'name': item['skill_release__name'],
                'invocations': item['invocations'] or 0,
            }
            for item in top_q
        ]

        return Response({
            'overall': {
                'invocations_total': total_inv,
                'helpful_rate': round(
                    (total_help / total_inv) if total_inv else 0.0, 3,
                ),
            },
            'per_day': per_day,
            'top_skills': top_skills,
        })

    @action(detail=False, methods=['get'], url_path='skill-failure-modes')
    def failure_modes(self, request):
        """Aggregate failure descriptions from daily metrics + test runs.

        Pulls ``common_failure_modes`` from :class:`SkillDailyMetric` and
        low-scoring (``llm_score < 0.6``) :class:`SkillTestRun` rows for
        the user's authored skills, then returns the top 10 descriptions
        with up to 3 sample outputs each.
        """
        skill_id = request.query_params.get('skill_id')
        skills_q = SkillRelease.objects.filter(author_user=request.user)
        if skill_id:
            skills_q = skills_q.filter(id=skill_id)
        skill_ids = list(skills_q.values_list('id', flat=True))

        modes_count: dict[str, int] = {}
        sample_outputs: dict[str, list] = {}

        for m in SkillDailyMetric.objects.filter(
            skill_release_id__in=skill_ids,
        ).iterator():
            for mode in (m.common_failure_modes or []):
                desc = mode if isinstance(mode, str) else (
                    mode.get('description', '') if isinstance(mode, dict)
                    else ''
                )
                if not desc:
                    continue
                modes_count[desc] = modes_count.get(desc, 0) + 1

        for run in (
            SkillTestRun.objects
            .filter(
                scenario__skill_release_id__in=skill_ids,
                llm_score__lt=0.6,
            )
            .select_related('scenario')
            .order_by('-completed_at')[:20]
        ):
            desc = run.llm_reason or 'low score'
            modes_count[desc] = modes_count.get(desc, 0) + 1
            sample_outputs.setdefault(desc, []).append(run.output[:500])

        failure_modes = [
            {
                'description': desc,
                'count': count,
                'sample_outputs': sample_outputs.get(desc, [])[:3],
            }
            for desc, count in sorted(
                modes_count.items(), key=lambda x: -x[1],
            )[:10]
        ]
        return Response({'failure_modes': failure_modes})
