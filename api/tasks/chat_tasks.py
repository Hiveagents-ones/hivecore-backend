# -*- coding: utf-8 -*-
"""Celery task for chat streaming via Centrifugo.

Replaces the synchronous SSE generator in ConversationViewSet.chat_stream.
Each event is published to Centrifugo instead of yielded as an SSE line.
"""
import json
import logging
import time

from celery import shared_task
from django.db import transaction

logger = logging.getLogger(__name__)


def _run_async_in_celery(coro):
    """Run an async coroutine inside a Celery task.

    The chat worker runs with ``-P threads``: each task already executes
    on its own OS thread with a clean asyncio thread-local, so we spin
    up a fresh event loop and run the coroutine.

    Before closing the loop we explicitly shut down any unfinished
    async generators and the default thread executor. Without these,
    Python emits "Task was destroyed but it is pending" every time an
    ``async for`` consumer (e.g. design_prototype_tool) finishes
    without aclose() being called on the generator object — the
    generator's finalizer task is left in PENDING state when the loop
    is closed. ``asyncio.run`` does this cleanup internally; we mirror
    it manually because we can't use ``asyncio.run`` here (callers
    pass us the coroutine, and we want a single, explicit loop
    lifecycle per task).

    The previous gevent-aware branch tried to isolate the loop in a
    new ``threading.Thread``, but ``gevent.monkey.patch_all()``
    rewrites ``threading.Thread`` into a greenlet that shares the OS
    thread's asyncio thread-local, which made
    ``loop.run_until_complete`` raise ``RuntimeError: Cannot run the
    event loop while another loop is running``. Switching the chat
    worker pool to threads makes that isolation unnecessary.
    """
    import asyncio

    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        except Exception:
            logger.debug("[_run_async_in_celery] shutdown_asyncgens failed", exc_info=True)
        try:
            loop.run_until_complete(loop.shutdown_default_executor())
        except Exception:
            logger.debug("[_run_async_in_celery] shutdown_default_executor failed", exc_info=True)
        loop.close()


@transaction.atomic
def _save_single_requirement(conversation, req_data):
    """Save or update a single requirement to DB and return its serialised form.

    Returns:
        dict with 'id', 'content', etc. or None on failure.
    """
    from api.models import DeliveryStandard, Requirement

    if not isinstance(req_data, dict):
        logger.warning("[chat_task] req_data is not a dict: %s", type(req_data).__name__)
        return None

    action = req_data.get('action', 'create')
    req_id = req_data.get('id')
    content = req_data.get('content')

    try:
        # Handle delete action
        if action == 'delete':
            if not req_id:
                return None
            try:
                requirement = Requirement.objects.select_for_update().get(
                    id=req_id,
                    conversation=conversation,
                )
                requirement.status = 'cancelled'
                requirement.save(update_fields=['status'])
                return {
                    'id': requirement.id,
                    'content': requirement.content,
                    'type': requirement.type,
                    '_action': 'deleted',
                }
            except Requirement.DoesNotExist:
                return None

        if not content:
            return None

        req_type = req_data.get('type', 'requirement')
        role = req_data.get('role') or ''
        technologies = req_data.get('technologies') or []
        delivery_standards = req_data.get('delivery_standards', [])
        is_implicit = req_data.get('is_implicit', False) or False
        reason = req_data.get('reason') or ''

        # Handle update action
        if action == 'update' and req_id:
            try:
                requirement = Requirement.objects.select_for_update().get(
                    id=req_id,
                    conversation=conversation,
                )
                requirement.content = content
                requirement.type = req_type
                requirement.status = 'active'
                requirement.role = role
                requirement.technologies = technologies
                requirement.is_implicit = is_implicit
                requirement.reason = reason
                requirement.save()
                requirement.delivery_standards.all().delete()
                db_action = 'updated'
            except Requirement.DoesNotExist:
                # ID invalid, fall through to create
                action = 'create'

        # Handle create action (or fallback from invalid update)
        if action == 'create':
            # Dedup: if an active requirement with the same content exists, update it instead
            existing = Requirement.objects.select_for_update().filter(
                conversation=conversation,
                content=content,
                status='active',
            ).first()
            if existing:
                existing.type = req_type
                existing.role = role
                existing.technologies = technologies
                existing.is_implicit = is_implicit
                existing.reason = reason
                existing.save()
                existing.delivery_standards.all().delete()
                requirement = existing
                db_action = 'updated'
            else:
                requirement = Requirement.objects.create(
                    conversation=conversation,
                    content=content,
                    type=req_type,
                    role=role,
                    technologies=technologies,
                    is_implicit=is_implicit,
                    reason=reason,
                )
                db_action = 'created'

        for idx, ds_content in enumerate(delivery_standards):
            if isinstance(ds_content, str) and ds_content.strip():
                DeliveryStandard.objects.create(
                    requirement=requirement,
                    content=ds_content,
                    order=idx,
                )

        return {
            'id': requirement.id,
            'content': requirement.content,
            'type': requirement.type,
            'role': requirement.role,
            'is_implicit': requirement.is_implicit,
            'reason': requirement.reason,
            'delivery_standards': [
                {'id': ds.id, 'content': ds.content, 'order': ds.order}
                for ds in requirement.delivery_standards.all()
            ],
            '_action': db_action,
        }
    except Exception:
        transaction.set_rollback(True)
        logger.warning("[chat_task] Failed to save requirement: %s", (content or '')[:60], exc_info=True)
        return None


def _publish(client, channel: str, event_type: str, data: dict) -> None:
    """Publish a single event to Centrifugo.

    Args:
        client:
            CentrifugoClient instance (may be None).
        channel (`str`):
            Target Centrifugo channel.
        event_type (`str`):
            Event type label (e.g. ``token``, ``done``).
        data (`dict`):
            Event payload.
    """
    if not client:
        return
    try:
        client.publish(channel, {'type': event_type, **data})
    except Exception:
        logger.warning("[chat_task] Centrifugo publish failed for event=%s", event_type)


def bind_attachment_file_to_project(file, conversation) -> None:
    """Bind a chat-attachment file to the conversation's project.

    Files uploaded in chat are created with ``project=None`` and linked
    to the conversation only through ``MessageAttachment``.  Binding
    them to the project makes them surface as project files
    (``/api/v1/files/?project=``) — the execution container fetches
    user materials through that endpoint into
    ``/workspace/shared/references/``.  Round-797 regression: unbound
    product photos never reached the container and agents fabricated
    replacement products.

    Args:
        file (`api.models.File`):
            The attached file (saved).
        conversation (`api.models.Conversation`):
            The conversation the message belongs to.
    """
    if conversation.project_id and file.project_id is None:
        file.project_id = conversation.project_id
        file.save(update_fields=["project"])


def _ensure_project_and_notify(conversation, tenant_id, pub, *, name_prefix="项目"):
    """Ensure the conversation has a Project, notifying the frontend early.

    Idempotent: if the conversation already has a project, only backfills
    ``main_conversation`` when missing and returns it without re-publishing.
    Otherwise creates a placeholder-named project (the LLM-derived
    ``project_name`` overrides it later via the ``项目 ``/``设计项目 `` prefix
    check), links it to the conversation, and publishes ``project_attached``.

    Calling this at the very start of ``_run_parallel_chat`` — before the
    ~21s requirement generation — lets the frontend navigate to the project
    shell as soon as the project exists, instead of waiting for the whole
    parallel chat to finish.

    Args:
        conversation:
            The ``Conversation`` instance being processed.
        tenant_id:
            Tenant primary key used to scope the created project (may be None).
        pub (`Callable[[str, dict], None]`):
            Channel publisher used to emit the ``project_attached`` event.
        name_prefix (`str`, optional):
            Placeholder name prefix. Defaults to ``"项目"``.

    Returns:
        The associated ``Project`` (existing or newly created).
    """
    project = conversation.project
    if project is not None:
        if not project.main_conversation_id:
            project.main_conversation = conversation
            project.save(update_fields=['main_conversation'])
        return project

    from api.models import Project
    from tenants.models import Tenant
    tenant_obj = Tenant.objects.filter(pk=tenant_id).first() if tenant_id else None
    fallback_name = (
        f"{name_prefix} {conversation.title[:180]}"
        if conversation.title
        else f"{name_prefix} {conversation.id}"
    )
    project = Project.objects.create(
        name=fallback_name,
        description="自动创建",
        tenant=tenant_obj,
    )
    conversation.project = project
    conversation.save(update_fields=['project'])
    project.main_conversation = conversation
    project.save(update_fields=['main_conversation'])
    pub('project_attached', {
        'project_id': project.id,
        'name': project.name,
    })
    logger.info(
        "[parallel_chat] Ensured project %s for conversation %s (early)",
        project.id, conversation.id,
    )
    return project


