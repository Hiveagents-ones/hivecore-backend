"""POST /api/v1/skill-test-runs/<run_id>/result/ — ECI test container callback.

The skill-test ECI container (see backend/scripts/skill_test_entry.sh)
mounts the skill bundle, runs ``claude --print "<scenario>"`` and POSTs
the captured output here. Token scope is bound to a single run_id so a
container can only write to its own SkillTestRun row.

Authentication: Bearer token minted by api._skill_test_run_auth.mint_token
at ECI launch time.
"""
from __future__ import annotations

import logging

from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from api._skill_test_run_auth import TokenInvalid, verify_token

logger = logging.getLogger(__name__)


class SkillTestRunResultView(APIView):
    """Endpoint that the ephemeral skill-test container POSTs to."""

    permission_classes = [AllowAny]  # inline bearer check

    def post(self, request, run_id):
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

        if str(payload['run_id']) != str(run_id):
            return Response(
                {'error': 'token scope does not match run_id'},
                status=status.HTTP_403_FORBIDDEN,
            )

        body = request.data or {}
        output = body.get('output')
        error_msg = body.get('error') or ''

        from execution.models import SkillTestRun
        try:
            run = SkillTestRun.objects.get(id=run_id)
        except SkillTestRun.DoesNotExist:
            return Response(
                {'error': 'run not found'},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Idempotency: only first POST wins for a given run_id.
        if run.status in (SkillTestRun.Status.COMPLETED, SkillTestRun.Status.FAILED):
            return Response(
                {'error': 'run already finalized', 'status': run.status},
                status=status.HTTP_409_CONFLICT,
            )

        if error_msg and not output:
            run.status = SkillTestRun.Status.FAILED
            run.error = str(error_msg)[:2000]
        else:
            run.status = SkillTestRun.Status.COMPLETED
            if output is not None:
                run.output = str(output)[:10000]  # cap to avoid runaway transcripts
        run.completed_at = timezone.now()
        run.save(update_fields=['status', 'output', 'error', 'completed_at'])
        logger.info(
            '[skill-test-run] %s finalized: status=%s output_len=%d',
            run_id, run.status, len(run.output or ''),
        )
        return Response({'ok': True, 'status': run.status})
