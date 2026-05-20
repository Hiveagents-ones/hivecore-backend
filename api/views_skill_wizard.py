"""Skill Wizard API ViewSet (Roadmap 阶段 2 G5 T7).

API 套 1: user-scoped conversational sessions for creating skills.
"""
from __future__ import annotations

import logging
import uuid as _uuid
from datetime import datetime, timedelta, timezone

from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

_ALLOWED_MIMES = {
    'text/x-python',
    'text/javascript',
    'text/markdown',
    'text/plain',
}
_MAX_BYTES = 5 * 1024 * 1024  # 5 MB


def _sign_oss_put(oss_key: str, expires_seconds: int = 600) -> tuple[str, str]:
    """Return (signed_put_url, iso_expires_at) for an OSS PUT.

    Wraps the existing OSS signing helper; isolated as a module-level
    function so tests can patch it cleanly.

    Args:
        oss_key (`str`):
            OSS object key (path under bucket).
        expires_seconds (`int`, optional):
            URL validity window in seconds.

    Returns:
        `tuple[str, str]`:
            ``(url, expires_at_iso)``.
    """
    from orchestration._oss_signing import _get_oss_bucket

    bucket = _get_oss_bucket()
    url = bucket.sign_url('PUT', oss_key, expires_seconds, slash_safe=True)
    expires_at = (
        datetime.now(timezone.utc) + timedelta(seconds=expires_seconds)
    ).isoformat()
    return url, expires_at

def _head_oss_object(oss_key: str) -> dict:
    """HEAD an OSS object; return ``{exists: bool, size: int | None}``.

    Args:
        oss_key (`str`):
            OSS object key.

    Returns:
        `dict`:
            ``{exists: True, size: int}`` or ``{exists: False}``.
    """
    from orchestration._oss_signing import _get_oss_bucket
    bucket = _get_oss_bucket()
    try:
        meta = bucket.head_object(oss_key)
        return {'exists': True, 'size': meta.content_length}
    except Exception:  # noqa: BLE001 — OSS NotFound / network errors
        return {'exists': False}


from api.serializers_skill_wizard import (
    SkillCreatorPublishSerializer,
    SkillCreatorSessionSerializer,
    SkillCreatorTurnSerializer,
)
from execution.models import SkillCreatorSession
from orchestration.tasks import unified_skill_pipeline  # for test patching

logger = logging.getLogger(__name__)