def _run_parallel_chat(
    *,
    chat_service,
    conversation,
    history,
    content,
    attachments,
    aa_memory_context,
    existing_requirements,
    selected_elements,
    user_message,
    user_id,
    tenant_id,
    pub,
    channel,
    t_task_start,
    t_prepare_done,
):
    """Run reply (Flash) and requirement generation (Plus) in parallel.

    Reply stream publishes tokens immediately for fast TTFB.
    Requirement generation runs non-streaming with full tool_use for precision.
    Both publish to the same Centrifugo channel.
    """
    import concurrent.futures

    t_stream_start = time.monotonic()
    conversation_id = conversation.id

    # ── Create project early + notify frontend ────────────────────
    # project_attached must fire before the ~21s parallel requirement
    # generation so the frontend can navigate to the project shell
    # immediately instead of waiting on a null projectId. Idempotent —
    # the post-parallel non-design / design branches below will find the
    # project already present and skip their own creation.
    try:
        _ensure_project_and_notify(conversation, tenant_id, pub)
    except Exception as e:  # noqa: BLE001 - never block chat on early attach
        logger.warning(
            "[parallel_chat] early project attach failed for conv %s: %s",
            conversation_id, e,
        )

    # Build messages once — shared by both paths
    messages = chat_service._build_messages(
        history,
        content,
        attachments=attachments if attachments else None,
        aa_memory_context=aa_memory_context if aa_memory_context else None,
        existing_requirements=existing_requirements if existing_requirements else None,
        selected_elements=selected_elements,
    )
    system_message = messages[0]['content'] if messages and messages[0]['role'] == 'system' else ''
    api_messages = [m for m in messages if m['role'] != 'system']

    # ── reply_system: 复用 system_message 共享 DashScope server-side cache ──
    # (Plan 1) 取消 mem_marker 截取逻辑;直接拼 FULL system_message + REPLY 后缀
    reply_system = (
        system_message
        + "\n\n## 回复风格补充\n"
        + chat_service.REPLY_SYSTEM_PROMPT
    )

    # ── Shared state for 4 workers ────────────────────────────────
    reply_content = ""
    reply_error = None
    reply_content_parts = []

    req_result: dict = {}
    req_error: Exception | None = None

    blueprint_result: dict = {}
    blueprint_error: Exception | None = None

    coupling_result: dict = {}
    coupling_error: Exception | None = None

    def _reply_worker():
        nonlocal reply_content, reply_error
        try:
            pub('status', {'phase': 'streaming', 'message': '正在生成回复...'})
            first_token = True
            for event in chat_service.reply_stream(reply_system, api_messages):
                if event['type'] == 'token':
                    if first_token:
                        t_ft = time.monotonic()
                        logger.info(
                            "[parallel_chat][perf] TTFT: %.2fs (conv=%d)",
                            t_ft - t_stream_start, conversation_id,
                        )
                        first_token = False
                    reply_content_parts.append(event['content'])
                    pub('token', {'content': event['content']})
        except Exception as e:
            logger.error("[parallel_chat] Reply worker error: %s", e)
            reply_error = e

    def _requirement_worker():
        nonlocal req_result, req_error
        try:
            pub('status', {'phase': 'extracting', 'message': '正在提取需求...'})
            req_result = chat_service.reqs_decisions_streaming(
                system_message + "\n\n" + chat_service.REQUIREMENT_RULE,
                api_messages,
                conversation_id=conversation_id,
                on_req_event=lambda evt_type, evt_data: pub(evt_type, evt_data),
            )
            t_done = time.monotonic()
            logger.info(
                "[parallel_chat][perf] requirement_done: %.2fs, reqs=%d (conv=%d)",
                t_done - t_stream_start,
                len(req_result.get("requirement_operations", [])),
                conversation_id,
            )
            pub('requirement_done', {})
        except Exception as e:
            logger.error("[parallel_chat] Requirement worker error: %s", e)
            req_error = e

    def _blueprint_worker():
        nonlocal blueprint_result, blueprint_error
        try:
            blueprint_result = chat_service.blueprint_streaming(
                system_message + "\n\n" + chat_service.BLUEPRINT_RULE,
                api_messages,
            )
            t_done = time.monotonic()
            logger.info(
                "[parallel_chat][perf] blueprint_done: %.2fs, deliverables=%d (conv=%d)",
                t_done - t_stream_start,
                len(blueprint_result.get("deliverables", [])),
                conversation_id,
            )
            pub('blueprint', {
                'project_name': blueprint_result.get('project_name'),
                'artifact_type': blueprint_result.get('artifact_type'),
                'deployment_topology': blueprint_result.get('deployment_topology'),
                'deliverables': blueprint_result.get('deliverables', []),
            })
            pub('blueprint_done', {})
        except Exception as e:
            logger.error("[parallel_chat] Blueprint worker error: %s", e)
            blueprint_error = e
            try:
                pub('blueprint_done', {'error': True})
            except Exception:
                pass

    def _coupling_worker():
        nonlocal coupling_result, coupling_error
        try:
            # Use estimate_blocking (pure sync, no asyncio) because
            # estimate_sync (asyncio.run) and even _run_async_in_celery
            # (asyncio.new_event_loop in daemon thread) sometimes hit
            # "Cannot run the event loop while another loop is running"
            # under gevent + ThreadPoolExecutor nesting.
            from orchestration._coupling_estimator import estimate_blocking
            coupling_result = estimate_blocking(content)
            t_done = time.monotonic()
            logger.info(
                "[parallel_chat][perf] coupling_done: %.2fs, tier=%s (conv=%d)",
                t_done - t_stream_start,
                coupling_result.get('tier'),
                conversation_id,
            )
            pub('coupling_estimate', {
                'tier': coupling_result.get('tier'),
                'archetype': coupling_result.get('project_archetype'),
                'expected_convergence': coupling_result.get('expected_convergence'),
                'tcc_count': len(coupling_result.get('true_conflict_centrals', [])),
                'reasoning': coupling_result.get('reasoning', ''),
                'split_recommendations': coupling_result.get('split_recommendations', []),
                'require_user_confirmation': coupling_result.get('tier') == 'C',
            })
            pub('coupling_done', {})
        except Exception as e:
            logger.error("[parallel_chat] Coupling worker error: %s", e)
            coupling_error = e
            try:
                pub('coupling_done', {'error': True})
            except Exception:
                pass

    # ── Run 4 workers in parallel ─────────────────────────────────
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        reply_future = pool.submit(_reply_worker)
        req_future = pool.submit(_requirement_worker)
        blueprint_future = pool.submit(_blueprint_worker)
        coupling_future = pool.submit(_coupling_worker)
        concurrent.futures.wait([
            reply_future, req_future, blueprint_future, coupling_future,
        ])

    reply_content = "".join(reply_content_parts)
    t_parallel_done = time.monotonic()
    logger.info(
        "[parallel_chat][perf] PARALLEL_TOTAL: %.2fs (conv=%d)",
        t_parallel_done - t_stream_start, conversation_id,
    )

    # ── Post-parallel processing (wrapped to guarantee done event) ─
    try:
        _post_parallel_chat(
            conversation=conversation,
            req_result=req_result,
            blueprint_result=blueprint_result,
            coupling_result=coupling_result,
            req_error=req_error,
            reply_content=reply_content,
            user_message=user_message,
            user_id=user_id,
            tenant_id=tenant_id,
            content=content,
            pub=pub,
            channel=channel,
            t_task_start=t_task_start,
            t_prepare_done=t_prepare_done,
            t_parallel_done=t_parallel_done,
        )
        return  # _post_parallel_chat publishes done event
    except Exception:
        logger.exception(
            "[parallel_chat] Post-parallel processing crashed (conv=%d)", conversation_id,
        )
        # Ensure done event is sent even on crash so frontend unblocks
        pub('done', {
            'user_message': {'id': user_message.id, 'type': 'user', 'content': content},
            'assistant_message': None,
            'requirements_created': [],
            'requirements_updated': [],
            'error': 'Internal processing error',
        })


