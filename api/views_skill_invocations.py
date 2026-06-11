"""POST /api/v1/skill-invocations/ — Stop-hook callback from agent containers.

The agent container's Claude Code Stop hook scans the just-finished
session transcript for occurrences of mounted skill names, then POSTs
the per-skill counts here. This view accumulates them into
:class:`execution.models.SkillAdoptionRecord` rows.

Authentication uses a one-shot HMAC token minted at round start by the
orchestrator and written into the agent's home volume as
``skill_invocation_meta.json``. See ``api._skill_invocation_auth``.
"""
from __future__ import annotations

import logging

from django.db.models import F
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from api._skill_invocation_auth import TokenInvalid, verify_token

logger = logging.getLogger(__name__)


class SkillInvocationView(APIView):
    """Endpoint the agent Stop hook posts to."""

    # Auth is handled inline via Bearer token in the Authorization header.
    permission_classes = [AllowAny]

    def post(self, request):
        auth = request.headers.get('Authorization', '')
        if not auth.startswith('Bearer '):
            return Response(
                {'error': 'missing bearer token'},
                status=status.HTTP_401_UNAUTHORIZED,
            )
        token = auth[len('Bearer '):].strip()
        try:
            payload = verify_token(token)
        except TokenInvalid as exc:
            return Response(
                {'error': f'token invalid: {exc}'},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        body = request.data or {}
        project_id_raw = body.get('project_id')
        round_seq_raw = body.get('round_seq')
        agent_id = str(body.get('agent_id', ''))
        invocations = body.get('skill_invocations') or {}

        if project_id_raw is None or round_seq_raw is None or not agent_id:
            return Response(
                {'error': 'missing required field(s)'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Cast for FK / int field matching
        try:
            project_id = int(project_id_raw)
            round_seq = int(round_seq_raw)
        except (TypeError, ValueError):
            return Response(
                {'error': 'project_id and round_seq must be int'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Token scope must match the body claim.
        if (
            str(project_id) != str(payload['project_id'])
            or round_seq != int(payload['round_seq'])
            or agent_id != str(payload['agent_id'])
        ):
            return Response(
                {'error': 'token scope does not match body'},
                status=status.HTTP_403_FORBIDDEN,
            )

        if not isinstance(invocations, dict) or not invocations:
            return Response({'updated': 0}, status=status.HTTP_200_OK)

        from execution.models import SkillAdoptionRecord, SkillRelease

        # Resolve skill names to current SkillRelease rows in one query.
        name_to_release = {
            rel.name: rel
            for rel in SkillRelease.objects.filter(
                name__in=list(invocations.keys()),
                is_current=True,
            )
        }

        updated = 0
        for skill_name, count in invocations.items():
            try:
                count_int = int(count)
            except (TypeError, ValueError):
                continue
            if count_int <= 0:
                continue
            rel = name_to_release.get(str(skill_name))
            if rel is None:
                # Unknown skill — skip silently. Hook may have read a
                # stale meta file from before the skill was removed.
                continue
            rec, _ = SkillAdoptionRecord.objects.get_or_create(
                project_id=project_id,
                round_seq=round_seq,
                agent_runtime_id=agent_id,
                skill_release=rel,
                defaults={'invocation_count': 0},
            )
            SkillAdoptionRecord.objects.filter(pk=rec.pk).update(
                invocation_count=F('invocation_count') + count_int,
            )
            updated += 1
        logger.info(
            '[skill-invocations] project=%s round=%s agent=%s updated=%d',
            project_id, round_seq, agent_id, updated,
        )
        return Response({'updated': updated}, status=status.HTTP_200_OK)