class SkillCreatorSessionViewSet(viewsets.ModelViewSet):
    """API 套 1: Skill Wizard. User-scoped sessions for conversational creation."""

    serializer_class = SkillCreatorSessionSerializer
    permission_classes = [permissions.IsAuthenticated]
    lookup_field = 'id'

    def get_queryset(self):
        return SkillCreatorSession.objects.filter(user=self.request.user)

    def perform_create(self, serializer):
        tenant = getattr(self.request, 'tenant', None)
        serializer.save(user=self.request.user, tenant=tenant)

    @action(detail=True, methods=['post'], url_path='turn')
    def submit_turn(self, request, id=None):
        session = self.get_object()
        if session.status in (
            session.Status.PUBLISHED,
            session.Status.ABANDONED,
        ):
            return Response(
                {'error': f'session in terminal status: {session.status}'},
                status=status.HTTP_409_CONFLICT,
            )
        s = SkillCreatorTurnSerializer(data=request.data)
        if not s.is_valid():
            return Response(s.errors, status=status.HTTP_400_BAD_REQUEST)

        session.history.append(
            {"role": "user", "content": s.validated_data['message']}
        )

        from orchestration._coupling_estimator import _llm_client_and_model
        from orchestration.composer.skill_creator_dialogue import (
            advance_session_turn_sync,
            apply_action_to_session,
        )

        client, model = _llm_client_and_model()
        try:
            action_result = advance_session_turn_sync(
                session=session,
                user_message=s.validated_data['message'],
                llm_client=client,
                llm_model=model,
            )
        except Exception as exc:  # noqa: BLE001 — LLM transport failures
            logger.exception('[skill-wizard] LLM dialogue failed: %s', exc)
            return Response(
                {'error': 'dialogue engine unavailable', 'detail': str(exc)},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        apply_action_to_session(session, action_result)
        session.save()
        return Response(
            {
                'assistant_action': action_result['action'],
                'assistant_message': action_result['message'],
                'draft_metadata': session.draft_metadata,
                'status': session.status,
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=['post', 'get'], url_path='preview')
    def preview(self, request, id=None):
        """GET: poll preview status from DB. POST: enqueue unified_skill_pipeline."""
        if request.method == 'GET':
            return self._preview_status(request)
        return self._preview_enqueue(request)

    def _preview_status(self, request):
        """Return current preview state read directly from DB.

        Returns:
            200 with { status, preview_html_url, benchmark, eval_log }
        """
        session = self.get_object()
        latest_stage = 'pending'
        if session.eval_log:
            latest_stage = session.eval_log[-1].get('stage', 'pending')
        return Response({
            'status': latest_stage,
            'preview_html_url': session.preview_html_url,
            'benchmark': session.benchmark or {},
            'eval_log': session.eval_log or [],
        }, status=status.HTTP_200_OK)

    def _preview_enqueue(self, request):
        """Enqueue unified_skill_pipeline for this session.

        Body:
            { "reuse_feedback": bool, "mode": "create"|"evaluate" (optional) }

        Returns 202 with:
            { task_id, centrifugo_channel, centrifugo_token }
        """
        from observability.centrifugo import mint_subscription_token

        session = self.get_object()
        if not session.draft_skill_md_body:
            return Response(
                {'error': 'draft not ready'},
                status=status.HTTP_409_CONFLICT,
            )

        mode = request.data.get('mode', 'create')
        reuse_feedback = bool(request.data.get('reuse_feedback', False))
        channel = f'wizard-preview:{session.id}'

        async_result = unified_skill_pipeline.apply_async(kwargs={
            'mode': mode,
            'session_id': str(session.id),
            'tenant_id': str(session.tenant_id),
            'reason': (session.draft_metadata or {}).get(
                'description_hint', '',
            ),
            'centrifugo_channel': channel,
            'reuse_feedback': reuse_feedback,
        })

        session.status = session.Status.TESTING
        session.save(update_fields=['status'])

        return Response(
            {
                'task_id': async_result.id,
                'centrifugo_channel': channel,
                'centrifugo_token': mint_subscription_token(
                    channel, user_id=str(request.user.id),
                ),
            },
            status=status.HTTP_202_ACCEPTED,
        )

    @action(detail=True, methods=['get'], url_path='test-report')
    def test_report(self, request, id=None):
        session = self.get_object()
        if not session.test_run_summary:
            return Response(
                {'error': 'no test report'},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(session.test_run_summary)

    @action(detail=True, methods=['post'], url_path='publish')
    def publish(self, request, id=None):
        session = self.get_object()
        if session.status not in (
            session.Status.DRAFT_READY,
            session.Status.TEST_DONE,
        ):
            return Response(
                {'error': f'cannot publish from status {session.status}'},
                status=status.HTTP_409_CONFLICT,
            )
        if not session.draft_skill_md_body or not session.draft_metadata.get('name'):
            return Response(
                {'error': 'draft incomplete (name + body required)'},
                status=status.HTTP_409_CONFLICT,
            )
        s = SkillCreatorPublishSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        # Defer: call publish.create_and_publish_skill (existing function)
        # For now, simple SkillRelease.create
        from execution.models import SkillRelease

        md = session.draft_metadata
        rel = SkillRelease.objects.create(
            name=md['name'],
            version=s.validated_data['version'],
            oss_key=f"skills/{md['name']}/{s.validated_data['version']}.tar.gz",
            hivecore_type=md.get('hivecore_type', 'knowledge'),
            hivecore_tier='workshop',
            for_templates=md.get('for_templates') or [],
            description=session.draft_skill_md_body,
            description_short=md.get('description_short', ''),
            is_public=s.validated_data['is_public'],
            is_current=True,
            tier='experimental',
            author_user=request.user,
            created_by_tenant=getattr(request, 'tenant', None),
            price_credits=s.validated_data['price_credits'],
            tags=s.validated_data['tags'],
        )
        session.published_skill_release = rel
        session.status = session.Status.PUBLISHED
        session.save()
        return Response(
            {
                'skill_release_id': rel.id,
                'name': rel.name,
                'version': rel.version,
                'tier': rel.tier,
            },
            status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=['post'], url_path='materials/presigned-upload')
    def materials_presigned_upload(self, request, id=None):
        """Issue an OSS presigned PUT URL for material upload.

        Returns 200 ``{upload_url, oss_key, expires_at}`` on success.
        Caller then PUTs file bytes to ``upload_url`` and calls
        ``materials/confirm-upload/`` to register the file.

        Raises:
            - 409 if session is in a terminal status (published / abandoned)
            - 413 if ``size_bytes`` exceeds 5 MB
            - 415 if ``mime_type`` is not in the allowed set
        """
        session = self.get_object()
        if session.status in (
            session.Status.PUBLISHED,
            session.Status.ABANDONED,
        ):
            return Response(
                {'error': 'session is terminal', 'current_status': session.status},
                status=status.HTTP_409_CONFLICT,
            )

        filename = request.data.get('filename', '')
        size_bytes = int(request.data.get('size_bytes', 0))
        mime_type = request.data.get('mime_type', '')

        if not filename or size_bytes <= 0:
            return Response(
                {'error': 'filename + size_bytes required'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if size_bytes > _MAX_BYTES:
            return Response(
                {'error': 'too large', 'max_bytes': _MAX_BYTES},
                status=413,
            )
        if mime_type not in _ALLOWED_MIMES:
            return Response(
                {'error': 'unsupported mime', 'allowed': sorted(_ALLOWED_MIMES)},
                status=415,
            )

        safe_name = filename.replace('/', '_').replace('\\', '_')
        oss_key = (
            f'skill-creator/{session.id}/materials/'
            f'{_uuid.uuid4().hex[:12]}-{safe_name}'
        )
        url, expires_at = _sign_oss_put(oss_key)
        return Response(
            {'upload_url': url, 'oss_key': oss_key, 'expires_at': expires_at},
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=['post'], url_path='materials/confirm-upload')
    def materials_confirm_upload(self, request, id=None):
        """Verify the OSS object exists, then append to session.materials.

        Returns 200 with the full materials JSON array (after append).
        """
        session = self.get_object()
        filename = request.data.get('filename', '')
        oss_key = request.data.get('oss_key', '')
        size_bytes = int(request.data.get('size_bytes', 0))
        mime_type = request.data.get('mime_type', '')

        if not (filename and oss_key and size_bytes > 0 and mime_type):
            return Response(
                {'error': 'filename, oss_key, size_bytes, mime_type required'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        head = _head_oss_object(oss_key)
        if not head.get('exists'):
            return Response(
                {'error': 'oss object missing'},
                status=status.HTTP_409_CONFLICT,
            )
        if head.get('size') is not None and head['size'] != size_bytes:
            return Response(
                {'error': 'size mismatch', 'actual': head['size']},
                status=status.HTTP_409_CONFLICT,
            )

        materials = list(session.materials or [])
        materials.append({
            'filename': filename,
            'oss_key': oss_key,
            'size_bytes': size_bytes,
            'mime_type': mime_type,
            'uploaded_at': datetime.now(timezone.utc).isoformat(),
        })
        session.materials = materials
        session.save(update_fields=['materials', 'updated_at'])
        return Response(materials, status=status.HTTP_200_OK)
