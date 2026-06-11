"""unified_skill_pipeline — single entry that drives:

    workspace → agent → artifact upload → DB writeback → SSE

Both ECI (mode='evaluate', skill_release_id) and Wizard (mode='create'
or 'evaluate', session_id) flow through this function. SSE channel is
optional; ECI passes None.
"""
import json
import logging
import os
from typing import Any

from .agent_runner import build_prompt, run_agent, AgentRunError
from .artifact_uploader import upload_file
from .sse_relay import publish_event
from .workspace import (
    create_workspace, write_skill_md, cleanup_workspace,
)

logger = logging.getLogger(__name__)

PROMOTE_PASS_RATE_THRESHOLD = 0.6
AGENT_TIMEOUT_SECONDS = 600


def _load_target(
    *,
    mode: str,
    skill_release_id: str | None,
    session_id: str | None,
):
    """Resolve which DB row this pipeline writes to.

    Returns:
        Tuple of (kind, obj):
            kind == 'release' or 'session'
            obj is the model instance
    """
    if skill_release_id:
        from execution.models import SkillRelease
        return 'release', SkillRelease.objects.get(id=skill_release_id)
    if session_id:
        from execution.models import SkillCreatorSession
        return 'session', SkillCreatorSession.objects.get(id=session_id)
    raise ValueError(
        'Either skill_release_id or session_id must be provided',
    )


def _get_skill_md(kind: str, obj) -> str:
    if kind == 'release':
        return obj.description or ''
    return obj.draft_skill_md_body or ''


def _persist_stage(kind: str, obj, stage: str, payload: dict | None) -> None:
    """Append a stage event to obj.eval_log (session only)."""
    if kind != 'session':
        return
    import datetime
    entry = {
        'stage': stage,
        'ts': datetime.datetime.utcnow().isoformat() + 'Z',
    }
    if payload:
        entry.update(payload)
    obj.eval_log = (obj.eval_log or []) + [entry]
    obj.save(update_fields=['eval_log'])


def _persist_final(
    kind: str, obj,
    *,
    preview_url: str,
    preview_oss_key: str,
    preview_expires_at,
    benchmark: dict,
) -> None:
    """Write the final preview_html_url + benchmark to the target row."""
    obj.preview_html_url = preview_url
    obj.benchmark = benchmark
    if kind == 'release':
        obj.preview_oss_key = preview_oss_key
        obj.preview_signed_until = preview_expires_at
        obj.save(update_fields=[
            'preview_html_url', 'preview_oss_key',
            'preview_signed_until', 'benchmark',
        ])
        _maybe_promote(obj, benchmark)
    else:
        # session — flip status `testing` → `test_done` so the publish
        # action stops rejecting with 409. Without this, the wizard
        # path stalls forever after preview pipeline completes.
        obj.status = obj.Status.TEST_DONE
        obj.save(update_fields=[
            'preview_html_url', 'benchmark', 'status',
        ])


def _maybe_promote(skill_release, benchmark: dict) -> None:
    """experimental → beta when pass_rate ≥ threshold."""
    from execution.models import SkillRelease
    if skill_release.tier != SkillRelease.Tier.EXPERIMENTAL:
        return
    pass_rate = float(benchmark.get('pass_rate') or 0.0)
    if pass_rate >= PROMOTE_PASS_RATE_THRESHOLD:
        skill_release.tier = SkillRelease.Tier.BETA
        skill_release.save(update_fields=['tier'])
        logger.info(
            'auto-promoted %s to beta (pass_rate=%.2f)',
            skill_release.name, pass_rate,
        )


