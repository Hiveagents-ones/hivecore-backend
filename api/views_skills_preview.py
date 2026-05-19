"""POST /skills/{name}/eval-and-preview/ — ECI orchestrator entry.

Fire-and-forget: the orchestrator's R4 stage calls this after creating
an auto-skill, then continues with R5 without waiting. The pipeline
runs in the background and the SkillRelease row gets updated when done.
"""
from django.http import Http404
from rest_framework import permissions, status, views
from rest_framework.response import Response

from execution.models import SkillRelease
from orchestration.tasks import unified_skill_pipeline


class SkillEvalAndPreviewView(views.APIView):
    """ECI orchestrator entry point — enqueue eval+preview pipeline."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, name: str):
        rel = SkillRelease.objects.filter(
            name=name, is_current=True,
        ).order_by('-created_at').first()
        if rel is None:
            raise Http404(f'no current release for skill={name!r}')

        async_result = unified_skill_pipeline.apply_async(kwargs={
            'mode': 'evaluate',
            'skill_release_id': str(rel.id),
            'tenant_id': str(rel.created_by_tenant_id or ''),
            'reason': request.data.get('reason', ''),
            'centrifugo_channel': None,  # ECI doesn't subscribe
            'reuse_feedback': False,
        })

        return Response(
            {'task_id': async_result.id, 'status': 'queued'},
            status=status.HTTP_202_ACCEPTED,
        )