def _estimate_and_publish_team(
    *,
    pub,
    requirements_created: list[dict],
    requirements_updated: list[dict],
    project,
    conversation_id: int,
) -> None:
    """Estimate team composition and publish ``team_estimate_*`` SSE events.

    Runs the in-stream team estimator over the freshly-saved requirements,
    publishes ``team_estimate_start`` / ``role_estimate`` (one per role) /
    ``team_estimate_end`` so the frontend 团队 tab can render the role
    breakdown, and persists the estimated roles to ``project.team_plan`` for
    the later ``confirm_team`` flow. Mirrors the legacy serial path (the
    ``chat_stream_task`` ``requirements_final`` branch); parallel mode used to
    skip this, leaving the 团队 tab without data.

    Best-effort: any failure degrades to an empty ``team_estimate_end`` and is
    never propagated, so the surrounding chat ``done`` event is never blocked
    (a raised exception would make ``_run_parallel_chat`` emit a degraded done
    with empty requirements).

    Args:
        pub (`Callable[[str, dict], None]`):
            Centrifugo publish helper bound to the chat channel.
        requirements_created (`list[dict]`):
            Newly created requirement rows; each carries ``id`` / ``content``.
        requirements_updated (`list[dict]`):
            Updated requirement rows; each carries ``id`` / ``content``.
        project (`Project | None`):
            The conversation's project; ``team_plan`` is written when present.
        conversation_id (`int`):
            Conversation id, for logging only.

    Returns:
        `None`
    """
    try:
        from api.team_estimator import estimate_team

        pub('team_estimate_start', {'message': 'Estimating team composition...'})

        all_saved = requirements_created + requirements_updated
        estimator_input = [
            {"id": r['id'], "content": r['content'], "role": r.get('role', '')}
            for r in all_saved
            if isinstance(r, dict) and r.get('id') is not None and r.get('content')
        ]
        estimate = estimate_team(estimator_input) if estimator_input else {"roles": [], "error": ""}
        roles = estimate.get('roles', []) or []

        for idx, role in enumerate(roles):
            pub('role_estimate', {'role': role, 'index': idx, 'total': len(roles)})

        if project is not None:
            project.team_plan = roles
            project.save(update_fields=['team_plan', 'updated_at'])

        pub('team_estimate_end', {
            'role_count': len(roles),
            'error': estimate.get('error', ''),
        })
    except Exception as exc:  # best-effort: must never block the chat done event
        logger.warning(
            "[parallel_chat] team estimate failed (conv=%d): %s", conversation_id, exc,
        )
        pub('team_estimate_end', {'role_count': 0, 'error': str(exc)})