def run_pipeline(
    *,
    mode: str,
    skill_release_id: str | None = None,
    session_id: str | None = None,
    tenant_id: str,
    reason: str = '',
    centrifugo_channel: str | None = None,
    reuse_feedback: bool = False,
) -> dict[str, Any]:
    """Run one full skill preview/eval pipeline.

    Args:
        mode (`str`):
            'create' or 'evaluate'.
        skill_release_id (`str | None`, optional):
            PK of the SkillRelease row (ECI path).
        session_id (`str | None`, optional):
            PK of the SkillCreatorSession row (Wizard path).
        tenant_id (`str`):
            Caller tenant identifier for OSS key namespacing.
        reason (`str`, optional):
            Free-text reason forwarded to the agent prompt.
        centrifugo_channel (`str | None`, optional):
            SSE channel for stage events. None = skip (ECI path).
        reuse_feedback (`bool`, optional):
            If True, agent reads previous feedback.json.

    Returns:
        `dict`:
            { 'status': 'done', 'preview_html_url', 'benchmark' }
            or { 'status': 'error', 'error': '...' }
    """
    kind, obj = _load_target(
        mode=mode,
        skill_release_id=skill_release_id,
        session_id=session_id,
    )
    skill_md = _get_skill_md(kind, obj)
    skill_name = obj.name if kind == 'release' else (
        (obj.draft_metadata or {}).get('name', 'untitled')
    )

    ws = create_workspace()
    try:
        if skill_md:
            write_skill_md(ws, skill_md)

        prompt = build_prompt(
            mode=mode, reason=reason, reuse_feedback=reuse_feedback,
        )

        def on_stage(stage: str, kv: dict | None = None) -> None:
            publish_event(
                channel=centrifugo_channel, stage=stage, payload=kv,
            )
            _persist_stage(kind, obj, stage, kv)

        on_stage('starting', {'workspace': ws})

        run_agent(
            workdir=ws,
            prompt=prompt,
            on_stage=on_stage,
            timeout=AGENT_TIMEOUT_SECONDS,
            log_path=os.path.join(ws, 'agent.log'),
        )

        # Collect artifacts the agent wrote.
        # The skill-creator skill may place benchmark.json inside an
        # iteration-N/ subdirectory; fall back to the most recent one.
        benchmark_path = os.path.join(ws, 'benchmark.json')
        if not os.path.isfile(benchmark_path):
            import glob as _glob
            candidates = sorted(
                _glob.glob(os.path.join(ws, 'iteration-*/benchmark.json')),
            )
            if candidates:
                benchmark_path = candidates[-1]
                logger.info(
                    'benchmark.json not at root; using %s', benchmark_path,
                )
        review_path = os.path.join(ws, 'review.html')
        if not os.path.isfile(benchmark_path):
            raise RuntimeError('agent did not produce benchmark.json')
        if not os.path.isfile(review_path):
            raise RuntimeError('agent did not produce review.html')

        with open(benchmark_path) as f:
            benchmark = json.load(f)

        on_stage('uploading', None)

        review_artifact = upload_file(
            local_path=review_path,
            tenant_id=tenant_id,
            skill_name=skill_name,
            artifact_kind='review',
        )
        upload_file(  # benchmark — store but URL not used in DB
            local_path=benchmark_path,
            tenant_id=tenant_id,
            skill_name=skill_name,
            artifact_kind='benchmark',
        )

        _persist_final(
            kind, obj,
            preview_url=review_artifact['url'],
            preview_oss_key=review_artifact['oss_key'],
            preview_expires_at=review_artifact['url_expires_at'],
            benchmark=benchmark,
        )

        on_stage('done', {
            'preview_url': review_artifact['url'],
            'pass_rate': benchmark.get('pass_rate'),
        })

        return {
            'status': 'done',
            'preview_html_url': review_artifact['url'],
            'benchmark': benchmark,
        }
    except AgentRunError as exc:
        logger.exception('agent failed')
        publish_event(
            channel=centrifugo_channel,
            stage='error',
            payload={'msg': str(exc)},
        )
        return {'status': 'error', 'error': str(exc)}
    except Exception as exc:
        logger.exception('pipeline error')
        publish_event(
            channel=centrifugo_channel,
            stage='error',
            payload={'msg': str(exc)},
        )
        return {'status': 'error', 'error': str(exc)}
    finally:
        # Skip cleanup when PREVIEW_DEBUG_KEEP_WORKSPACE=1 for troubleshooting
        if not os.environ.get('PREVIEW_DEBUG_KEEP_WORKSPACE'):
            cleanup_workspace(ws)
        else:
            logger.info('PREVIEW_DEBUG_KEEP_WORKSPACE set — keeping ws: %s', ws)
