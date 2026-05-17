"""Assembly API 套 4: 推荐 / 预览装配 / 确认 skills (Roadmap §3.2 装配阶段)."""
from __future__ import annotations

import logging

from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

logger = logging.getLogger(__name__)


class SkillAssemblyViewSet(viewsets.GenericViewSet):
    """Project-scoped Assembly API 套 4.

    Mounted via explicit ``path()`` entries in :mod:`api.urls` rather than
    a router because all three endpoints are project-scoped detail actions
    that operate on the same ``<int:pk>`` (project id) but don't need a
    list endpoint.
    """

    permission_classes = [permissions.IsAuthenticated]

    @action(detail=True, methods=['post'], url_path='recommend-skills')
    def recommend(self, request, pk=None):
        """Return ranked skill presets for the requested role."""
        from api.serializers_skill_assembly import (
            RecommendSkillsRequestSerializer,
        )

        s = RecommendSkillsRequestSerializer(data=request.data)
        s.is_valid(raise_exception=True)

        from django.db.models import Q

        from execution.models import SkillRelease

        role = s.validated_data['target_role']
        tenant = getattr(request, 'tenant', None)

        # Naive recommendation: top current beta/production skills for the
        # role's template, scoped to public pool + tenant's private skills.
        qs = SkillRelease.objects.filter(
            is_current=True,
            tier__in=['beta', 'production'],
        )
        if tenant is not None:
            qs = qs.filter(Q(is_public=True) | Q(created_by_tenant=tenant))
        else:
            qs = qs.filter(is_public=True)

        # Universal skills (for_templates=[]) match every role.
        qs_for_role = qs.filter(
            Q(for_templates=[]) | Q(for_templates__contains=[role])
        )[:5]
        skills_list = list(qs_for_role)
        presets = [{
            'preset_id': 'default',
            'role': role,
            'skill_ids': [sk.name for sk in skills_list],
            'rationale': f'Top {len(skills_list)} skills available for {role}',
            'body_tier': 'workshop',
        }]
        return Response({'presets': presets})

    @action(detail=True, methods=['post'], url_path='preview-assembly')
    def preview(self, request, pk=None):
        """Dry-run an assembly: warnings, derived tier, item counts."""
        from api.serializers_skill_assembly import (
            PreviewAssemblyRequestSerializer,
        )

        s = PreviewAssemblyRequestSerializer(data=request.data)
        s.is_valid(raise_exception=True)

        from execution.models import SkillRelease

        skill_ids = s.validated_data['skill_ids']
        skills = list(
            SkillRelease.objects.filter(name__in=skill_ids, is_current=True)
        )
        unresolved = set(skill_ids) - {sk.name for sk in skills}

        warnings = []
        if unresolved:
            warnings.append({
                'code': 'unresolved',
                'message': f'Unknown skill_ids: {sorted(unresolved)}',
                'severity': 'error',
                'related': sorted(unresolved),
            })

        # Persona-conflict heuristic: more than one persona on the same
        # agent is contradictory.
        personas = [sk for sk in skills if sk.hivecore_type == 'persona']
        if len(personas) > 1:
            warnings.append({
                'code': 'multiple_personas',
                'message': (
                    f'Multiple persona skills loaded: '
                    f'{[p.name for p in personas]}'
                ),
                'severity': 'warning',
                'related': [p.name for p in personas],
            })

        # Derive body tier as max over installed skills.
        body_tiers = [
            'sandboxed', 'reader', 'communicator', 'workshop', 'admin',
        ]
        max_tier = 'sandboxed'
        for sk in skills:
            if sk.hivecore_tier in body_tiers:
                if (
                    body_tiers.index(sk.hivecore_tier)
                    > body_tiers.index(max_tier)
                ):
                    max_tier = sk.hivecore_tier

        preview_lines = [
            (sk.description_short or sk.name) for sk in skills
        ]
        return Response({
            'derived_body_tier': max_tier,
            'skill_files_count': len(
                [sk for sk in skills if sk.hivecore_type == 'knowledge']
            ),
            'mcp_servers_count': len(
                [sk for sk in skills if sk.hivecore_type == 'tools']
            ),
            'hooks_count': len(
                [sk for sk in skills if sk.hivecore_type == 'gates']
            ),
            'claude_md_preview': '\n'.join(preview_lines)[:1000],
            'warnings': warnings,
        })

    @action(detail=True, methods=['post'], url_path='confirm-skills')
    def confirm(self, request, pk=None):
        """Persist user-confirmed skills as adoption records."""
        from api.models import Project
        from api.serializers_skill_assembly import (
            ConfirmSkillsRequestSerializer,
        )
        from execution.models import SkillAdoptionRecord, SkillRelease

        s = ConfirmSkillsRequestSerializer(data=request.data)
        s.is_valid(raise_exception=True)

        try:
            project = Project.objects.get(pk=pk)
        except Project.DoesNotExist:
            return Response(
                {'error': 'project not found'},
                status=status.HTTP_404_NOT_FOUND,
            )

        agent_id = s.validated_data['agent_runtime_id']
        skill_ids = s.validated_data['skill_ids']
        resolved = list(
            SkillRelease.objects.filter(name__in=skill_ids, is_current=True)
        )
        resolved_names = {r.name for r in resolved}

        count = 0
        for rel in resolved:
            SkillAdoptionRecord.objects.create(
                skill_release=rel,
                project=project,
                round_seq=0,
                agent_runtime_id=agent_id,
                invocation_count=1,
            )
            count += 1

        return Response({
            'confirmed': True,
            'count': count,
            'unresolved': sorted(set(skill_ids) - resolved_names),
        })