def _post_parallel_chat(
    *,
    conversation,
    req_result,
    blueprint_result,
    coupling_result,
    req_error,
    reply_content,
    user_message,
    user_id,
    tenant_id,
    content,
    pub,
    channel,
    t_task_start,
    t_prepare_done,
    t_parallel_done,
):
    """Post-parallel processing: save requirements, create message, publish done.

    Extracted so _run_parallel_chat can wrap it in try/except and guarantee
    the done event is always published.
    """
    conversation_id = conversation.id

    # ── req_error: 整流程失败,提前发 done 带 error ─────────────────
    if req_error is not None:
        pub('done', {
            'user_message': {
                'id': user_message.id, 'type': 'user', 'content': content,
            },
            'assistant_message': None,
            'requirements_created': [],
            'requirements_updated': [],
            'error': 'Requirement generation failed',
        })
        return

    # ── Merge blueprint_result fields into req_result for backward
    # compatibility with downstream code (project.name update, etc.) ──
    for k in ('project_name', 'artifact_type',
              'deployment_topology', 'deliverables'):
        if blueprint_result.get(k) is not None:
            req_result[k] = blueprint_result[k]

    from api.models import DeliveryStandard, Message, Project, Requirement

    # ── Process requirement results ───────────────────────────────
    requirements_created = []
    requirements_updated = []
    requirements_deleted = []
    # New format: requirement_operations; fallback to old "requirements" key
    reqs_data = req_result.get("requirement_operations") or req_result.get("requirements", [])
    if not isinstance(reqs_data, list):
        logger.warning(
            "[parallel_chat] requirements is %s (len=%d), expected list (conv=%d)",
            type(reqs_data).__name__, len(reqs_data) if reqs_data else 0, conversation_id,
        )
        reqs_data = []

    # Also merge implicit_requirements (old format) into the ops list
    implicit_reqs_data = req_result.get("implicit_requirements", [])
    if isinstance(implicit_reqs_data, list):
        for req in implicit_reqs_data:
            if isinstance(req, dict):
                req['is_implicit'] = True
                if 'action' not in req:
                    req['action'] = 'create'
                reqs_data.append(req)

    if reqs_data:
        for req in reqs_data:
            saved = _save_single_requirement(conversation, req)
            if saved:
                db_action = saved.pop('_action', 'created')
                if db_action == 'created':
                    requirements_created.append(saved)
                elif db_action == 'deleted':
                    requirements_deleted.append(saved)
                else:
                    requirements_updated.append(saved)

    if requirements_created or requirements_updated or requirements_deleted:
        pub('requirements_saved', {
            'requirements_created': requirements_created,
            'requirements_updated': requirements_updated,
            'requirements_deleted': requirements_deleted,
        })

    # ── Backfill tool_use_input with DB IDs ───────────────────────
    tool_use_input = req_result.get("tool_use_input")
    if tool_use_input and isinstance(tool_use_input, dict):
        backfill_reqs = tool_use_input.get('requirement_operations') or tool_use_input.get('requirements')
        if isinstance(backfill_reqs, list):
            all_processed = requirements_created + requirements_updated
            for req_input in backfill_reqs:
                if isinstance(req_input, dict) and req_input.get('id') is None and req_input.get('content'):
                    for processed in all_processed:
                        if processed['content'] == req_input['content']:
                            req_input['id'] = processed['id']
                            break

    # ── Create assistant message ──────────────────────────────────
    t_db_start = time.monotonic()
    assistant_message = Message.objects.create(
        conversation=conversation,
        type='assistant',
        content=reply_content,
        tool_use_id=req_result.get('tool_use_id', ''),
        tool_use_input=tool_use_input,
    )

    # Save to AA memory
    from api.services import DBAAMemoryStore
    session_id = f"conv_{conversation_id}"
    project_id = conversation.project_id if hasattr(conversation, 'project_id') else None
    memory_store = DBAAMemoryStore(session_id=session_id, project_id=project_id)
    try:
        memory_store.append(user_id, 'assistant', reply_content)
    except Exception as e:
        logger.warning("Failed to save assistant message to AA memory: %s", e)

    # ── Ensure project exists + project.main_conversation ─────────
    # The project is normally created early in _run_parallel_chat (before the
    # ~21s requirement generation) so the frontend can navigate immediately.
    # This call is the idempotent fallback for paths that reach post-parallel
    # processing without the early attach (e.g. non-parallel callers): if the
    # project already exists it only backfills main_conversation and returns.
    project = _ensure_project_and_notify(conversation, tenant_id, pub)

    # ── Completeness assessment / project metadata ────────────────
    completeness_assessment = req_result.get("completeness_assessment")
    artifact_type = req_result.get("artifact_type")
    deployment_topology = req_result.get("deployment_topology")
    project_name = req_result.get("project_name")
    deliverables = req_result.get("deliverables")

    assessment = completeness_assessment or conversation.completeness_assessment or {}
    if artifact_type:
        assessment['artifact_type'] = artifact_type
    if deployment_topology:
        assessment['deployment_topology'] = deployment_topology
    if project_name:
        assessment['project_name'] = project_name
    if deliverables:
        assessment['deliverables'] = deliverables
    if assessment:
        conversation.completeness_assessment = assessment
        conversation.save(update_fields=['completeness_assessment', 'updated_at'])

    # ── Coupling assessment 双写 (供 V2 历史对话恢复) ─────────────────
    # coupling_estimate 是 SSE 临时事件,前端 hydrate 时无处可拿。
    # 这里把 estimate_blocking 的结果落库到 conversation 上。
    if coupling_result and coupling_result.get('tier'):
        coupling_assessment = {
            'tier': coupling_result.get('tier'),
            'archetype': coupling_result.get('project_archetype'),
            'expected_convergence': coupling_result.get('expected_convergence'),
            'true_conflict_centrals': coupling_result.get('true_conflict_centrals', []),
            'reasoning': coupling_result.get('reasoning', ''),
            'split_recommendations': coupling_result.get('split_recommendations', []),
        }
        conversation.coupling_assessment = coupling_assessment
        conversation.save(update_fields=['coupling_assessment', 'updated_at'])

    if project_name and project:
        current_name = project.name
        if current_name.startswith('项目 ') or current_name.startswith('设计项目 ') or not current_name:
            project.name = project_name
            project.save(update_fields=['name'])

    if artifact_type and project and artifact_type in {'web', 'document', 'code', 'design'}:
        project.artifact_type = artifact_type
        project.save(update_fields=['artifact_type', 'updated_at'])

    if deployment_topology and project and deployment_topology in {'static', 'server', 'multi_service'}:
        project.deployment_topology = deployment_topology
        project.save(update_fields=['deployment_topology', 'updated_at'])

    t_db_done = time.monotonic()
    logger.info(
        "[parallel_chat][perf] DB_SAVE: %.2fs, created=%d, updated=%d (conv=%d)",
        t_db_done - t_db_start,
        len(requirements_created), len(requirements_updated),
        conversation_id,
    )
    logger.info(
        "[parallel_chat][perf] TASK_TOTAL: %.2fs | prepare=%.2fs db=%.2fs (conv=%d)",
        t_db_done - t_task_start,
        t_prepare_done - t_task_start,
        t_db_done - t_db_start,
        conversation_id,
    )

    # ── Estimate team + persist team_plan (feeds the 团队 tab) ─────
    # Parallel mode previously skipped team estimation (it lived only in the
    # legacy serial requirements_final branch), so the frontend 团队 tab never
    # received data. Must run BEFORE `done` (frontend closes the stream on done).
    _estimate_and_publish_team(
        pub=pub,
        requirements_created=requirements_created,
        requirements_updated=requirements_updated,
        project=project,
        conversation_id=conversation_id,
    )

    # ── Publish feature_decisions BEFORE done (frontend closes stream on done) ──
    decisions = req_result.get("decisions", {})
    if decisions:
        pub('feature_decisions', {'decisions': decisions})

    # ── Publish done event ────────────────────────────────────────
    pub('done', {
        'user_message': {'id': user_message.id, 'type': 'user', 'content': content},
        'assistant_message': {'id': assistant_message.id, 'type': 'assistant', 'content': reply_content},
        'requirements_created': requirements_created,
        'requirements_updated': requirements_updated,
        'completeness_assessment': completeness_assessment,
        'project_name': project_name,
        'deliverables': deliverables,
    })

    # ── Async memory tasks ────────────────────────────────────────
    try:
        from api.tasks.memory_tasks import extract_facts_task, summarize_session_task
        extract_facts_task.delay(
            conversation_id=conversation_id,
            user_id=user_id,
            user_content=content,
            assistant_content=reply_content,
        )
        summarize_session_task.delay(
            conversation_id=conversation_id,
            user_id=user_id,
        )
    except Exception:
        logger.warning("[parallel_chat] Failed to schedule memory tasks", exc_info=True)

    if decisions and decisions.get("generate_prototype"):
        try:
            action = decisions.get("prototype_action", "create")
            target_elements = decisions.get("target_elements")

            if action == 'modify' and target_elements:
                parts = [f"用户要求: {content}", "", "目标元素:"]
                for t in target_elements:
                    parts.append(f"  - {t.get('element_id', '?')}: {t.get('modification', '')}")
                instructions = "\n".join(parts)
            else:
                instructions = content

            session_id_design = None
            if action == 'modify':
                from api.models import DesignSession as _DS
                try:
                    existing = _DS.objects.filter(
                        conversation=conversation,
                        status__in=['active', 'completed'],
                    ).latest('updated_at')
                    session_id_design = str(existing.id)
                except _DS.DoesNotExist:
                    action = 'create'

            pub('design_start', {'action': action, 'instructions': instructions})
            if session_id_design:
                pub('design_session_ready', {'session_id': session_id_design, 'action': action})

            if not project:
                from tenants.models import Tenant
                tenant_obj = Tenant.objects.filter(pk=tenant_id).first() if tenant_id else None
                project = Project.objects.create(
                    name=f"设计项目 {conversation_id}",
                    description="自动创建的设计项目",
                    tenant=tenant_obj,
                )
                conversation.project = project
                conversation.save(update_fields=['project'])
                project.main_conversation = conversation
                project.save(update_fields=['main_conversation'])
                # Notify frontend so HomePage projectId state can update
                pub('project_attached', {
                    'project_id': project.id,
                    'name': project.name,
                })

            if session_id_design:
                from api.services.design.tools import (
                    _set_session_signal, _set_pending_modification,
                )
                from api.models import DesignSession as _DS2
                _cur = _DS2.objects.filter(id=session_id_design).values_list("status", flat=True).first()
                if _cur in ("generating", "background"):
                    # Running task: write pending first, then stop signal
                    # (order matters: task checks pending after stop)
                    _set_pending_modification(session_id_design, instructions, action)
                    _set_session_signal(session_id_design, "stop")
                    pub('design_resuming', {
                        'session_id': session_id_design,
                        'action': action,
                    })
                    logger.info(
                        "[parallel_chat] Wrote pending modification for running session %s (conv=%d)",
                        session_id_design, conversation_id,
                    )
                    return  # Do not dispatch a new task

            design_prototype_task.delay(
                conversation_id=conversation_id,
                project_id=str(project.id),
                tenant_id=str(project.tenant_id) if project.tenant_id else (tenant_id or ''),
                session_id=session_id_design,
                action=action,
                instructions=instructions,
                chat_channel=channel,
            )
            logger.info(
                "[parallel_chat] Dispatched design_prototype_task: action=%s (conv=%d)",
                action, conversation_id,
            )
        except Exception:
            logger.exception("[parallel_chat] Failed to dispatch design task")
            pub('design_error', {'error': 'Failed to start design generation'})


@shared_task(
    bind=True,
    ignore_result=True,
    time_limit=3600,
    soft_time_limit=3300,
    acks_late=True,
    reject_on_worker_lost=True,
)
def chat_stream_task(
    self,
    conversation_id: int,
    content: str,
    file_ids: list[int],
    stream_id: str,
    user_id: str,
    user_message_id: int,
    tenant_id: str | None = None,
    selected_elements: list[dict] | None = None,
):
    """Execute chat streaming logic as a background Celery task.

    This task replaces the SSE generator that was previously in
    ``ConversationViewSet.chat_stream``.  Every event is published to
    a Centrifugo channel so the frontend receives updates in real time.

    Args:
        self:
            Celery task instance (bound).
        conversation_id (`int`):
            The conversation PK.
        content (`str`):
            User message text.
        file_ids (`list[int]`):
            IDs of attached files.
        stream_id (`str`):
            Client-generated stream identifier.
        user_id (`str`):
            The requesting user's PK (as string).
        user_message_id (`int`):
            PK of the already-persisted user Message.
        tenant_id (`str | None`, optional):
            Tenant PK for design project auto-creation.
    """
    from api.chat_service import get_chat_service, FileAttachment as ServiceFileAttachment
    from api.models import (
        Conversation,
        DeliveryStandard,
        File,
        Message,
        MessageAttachment,
        Project,
        Requirement,
    )
    from api.services import DBAAMemoryStore
    from observability.centrifugo import get_centrifugo_client

    cf_client = get_centrifugo_client()
    from observability.centrifugo import make_channel
    channel = make_channel("chat", str(conversation_id), stream_id)

    def pub(event_type: str, data: dict) -> None:
        _publish(cf_client, channel, event_type, data)

    t_task_start = time.monotonic()

    try:
        conversation = Conversation.objects.get(pk=conversation_id)
    except Conversation.DoesNotExist:
        logger.error("[chat_task] Conversation %s not found", conversation_id)
        return

    try:
        user_message = Message.objects.get(pk=user_message_id)
    except Message.DoesNotExist:
        logger.error("[chat_task] User message %s not found", user_message_id)
        return

    session_id = f"conv_{conversation.id}"
    project_id = conversation.project_id if hasattr(conversation, 'project_id') else None
    memory_store = DBAAMemoryStore(session_id=session_id, project_id=project_id)

    # ── Build conversation history ──────────────────────────────────
    t0 = time.monotonic()
    history = [
        {
            'type': msg.type,
            'content': msg.content,
        }
        for msg in conversation.messages.order_by('created_at')
    ]
    history_tokens_estimate = sum(len(json.dumps(m, ensure_ascii=False)) for m in history) // 2
    logger.info(
        "[chat_task][perf] build_history: %.2fs, messages=%d, est_tokens=%d",
        time.monotonic() - t0, len(history), history_tokens_estimate,
    )

    # ── Process file attachments ────────────────────────────────────
    t0 = time.monotonic()
    attachments = []
    if file_ids:
        files = File.objects.filter(id__in=file_ids)
        for file in files:
            if file.content_status == "processing":
                for _ in range(6):
                    time.sleep(1)
                    file.refresh_from_db(fields=["content_status", "extracted_text", "content_summary"])
                    if file.content_status != "processing":
                        break

            if file.content_status in ("uploaded", "processing"):
                try:
                    from api.tasks.file_processing import extract_file_content
                    extract_file_content.apply(args=[file.id])
                    file.refresh_from_db()
                except Exception as e:
                    logger.warning("Sync file extraction failed for %s: %s", file.id, e)

            text_content = file.extracted_text or ""
            summary = file.content_summary or ""

            MessageAttachment.objects.create(
                message=user_message,
                file=file,
                filename=file.name,
                file_type=file.file_type,
                text_content=text_content,
                summary=summary,
            )
            bind_attachment_file_to_project(file, conversation)
            attachments.append(ServiceFileAttachment(
                id=file.id,
                filename=file.name,
                file_type=file.file_type,
                content=text_content or None,
                summary=summary or None,
            ))
    logger.info(
        "[chat_task][perf] file_attachments: %.2fs, count=%d",
        time.monotonic() - t0, len(attachments),
    )

    # ── Load AA memory context ──────────────────────────────────────
    t0 = time.monotonic()
    aa_memory_context = None
    try:
        aa_memory_context = memory_store.get_memory_for_context(
            user_id,
            session_limit=10,
            exclude_session_id=session_id,
        )
    except Exception as e:
        logger.warning("Failed to load AA memory context: %s", e)
    logger.info("[chat_task][perf] aa_memory: %.2fs", time.monotonic() - t0)

    # ── Existing requirements ───────────────────────────────────────
    t0 = time.monotonic()
    existing_requirements = []
    for req in conversation.requirements.prefetch_related('delivery_standards').all():
        existing_requirements.append({
            'id': req.id,
            'content': req.content,
            'type': req.type,
            'delivery_standards': [ds.content for ds in req.delivery_standards.all()],
            'is_implicit': getattr(req, 'is_implicit', False),
        })
    logger.info(
        "[chat_task][perf] existing_requirements: %.2fs, count=%d",
        time.monotonic() - t0, len(existing_requirements),
    )

    t_prepare_done = time.monotonic()
    logger.info(
        "[chat_task][perf] PREPARE_TOTAL: %.2fs (conv=%d)",
        t_prepare_done - t_task_start, conversation_id,
    )

    # ── Stream from chat service & publish via Centrifugo ───────────
    chat_service = get_chat_service()
    full_content = ""
    requirements_data = []

    # Phase 1: preparing
    pub('status', {'phase': 'preparing', 'message': '正在准备上下文...'})

    # ── Check parallel mode ───────────────────────────────────────
    import os as _os
    _parallel_enabled = _os.environ.get(
        'PARALLEL_CHAT_ENABLED', ''
    ).lower() in ('1', 'true', 'yes')

    if _parallel_enabled:
        _run_parallel_chat(
            chat_service=chat_service,
            conversation=conversation,
            history=history,
            content=content,
            attachments=attachments,
            aa_memory_context=aa_memory_context,
            existing_requirements=existing_requirements,
            selected_elements=selected_elements,
            user_message=user_message,
            user_id=user_id,
            tenant_id=tenant_id,
            pub=pub,
            channel=channel,
            t_task_start=t_task_start,
            t_prepare_done=t_prepare_done,
        )
        return  # parallel path handles everything

    # ── Serial mode (legacy) ──────────────────────────────────────
    # Phase 2: thinking
    pub('status', {'phase': 'thinking', 'message': '正在分析需求...'})

    first_token_sent = False
    t_stream_start = time.monotonic()
    t_first_token = None
    t_first_requirement = None
    _pending_design_decisions = None

    # ── Requirements progressive save state ──
    _requirements_created: list[dict] = []
    _requirements_updated: list[dict] = []
    _saved_requirement_ids: set[int] = set()
    _tool_use_input_backfilled = None

    try:
        for event in chat_service.chat_stream(
            history,
            content,
            attachments=attachments if attachments else None,
            aa_memory_context=aa_memory_context if aa_memory_context else None,
            existing_requirements=existing_requirements if existing_requirements else None,
            conversation_id=conversation.id,
            selected_elements=selected_elements,
        ):
            if event['type'] == 'token':
                if not first_token_sent:
                    first_token_sent = True
                    t_first_token = time.monotonic()
                    logger.info(
                        "[chat_task][perf] TTFT (time-to-first-token): %.2fs (conv=%d)",
                        t_first_token - t_stream_start, conversation_id,
                    )
                    pub('status', {'phase': 'streaming', 'message': '正在生成回复...'})
                full_content += event['content']
                pub('token', {'content': event['content']})

            elif event['type'] == 'requirement_start':
                index = event.get('index', 0)
                if index == 0:
                    t_first_requirement = time.monotonic()
                    logger.info(
                        "[chat_task][perf] first_requirement_start: %.2fs from stream_start (conv=%d)",
                        t_first_requirement - t_stream_start, conversation_id,
                    )
                    pub('status', {'phase': 'extracting', 'message': '正在提取需求列表...'})
                pub('requirement_start', {
                    'index': index,
                    'is_implicit': event.get('is_implicit', False),
                })

            elif event['type'] == 'status':
                # Forward status events from agentic loop (design query phases)
                pub('status', {
                    'phase': event.get('phase', 'thinking'),
                    'message': event.get('message', ''),
                })

            elif event['type'] == 'requirement_token':
                pub('requirement_token', {
                    'content': event.get('content', ''),
                    'index': event.get('index', 0),
                })

            elif event['type'] == 'requirement_end':
                pub('requirement_end', {
                    'index': event.get('index', 0),
                    'is_implicit': event.get('is_implicit', False),
                })

            elif event['type'] == 'requirement':
                pub('requirement', {
                    'requirement': event.get('requirement', {}),
                    'index': event.get('index', 0),
                    'is_implicit': event.get('is_implicit', False),
                })

            elif event['type'] == 'requirements':
                requirements_data = event.get('requirements', [])
                pub('requirements', {'requirements': requirements_data})

            elif event['type'] == 'requirements_final':
                # ── Save requirements to DB immediately (before done) ──
                reqs_final = event.get('requirements', [])
                implicit_reqs_final = event.get('implicit_requirements', [])
                tool_use_id = event.get('tool_use_id', '')
                tool_use_input = event.get('tool_use_input')
                logger.info(
                    "[chat_task] requirements_final: saving %d + %d implicit requirements (conv=%d)",
                    len(reqs_final), len(implicit_reqs_final), conversation_id,
                )
                for req in reqs_final:
                    saved = _save_single_requirement(conversation, req)
                    if saved:
                        action = saved.pop('_action', 'created')
                        if action == 'created':
                            _requirements_created.append(saved)
                        else:
                            _requirements_updated.append(saved)
                        _saved_requirement_ids.add(saved['id'])
                for req in implicit_reqs_final:
                    if isinstance(req, dict):
                        req['is_implicit'] = True
                    saved = _save_single_requirement(conversation, req)
                    if saved:
                        action = saved.pop('_action', 'created')
                        if action == 'created':
                            _requirements_created.append(saved)
                        else:
                            _requirements_updated.append(saved)
                        _saved_requirement_ids.add(saved['id'])

                # Backfill tool_use_input with real DB IDs
                if tool_use_input and isinstance(tool_use_input, dict) and 'requirements' in tool_use_input:
                    all_processed = _requirements_created + _requirements_updated
                    for req_input in tool_use_input['requirements']:
                        if req_input.get('id') is None and req_input.get('content'):
                            for processed in all_processed:
                                if processed['content'] == req_input['content']:
                                    req_input['id'] = processed['id']
                                    break
                    _tool_use_input_backfilled = tool_use_input

                # Ensure project.main_conversation is set
                project = conversation.project
                if project and not project.main_conversation_id:
                    project.main_conversation = conversation
                    project.save(update_fields=['main_conversation'])

                # Publish requirements with DB IDs to frontend
                pub('requirements_saved', {
                    'requirements_created': _requirements_created,
                    'requirements_updated': _requirements_updated,
                })
                logger.info(
                    "[chat_task] requirements saved: created=%d, updated=%d (conv=%d)",
                    len(_requirements_created), len(_requirements_updated), conversation_id,
                )

                # ── new: estimate team and pub three events ──
                from api.team_estimator import estimate_team
                from api.models import Project

                pub('team_estimate_start', {
                    'message': 'Estimating team composition...',
                })

                all_saved = _requirements_created + _requirements_updated
                estimator_input = [
                    {
                        "id": r['id'],
                        "content": r['content'],
                        "role": r.get('role', ''),
                    }
                    for r in all_saved
                ]
                if estimator_input:
                    estimate = estimate_team(estimator_input)
                else:
                    estimate = {"roles": [], "error": ""}
                roles = estimate.get('roles', [])

                for idx, role in enumerate(roles):
                    pub('role_estimate', {
                        'role': role,
                        'index': idx,
                        'total': len(roles),
                    })

                team_project = Project.objects.filter(
                    main_conversation=conversation,
                ).first()
                if team_project is not None:
                    team_project.team_plan = roles
                    team_project.save(update_fields=['team_plan', 'updated_at'])

                pub('team_estimate_end', {
                    'role_count': len(roles),
                    'error': estimate.get('error', ''),
                })

            elif event['type'] == 'done':
                t_stream_done = time.monotonic()
                logger.info(
                    "[chat_task][perf] LLM_STREAM_TOTAL: %.2fs, text_len=%d, reqs=%d (conv=%d)",
                    t_stream_done - t_stream_start,
                    len(event.get('content', '')),
                    len(event.get('requirements', [])),
                    conversation_id,
                )

                full_content = event['content']
                completeness_assessment = event.get('completeness_assessment')
                tool_use_id = event.get('tool_use_id', '')
                tool_use_input = _tool_use_input_backfilled or event.get('tool_use_input')

                # ── Resolve project ─────────────────────────────────
                project = conversation.project
                if project is None:
                    project = getattr(conversation, 'as_main_project', None)
                    if project:
                        conversation.project = project
                        conversation.save(update_fields=['project'])
                        project.main_conversation = conversation
                        project.save(update_fields=['main_conversation'])
                        logger.info("Fixed conversation %s project FK -> %s", conversation.id, project.id)

                # ── Create assistant message ────────────────────────
                t_db_start = time.monotonic()
                assistant_message = Message.objects.create(
                    conversation=conversation,
                    type='assistant',
                    content=full_content,
                    tool_use_id=tool_use_id,
                    tool_use_input=tool_use_input,
                )

                # Save assistant message to AA memory
                try:
                    memory_store.append(user_id, 'assistant', full_content)
                except Exception as e:
                    logger.warning("Failed to save assistant message to AA memory: %s", e)

                # ── Fallback: save requirements if requirements_final was missed ──
                requirements_created = list(_requirements_created)
                requirements_updated = list(_requirements_updated)
                if not _saved_requirement_ids:
                    # requirements_final event was never received — save now
                    requirements_data = event.get('requirements', [])
                    implicit_reqs_data = event.get('implicit_requirements', [])
                    all_reqs = list(requirements_data or [])
                    for imp in (implicit_reqs_data or []):
                        if isinstance(imp, dict):
                            imp['is_implicit'] = True
                        all_reqs.append(imp)
                    if all_reqs:
                        logger.info("[chat_task] Fallback: saving %d requirements in done handler (conv=%d)",
                                    len(all_reqs), conversation_id)
                        for req in all_reqs:
                            saved = _save_single_requirement(conversation, req)
                            if saved:
                                action = saved.pop('_action', 'created')
                                if action == 'created':
                                    requirements_created.append(saved)
                                else:
                                    requirements_updated.append(saved)

                # Backfill tool_use_input with real DB IDs
                if tool_use_input and isinstance(tool_use_input, dict) and 'requirements' in tool_use_input:
                    all_processed = requirements_created + requirements_updated
                    id_updated = False
                    for req_input in tool_use_input['requirements']:
                        if req_input.get('id') is None and req_input.get('content'):
                            for processed in all_processed:
                                if processed['content'] == req_input['content']:
                                    req_input['id'] = processed['id']
                                    id_updated = True
                                    break
                    if id_updated:
                        assistant_message.tool_use_input = tool_use_input
                        assistant_message.save(update_fields=['tool_use_input'])

                # Ensure project.main_conversation is set
                if project and not project.main_conversation_id:
                    project.main_conversation = conversation
                    project.save(update_fields=['main_conversation'])

                # ── Completeness assessment / project metadata ──────
                artifact_type = event.get('artifact_type')
                deployment_topology = event.get('deployment_topology')
                project_name = event.get('project_name')
                deliverables = event.get('deliverables')
                assessment = completeness_assessment or conversation.completeness_assessment or {}
                if artifact_type:
                    assessment['artifact_type'] = artifact_type
                if deployment_topology:
                    assessment['deployment_topology'] = deployment_topology
                if project_name:
                    assessment['project_name'] = project_name
                if deliverables:
                    assessment['deliverables'] = deliverables
                if assessment:
                    conversation.completeness_assessment = assessment
                    conversation.save(update_fields=['completeness_assessment', 'updated_at'])

                if project_name and project:
                    current_name = project.name
                    if current_name.startswith('项目 ') or current_name.startswith('设计项目 ') or not current_name:
                        project.name = project_name
                        project.save(update_fields=['name'])
                        logger.info("Updated project name to: %s", project_name)

                if artifact_type and project:
                    valid_types = {'web', 'document', 'code', 'design'}
                    if artifact_type in valid_types:
                        project.artifact_type = artifact_type
                        project.save(update_fields=['artifact_type', 'updated_at'])
                        logger.info("Updated project artifact_type to: %s", artifact_type)

                if deployment_topology and project:
                    valid_topologies = {'static', 'server', 'multi_service'}
                    if deployment_topology in valid_topologies:
                        project.deployment_topology = deployment_topology
                        project.save(update_fields=['deployment_topology', 'updated_at'])
                        logger.info("Updated project deployment_topology to: %s", deployment_topology)

                t_db_done = time.monotonic()
                logger.info(
                    "[chat_task][perf] DB_SAVE: %.2fs, created=%d, updated=%d (conv=%d)",
                    t_db_done - t_db_start,
                    len(requirements_created), len(requirements_updated),
                    conversation_id,
                )
                logger.info(
                    "[chat_task][perf] TASK_TOTAL: %.2fs | prepare=%.2fs llm=%.2fs db=%.2fs (conv=%d)",
                    t_db_done - t_task_start,
                    t_prepare_done - t_task_start,
                    t_stream_done - t_stream_start,
                    t_db_done - t_db_start,
                    conversation_id,
                )

                # ── Publish done event (lightweight confirmation) ──
                done_data = {
                    'user_message': {'id': user_message.id, 'type': 'user', 'content': content},
                    'assistant_message': {'id': assistant_message.id, 'type': 'assistant', 'content': full_content},
                    'requirements_created': requirements_created,
                    'requirements_updated': requirements_updated,
                    'completeness_assessment': completeness_assessment,
                    'project_name': project_name,
                    'deliverables': deliverables,
                }
                pub('done', done_data)

                # ── Async memory tasks (zero TTFT impact) ─────────
                try:
                    from api.tasks.memory_tasks import (
                        extract_facts_task,
                        summarize_session_task,
                    )
                    extract_facts_task.delay(
                        conversation_id=conversation_id,
                        user_id=user_id,
                        user_content=content,
                        assistant_content=full_content,
                    )
                    summarize_session_task.delay(
                        conversation_id=conversation_id,
                        user_id=user_id,
                    )
                except Exception:
                    logger.warning(
                        "[chat_task] Failed to schedule memory tasks (conv=%d)",
                        conversation_id,
                        exc_info=True,
                    )

                # ── Design prototype: decoupled as independent Celery task ──
                if _pending_design_decisions and _pending_design_decisions.get('generate_prototype'):
                    try:
                        action = _pending_design_decisions.get('prototype_action', 'create')
                        target_elements = _pending_design_decisions.get('target_elements')

                        # Build instructions
                        if action == 'modify' and target_elements:
                            parts = [f"用户要求: {content}", "", "目标元素:"]
                            for t in target_elements:
                                parts.append(f"  - {t.get('element_id', '?')}: {t.get('modification', '')}")
                            instructions = "\n".join(parts)
                        else:
                            instructions = content

                        # Pre-lookup/create DesignSession for immediate frontend notification
                        session_id = None
                        if action == 'modify':
                            from api.models import DesignSession as _DS
                            try:
                                existing = _DS.objects.filter(
                                    conversation=conversation,
                                    status__in=['active', 'completed'],
                                ).latest('updated_at')
                                session_id = str(existing.id)
                            except _DS.DoesNotExist:
                                action = 'create'

                        # Notify frontend via chat channel (before task starts)
                        pub('design_start', {'action': action, 'instructions': instructions})
                        if session_id:
                            pub('design_session_ready', {'session_id': session_id, 'action': action})

                        # Ensure project exists
                        if not project:
                            from tenants.models import Tenant
                            tenant_obj = Tenant.objects.filter(pk=tenant_id).first() if tenant_id else None
                            project = Project.objects.create(
                                name=f"设计项目 {conversation.id}",
                                description="自动创建的设计项目",
                                tenant=tenant_obj,
                            )
                            conversation.project = project
                            conversation.save(update_fields=['project'])
                            project.main_conversation = conversation
                            project.save(update_fields=['main_conversation'])
                            # Notify frontend so HomePage projectId state can update
                            pub('project_attached', {
                                'project_id': project.id,
                                'name': project.name,
                            })

                        # If task is running, write pending modification instead of new task
                        if session_id:
                            from api.services.design.tools import (
                                _set_session_signal,
                                _set_pending_modification,
                            )
                            from api.models import DesignSession as _DS2
                            _cur = _DS2.objects.filter(id=session_id).values_list("status", flat=True).first()
                            if _cur in ("generating", "background"):
                                _set_pending_modification(session_id, instructions, action)
                                _set_session_signal(session_id, "stop")
                                pub('design_resuming', {
                                    'session_id': session_id,
                                    'action': action,
                                })
                                logger.info(
                                    "[chat_task] Wrote pending modification for running session %s (conv=%d)",
                                    session_id, conversation_id,
                                )
                                _pending_design_decisions = None
                                continue  # Skip dispatching new task

                        # No running task: kick off independent design task
                        design_prototype_task.delay(
                            conversation_id=conversation.id,
                            project_id=str(project.id),
                            tenant_id=str(project.tenant_id) if project.tenant_id else (tenant_id or ''),
                            session_id=session_id,
                            action=action,
                            instructions=instructions,
                            chat_channel=channel,
                        )
                        logger.info(
                            "[chat_task] Dispatched design_prototype_task: action=%s, session=%s (conv=%d)",
                            action, session_id, conversation_id,
                        )
                    except Exception:
                        logger.exception("[chat_task] Failed to dispatch design prototype task (conv=%d)", conversation_id)
                        pub('design_error', {'error': 'Failed to start design generation'})
                    _pending_design_decisions = None

            elif event['type'] == 'feature_decisions':
                decisions = event.get('decisions', {})
                pub('feature_decisions', {'decisions': decisions})
                _pending_design_decisions = decisions

            elif event['type'] == 'error':
                pub('error', {'error': event['content']})

    except Exception as e:
        logger.exception("[chat_task] Error in chat stream processing")
        pub('error', {'error': str(e)})
        raise


def _handle_design_prototype(
    *,
    decisions: dict,
    user_content: str,
    conversation,
    tenant_id: str | None,
    pub,
) -> None:
    """Execute design prototype generation inside the Celery task.

    Extracted as a helper to keep the main task body readable.

    Args:
        decisions (`dict`):
            Feature decisions from the LLM.
        user_content (`str`):
            The original user message (used as design instructions).
        conversation:
            Conversation model instance.
        tenant_id (`str | None`):
            Tenant PK for project auto-creation.
        pub:
            Callable ``pub(event_type, data)`` for Centrifugo publishing.
    """
    from api.models import Project

    action = decisions.get('prototype_action', 'create')
    target_elements = decisions.get('target_elements')

    # Build instructions: if target_elements is provided, add precise element info
    if action == 'modify' and target_elements:
        parts = [f"用户要求: {user_content}", "", "目标元素:"]
        for t in target_elements:
            parts.append(f"  - {t.get('element_id', '?')}: {t.get('modification', '')}")
        instructions = "\n".join(parts)
    else:
        # For create: enrich instructions with project description (contains
        # the full requirement breakdown from multi-turn clarification) so the
        # design LLM has complete context, not just the last user message.
        project = conversation.project
        project_desc = getattr(project, 'description', None) if project else None
        if action == 'create' and project_desc:
            instructions = f"{user_content}\n\n## 完整需求描述\n{project_desc}"
        else:
            instructions = user_content

    # For modify, look up existing design session
    session_id = None
    if action == 'modify':
        from api.models import DesignSession as _DS
        try:
            existing = _DS.objects.filter(
                conversation=conversation,
                status__in=['active', 'completed'],
            ).latest('updated_at')
            session_id = str(existing.id)
            logger.info("[chat_task] Reusing existing design session: %s", session_id)
        except _DS.DoesNotExist:
            logger.info("[chat_task] No existing session for modify, falling back to create")
            action = 'create'

    try:
        from api.services.design.tools import design_prototype_tool

        logger.info("[chat_task] Triggering design: action=%s, instructions=%s...", action, instructions[:50])

        project = conversation.project
        if not project:
            from tenants.models import Tenant
            tenant = Tenant.objects.filter(pk=tenant_id).first() if tenant_id else None
            logger.info("[chat_task] Creating project for conversation")
            project = Project.objects.create(
                name=f"设计项目 {conversation.id}",
                description="自动创建的设计项目",
                tenant=tenant,
            )
            conversation.project = project
            conversation.save(update_fields=['project'])
            project.main_conversation = conversation
            project.save(update_fields=['main_conversation'])
            logger.info("[chat_task] Created project %s", project.id)
            # Notify frontend so HomePage projectId state can update
            pub('project_attached', {
                'project_id': project.id,
                'name': project.name,
            })

            # Back-fill artifact_type and deployment_topology from assessment
            # (they were extracted before project existed)
            assessment = conversation.completeness_assessment or {}
            _update_fields = []
            _at = assessment.get('artifact_type')
            if _at and _at in {'web', 'document', 'code', 'design'}:
                project.artifact_type = _at
                _update_fields.append('artifact_type')
            _dt = assessment.get('deployment_topology')
            if _dt and _dt in {'static', 'server', 'multi_service'}:
                project.deployment_topology = _dt
                _update_fields.append('deployment_topology')
            _name = assessment.get('project_name')
            if _name:
                project.name = _name
                _update_fields.append('name')
            if _update_fields:
                project.save(update_fields=_update_fields)
                logger.info("[chat_task] Back-filled project fields: %s", _update_fields)

        resolved_tenant_id = str(project.tenant_id) if project.tenant_id else tenant_id
        project_id = str(project.id)

        pub('design_start', {'action': action, 'instructions': instructions})

        # Run the async generator synchronously (gevent-safe)
        async def _drain():
            async for resp in design_prototype_tool(
                action=action,
                instructions=instructions,
                conversation_id=str(conversation.id),
                project_id=project_id,
                tenant_id=resolved_tenant_id or '',
                session_id=session_id,
            ):
                if resp.content == "design_session_ready" and resp.metadata:
                    ready_session_id = resp.metadata.get('session_id')
                    logger.info("[chat_task] design_session_ready session_id=%s", ready_session_id)
                    pub('design_session_ready', {'session_id': ready_session_id, 'action': action})
                elif resp.is_last:
                    design_data = {
                        'content': resp.content,
                        'session_id': resp.metadata.get('session_id') if resp.metadata else None,
                        'epgz_url': resp.metadata.get('epgz_url') if resp.metadata else None,
                    }
                    logger.info(
                        "[chat_task] design_done session_id=%s, epgz_url=%s",
                        design_data.get('session_id'),
                        (design_data.get('epgz_url') or '')[:50],
                    )
                    pub('design_done', design_data)
                else:
                    pub('design_operation', {'operation': resp.content})

        _run_async_in_celery(_drain())

    except ImportError as e:
        logger.warning("[chat_task] Design tools not available: %s", e)
        pub('design_error', {'error': 'Design tools not available'})
    except Exception as e:
        logger.exception("[chat_task] Error executing design tool")
        pub('design_error', {'error': str(e)})


@shared_task(bind=True, ignore_result=True, time_limit=1800, soft_time_limit=1500)
def design_prototype_task(
    self,
    conversation_id: int,
    project_id: str,
    tenant_id: str,
    session_id: str | None,
    action: str,
    instructions: str,
    chat_channel: str = '',
):
    """Independent Celery task for design prototype generation.

    Decoupled from chat_stream_task to avoid blocking the chat greenlet.
    Publishes events via the design:{sessionId} Centrifugo channel.

    Args:
        conversation_id: Conversation PK.
        project_id: Project UUID string.
        tenant_id: Tenant UUID string.
        session_id: Existing DesignSession UUID (for modify) or None.
        action: 'create' or 'modify'.
        instructions: Design instructions text.
        chat_channel: Chat Centrifugo channel for design_session_ready fallback.
    """
    from observability.centrifugo import get_centrifugo_client

    cf_client = get_centrifugo_client()

    def pub_chat(event_type: str, data: dict) -> None:
        """Publish to the original chat channel (for design_session_ready)."""
        if cf_client and chat_channel:
            try:
                cf_client.publish(chat_channel, {'type': event_type, **data})
            except Exception:
                logger.warning("[design_task] Failed to publish %s to chat channel", event_type)

    try:
        from api.services.design.tools import design_prototype_tool

        logger.info("[design_task] Starting: action=%s, session=%s, conv=%d", action, session_id, conversation_id)

        # Record Celery task ID and set status to generating
        if session_id:
            from api.models import DesignSession
            DesignSession.objects.filter(id=session_id).update(
                celery_task_id=self.request.id or "",
                status="generating",
            )

        async def _drain():
            async for resp in design_prototype_tool(
                action=action,
                instructions=instructions,
                conversation_id=str(conversation_id),
                project_id=project_id,
                tenant_id=tenant_id,
                session_id=session_id,
            ):
                if resp.content == "design_session_ready" and resp.metadata:
                    ready_session_id = resp.metadata.get('session_id')
                    logger.info("[design_task] design_session_ready session_id=%s", ready_session_id)
                    # Notify frontend via chat channel (if session wasn't pre-created)
                    pub_chat('design_session_ready', {
                        'session_id': ready_session_id,
                        'action': action,
                    })
                elif resp.is_last:
                    design_data = {
                        'content': resp.content,
                        'session_id': resp.metadata.get('session_id') if resp.metadata else None,
                        'epgz_url': resp.metadata.get('epgz_url') if resp.metadata else None,
                    }
                    logger.info(
                        "[design_task] design_done session_id=%s, epgz_url=%s",
                        design_data.get('session_id'),
                        (design_data.get('epgz_url') or '')[:50],
                    )
                    # Notify via chat channel so frontend knows design is complete
                    pub_chat('design_done', design_data)
                # design_operation events are published by design_prototype_tool
                # directly to design:{sessionId} via publish_design_operation

        _run_async_in_celery(_drain())

    except ImportError as e:
        logger.warning("[design_task] Design tools not available: %s", e)
        pub_chat('design_error', {'error': 'Design tools not available'})
    except Exception as e:
        logger.exception("[design_task] Error executing design tool")
        pub_chat('design_error', {'error': str(e)})
