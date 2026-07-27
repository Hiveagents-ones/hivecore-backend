# -*- coding: utf-8 -*-
"""Regression tests for preview expiry and ECI cleanup ownership."""
import asyncio
import concurrent.futures
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone as dt_timezone
import os
from pathlib import Path
import runpy
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import warnings

import pytest
from django.contrib.auth import get_user_model
from django.db import DatabaseError
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from api.models import Project
from execution.models import ExecutionRound, PreviewSession
from execution.preview_tasks import (
    _run_async,
    cleanup_expired_previews,
    stop_preview_task,
)
from execution.preview_service import stop_ecs_container
from execution.preview_views import (
    PreviewExtendView,
    PreviewStatusView,
    PreviewStopView,
)
from execution.tasks import _cleanup_stale_eci_tasks
from tenants.models import Tenant


@pytest.fixture()
def preview_rows(db):
    """Create the tenant/project/round rows required by PreviewSession."""
    tenant = Tenant.objects.create(
        name="Preview expiry tenant",
        slug="preview-expiry-tenant",
    )
    project = Project.objects.create(name="Preview expiry project")
    execution_round = ExecutionRound.objects.create(
        tenant=tenant,
        project=project,
        status="completed",
        ecs_context={
            "task_arn": "eci-preview-extended",
            "container_group_id": "eci-preview-extended",
        },
    )
    return tenant, project, execution_round


def _create_preview(execution_round, *, expires_at, status="running"):
    return PreviewSession.objects.create(
        tenant=execution_round.tenant,
        execution_round=execution_round,
        status=status,
        preview_type="frontend",
        container_ip="10.0.0.8",
        exposed_port=8080,
        expires_at=expires_at,
    )


@pytest.mark.django_db
def test_expired_running_session_does_not_publish_preview_url(preview_rows):
    """Removing the expiry check must expose a stale wildcard URL again."""
    _, _, execution_round = preview_rows
    session = _create_preview(
        execution_round,
        expires_at=timezone.now() - timedelta(seconds=1),
    )

    assert session.is_expired is True
    assert session.preview_url == ""


@pytest.mark.django_db
def test_preview_expires_at_the_exact_deadline(preview_rows):
    """The advertised deadline itself must no longer be considered live."""
    _, _, execution_round = preview_rows
    deadline = timezone.now() + timedelta(hours=1)
    session = _create_preview(execution_round, expires_at=deadline)

    with patch("execution.models.timezone.now", return_value=deadline):
        assert session.is_expired is True
        assert session.preview_url == ""


@pytest.mark.django_db
def test_extend_expiry_adds_hours_to_existing_future_deadline(preview_rows):
    """Extending early must not shorten a preview that already has time left."""
    _, _, execution_round = preview_rows
    old_expiry = timezone.now() + timedelta(hours=48)
    session = _create_preview(execution_round, expires_at=old_expiry)

    session.extend_expiry(24)

    assert session.expires_at == old_expiry + timedelta(hours=24)


@pytest.mark.django_db
def test_extend_api_returns_old_and_frontend_compatible_expiry_keys(
    preview_rows,
):
    """Dropping either response key breaks an existing backend/frontend client."""
    tenant, _, execution_round = preview_rows
    session = _create_preview(
        execution_round,
        expires_at=timezone.now() + timedelta(hours=1),
    )
    user = get_user_model().objects.create_user(
        username="preview-expiry-user",
        password="irrelevant-for-force-authenticate",
    )
    request = APIRequestFactory().post(
        f"/api/v1/execution/rounds/{execution_round.id}/preview/extend/",
        {"hours": 2},
        format="json",
    )
    request.tenant = tenant
    force_authenticate(request, user=user)

    response = PreviewExtendView.as_view()(request, pk=execution_round.id)
    session.refresh_from_db()

    assert response.status_code == 200
    assert response.data["expires_at"] == session.expires_at.isoformat()
    assert response.data["new_expires_at"] == session.expires_at.isoformat()


@pytest.mark.django_db
def test_status_api_keeps_expiry_contract_after_cleanup_stops_preview(
    preview_rows,
):
    """A stopped expired session must remain distinguishable from deployment."""
    tenant, _, execution_round = preview_rows
    deadline = timezone.now() - timedelta(minutes=1)
    _create_preview(
        execution_round,
        expires_at=deadline,
        status="stopped",
    )
    user = get_user_model().objects.create_user(
        username="preview-status-user",
        password="irrelevant-for-force-authenticate",
    )
    request = APIRequestFactory().get(
        f"/api/v1/execution/rounds/{execution_round.id}/preview/",
    )
    request.tenant = tenant
    force_authenticate(request, user=user)

    response = PreviewStatusView.as_view()(request, pk=execution_round.id)

    assert response.status_code == 200
    assert response.data["status"] == "stopped"
    assert response.data["preview_url"] == ""
    assert response.data["expires_at"] == deadline.isoformat()
    assert response.data["is_expired"] is True


@pytest.mark.django_db
def test_stop_api_claim_blocks_extension_before_task_starts(
    preview_rows,
):
    """A returned stop request must persist before its task reaches a worker."""
    tenant, _, execution_round = preview_rows
    original_expiry = timezone.now() + timedelta(hours=1)
    session = _create_preview(
        execution_round,
        expires_at=original_expiry,
    )
    user = get_user_model().objects.create_user(
        username="preview-stop-claim-user",
        password="irrelevant-for-force-authenticate",
    )
    stop_request = APIRequestFactory().post(
        f"/api/v1/execution/rounds/{execution_round.id}/preview/stop/",
        {},
        format="json",
    )
    stop_request.tenant = tenant
    force_authenticate(stop_request, user=user)
    extend_request = APIRequestFactory().post(
        f"/api/v1/execution/rounds/{execution_round.id}/preview/extend/",
        {"hours": 24},
        format="json",
    )
    extend_request.tenant = tenant
    force_authenticate(extend_request, user=user)
    status_seen_by_enqueue = []

    def enqueue_after_claim(session_id):
        status_seen_by_enqueue.append(
            PreviewSession.objects.get(id=session_id).status,
        )

    with patch(
        "execution.preview_views.stop_preview_task.delay",
        side_effect=enqueue_after_claim,
    ):
        stop_response = PreviewStopView.as_view()(
            stop_request,
            pk=execution_round.id,
        )

    extend_response = PreviewExtendView.as_view()(
        extend_request,
        pk=execution_round.id,
    )
    session.refresh_from_db()

    assert stop_response.data["status"] == "stopping"
    assert status_seen_by_enqueue == ["stopping"]
    assert extend_response.status_code == 409
    assert extend_response.data["status"] == "stopping"
    assert session.status == "stopping"
    assert session.expires_at == original_expiry
    session.full_clean(exclude=["preview_config"])


@pytest.mark.django_db(transaction=True)
def test_broker_failure_returns_error_and_periodic_cleanup_recovers(
    preview_rows,
):
    """A committed stopping claim must survive a broker outage and converge."""
    tenant, _, execution_round = preview_rows
    session = _create_preview(
        execution_round,
        expires_at=timezone.now() + timedelta(hours=12),
    )
    user = get_user_model().objects.create_user(
        username="preview-broker-failure-user",
        password="irrelevant-for-force-authenticate",
    )
    request = APIRequestFactory().post(
        f"/api/v1/execution/rounds/{execution_round.id}/preview/stop/",
        {},
        format="json",
    )
    request.tenant = tenant
    force_authenticate(request, user=user)

    with patch(
        "execution.preview_tasks.reload_caddy_task.delay",
        side_effect=RuntimeError("broker unavailable"),
    ), patch(
        "execution.preview_views.stop_preview_task.delay",
        side_effect=RuntimeError("broker unavailable"),
    ):
        response = PreviewStopView.as_view()(request, pk=execution_round.id)

    session.refresh_from_db()
    assert response.status_code == 503
    assert response.data["status"] == "queue_error"
    assert session.status == "stopping"

    with patch(
        "execution.preview_service.stop_ecs_container",
        AsyncMock(return_value=True),
    ):
        recovery = cleanup_expired_previews()

    session.refresh_from_db()
    assert recovery["stopped"] == 1
    assert session.status == "stopped"


@pytest.mark.django_db
def test_generic_cleanup_only_exempts_active_preview_with_runtime_tags(
    preview_rows,
):
    """Actual ECI tags route active previews away from the generic sweep."""
    tenant, project, execution_round = preview_rows
    _create_preview(
        execution_round,
        expires_at=timezone.now() + timedelta(days=3),
    )
    stopped_round = ExecutionRound.objects.create(
        tenant=tenant,
        project=project,
        status="completed",
        ecs_context={
            "task_arn": "eci-preview-stopped",
            "container_group_id": "eci-preview-stopped",
        },
    )
    _create_preview(
        stopped_round,
        expires_at=timezone.now() - timedelta(days=2),
        status="stopped",
    )
    created_at = (
        datetime.now(dt_timezone.utc) - timedelta(hours=72)
    ).isoformat().replace("+00:00", "Z")
    preview_group = SimpleNamespace(
        container_group_id="eci-preview-extended",
        container_group_name="preview-old-but-extended",
        creation_time=created_at,
        tags=[
            SimpleNamespace(key="execution_id", value=str(execution_round.id)),
            SimpleNamespace(key="tenant_id", value=str(tenant.id)),
            SimpleNamespace(key="role", value="orchestrator"),
        ],
    )
    stopped_preview_group = SimpleNamespace(
        container_group_id="eci-preview-stopped",
        container_group_name="preview-stopped-but-left-behind",
        creation_time=created_at,
        tags=[
            SimpleNamespace(key="execution_id", value=str(stopped_round.id)),
            SimpleNamespace(key="tenant_id", value=str(tenant.id)),
            SimpleNamespace(key="role", value="orchestrator"),
        ],
    )
    ordinary_group = SimpleNamespace(
        container_group_id="eci-ordinary-stale",
        container_group_name="ordinary-stale",
        creation_time=created_at,
        tags=[
            SimpleNamespace(key="execution_id", value="ordinary-round-id"),
            SimpleNamespace(key="tenant_id", value=str(tenant.id)),
            SimpleNamespace(key="role", value="orchestrator"),
        ],
    )
    fake_client = MagicMock()
    fake_client.describe_container_groups.return_value = SimpleNamespace(
        body=SimpleNamespace(
            container_groups=[
                preview_group,
                stopped_preview_group,
                ordinary_group,
            ],
        ),
    )

    with patch(
        "alibabacloud_eci20180808.client.Client",
        return_value=fake_client,
    ), patch(
        "alibabacloud_tea_openapi.models.Config",
        return_value=MagicMock(),
    ), patch(
        "alibabacloud_eci20180808.models.DescribeContainerGroupsRequest",
        return_value=MagicMock(),
    ), patch(
        "alibabacloud_eci20180808.models.DeleteContainerGroupRequest",
        side_effect=lambda **kwargs: SimpleNamespace(**kwargs),
    ):
        result = _cleanup_stale_eci_tasks(
            max_age_hours=24,
            dry_run=False,
        )

    assert result["stopped"] == 2
    deleted_ids = [
        call.args[0].container_group_id
        for call in fake_client.delete_container_group.call_args_list
    ]
    assert deleted_ids == [
        "eci-preview-stopped",
        "eci-ordinary-stale",
    ]


def test_stop_container_treats_already_absent_eci_as_success():
    """A retry after DB commit failure must converge if ECI is already gone."""
    fake_launcher = MagicMock(region="cn-shanghai")
    fake_launcher.eci.delete_container_group.side_effect = RuntimeError(
        "delete response lost",
    )
    fake_launcher.eci.describe_container_groups.return_value = SimpleNamespace(
        body=SimpleNamespace(container_groups=[]),
    )

    with patch(
        "orchestration.eci_launcher.ECIAgentLauncher",
        return_value=fake_launcher,
    ), patch(
        "alibabacloud_eci20180808.models.DeleteContainerGroupRequest",
        side_effect=lambda **kwargs: SimpleNamespace(**kwargs),
    ), patch(
        "alibabacloud_eci20180808.models.DescribeContainerGroupsRequest",
        side_effect=lambda **kwargs: SimpleNamespace(**kwargs),
    ):
        result = asyncio.run(stop_ecs_container("eci-already-gone"))

    assert result is True
    fake_launcher.eci.describe_container_groups.assert_called_once()


def test_run_async_does_not_use_deprecated_implicit_event_loop():
    """Synchronous Celery tasks must create an explicit event loop."""
    async def value():
        return "ok"

    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        assert _run_async(value()) == "ok"


@pytest.mark.django_db
def test_cleanup_recovers_after_remote_stop_succeeds_before_db_failure(
    preview_rows,
):
    """An idempotent retry must repair a failed post-delete DB write."""
    _, _, execution_round = preview_rows
    session = _create_preview(
        execution_round,
        expires_at=timezone.now() - timedelta(minutes=1),
    )
    original_mark_stopped = PreviewSession.mark_stopped
    mark_attempts = 0

    def flaky_mark_stopped(target):
        nonlocal mark_attempts
        mark_attempts += 1
        if mark_attempts == 1:
            raise DatabaseError("simulated commit-path failure")
        return original_mark_stopped(target)

    stop_container = AsyncMock(return_value=True)
    with patch(
        "execution.preview_service.stop_ecs_container",
        stop_container,
    ), patch.object(
        PreviewSession,
        "mark_stopped",
        flaky_mark_stopped,
    ):
        first = cleanup_expired_previews()
        second = cleanup_expired_previews()

    session.refresh_from_db()
    assert first["failed"] == 1
    assert second["stopped"] == 1
    assert session.status == "stopped"
    assert stop_container.await_count == 2


@pytest.mark.django_db
def test_stopping_task_retries_db_failure_and_converges(preview_rows):
    """A lost DB write after ECI deletion must retry from stopping."""
    _, _, execution_round = preview_rows
    session = _create_preview(
        execution_round,
        expires_at=timezone.now() + timedelta(hours=1),
        status="stopping",
    )
    original_mark_stopped = PreviewSession.mark_stopped
    mark_attempts = 0

    def flaky_mark_stopped(target):
        nonlocal mark_attempts
        mark_attempts += 1
        if mark_attempts == 1:
            raise DatabaseError("simulated stop status write failure")
        return original_mark_stopped(target)

    stop_container = AsyncMock(return_value=True)
    with patch(
        "execution.preview_service.stop_ecs_container",
        stop_container,
    ), patch.object(
        PreviewSession,
        "mark_stopped",
        flaky_mark_stopped,
    ):
        with pytest.raises(
            DatabaseError,
            match="simulated stop status write failure",
        ):
            stop_preview_task.run(str(session.id))

        session.refresh_from_db()
        assert session.status == "stopping"

        second = stop_preview_task.run(str(session.id))

    session.refresh_from_db()
    assert second["status"] == "stopped"
    assert session.status == "stopped"
    assert stop_container.await_count == 2


@pytest.mark.django_db
def test_exhausted_stop_retry_marks_error_for_generic_recovery(preview_rows):
    """The final failed stop attempt must release stopping ownership."""
    _, _, execution_round = preview_rows
    session = _create_preview(
        execution_round,
        expires_at=timezone.now() + timedelta(hours=1),
        status="stopping",
    )

    stop_preview_task.push_request(
        retries=stop_preview_task.max_retries,
        called_directly=False,
        is_eager=True,
    )
    try:
        with patch(
            "execution.preview_service.stop_ecs_container",
            AsyncMock(return_value=False),
        ), pytest.raises(
            RuntimeError,
            match="Preview container stop returned false",
        ):
            stop_preview_task.run(str(session.id))
    finally:
        stop_preview_task.pop_request()

    session.refresh_from_db()
    assert session.status == "error"
    assert "Preview stop failed" in session.status_message


@pytest.mark.django_db
def test_preview_cleanup_uses_expiry_and_claims_session_once(preview_rows):
    """Repeated Beat runs must not stop or enqueue the same expired preview twice."""
    _, project, expired_round = preview_rows
    expired = _create_preview(
        expired_round,
        expires_at=timezone.now() - timedelta(minutes=1),
    )
    future_round = ExecutionRound.objects.create(
        tenant=expired_round.tenant,
        project=project,
        status="completed",
        ecs_context={"task_arn": "eci-preview-future"},
    )
    future = _create_preview(
        future_round,
        expires_at=timezone.now() + timedelta(hours=12),
    )

    stop_container = AsyncMock(return_value=True)
    with patch(
        "execution.preview_service.stop_ecs_container",
        stop_container,
    ):
        first = cleanup_expired_previews()
        second = cleanup_expired_previews()

    expired.refresh_from_db()
    future.refresh_from_db()
    assert first == {
        "status": "completed",
        "expired_count": 1,
        "stopped": 1,
        "failed": 0,
    }
    assert second == {
        "status": "completed",
        "expired_count": 0,
        "stopped": 0,
        "failed": 0,
    }
    assert expired.status == "stopped"
    assert future.status == "running"
    stop_container.assert_awaited_once_with(
        "eci-preview-extended",
        "Preview session expired",
    )


@pytest.mark.django_db
def test_failed_manual_stop_retries_without_marking_stopped(preview_rows):
    """A failed ECI deletion must retry without claiming success."""
    _, _, execution_round = preview_rows
    session = _create_preview(
        execution_round,
        expires_at=timezone.now() + timedelta(hours=1),
    )

    with patch(
        "execution.preview_service.stop_ecs_container",
        AsyncMock(return_value=False),
    ):
        with pytest.raises(
            RuntimeError,
            match="Preview container stop returned false",
        ):
            stop_preview_task.run(str(session.id))

    session.refresh_from_db()
    assert session.status == "running"


def test_preview_expiry_cleanup_is_registered_in_beat():
    """Removing the Beat entry must leave expired previews running again."""
    settings_path = Path(__file__).parents[1] / "backend" / "settings.py"
    with patch.dict(
        os.environ,
        {
            "CLOUD_PROVIDER": "local",
            "DATABASE_URL": "postgresql://user:pass@localhost:5432/test",
        },
    ):
        production_settings = runpy.run_path(str(settings_path))

    entries = production_settings["CELERY_BEAT_SCHEDULE"]
    assert entries["cleanup-expired-previews"]["task"] == (
        "execution.preview_tasks.cleanup_expired_previews"
    )


@pytest.mark.django_db(transaction=True)
def test_concurrent_manual_stop_serializes_extension_success(preview_rows):
    """An extension must not report extended behind an in-flight old stop."""
    tenant, _, execution_round = preview_rows
    session = _create_preview(
        execution_round,
        expires_at=timezone.now() + timedelta(hours=1),
    )
    user = get_user_model().objects.create_user(
        username="preview-concurrency-user",
        password="irrelevant-for-force-authenticate",
    )
    request = APIRequestFactory().post(
        f"/api/v1/execution/rounds/{execution_round.id}/preview/extend/",
        {"hours": 24},
        format="json",
    )
    request.tenant = tenant
    force_authenticate(request, user=user)

    # SQLite has no SELECT FOR UPDATE. Model its row-lock behavior around the
    # real QuerySet flag so this fails if either atomic() or
    # select_for_update() is removed from either concurrent code path.
    from django.db.models.query import QuerySet

    row_lock = threading.Lock()
    transaction_state = threading.local()
    original_get = QuerySet.get
    extension_lock_attempted = threading.Event()

    @contextmanager
    def serialized_atomic(*args, **kwargs):
        del args, kwargs
        transaction_state.in_atomic = True
        transaction_state.held_locks = []
        try:
            yield
        finally:
            for held_lock in reversed(transaction_state.held_locks):
                held_lock.release()
            transaction_state.in_atomic = False

    def locking_get(queryset, *args, **kwargs):
        if queryset.query.select_for_update:
            if not getattr(transaction_state, "in_atomic", False):
                raise RuntimeError("select_for_update outside atomic")
            if getattr(transaction_state, "is_extension", False):
                extension_lock_attempted.set()
            row_lock.acquire()
            transaction_state.held_locks.append(row_lock)
        return original_get(queryset, *args, **kwargs)

    stop_entered = threading.Event()
    release_stop = threading.Event()

    async def slow_stop(*args, **kwargs):
        del args, kwargs
        stop_entered.set()
        if not release_stop.wait(timeout=3):
            raise TimeoutError("test did not release stop")
        return True

    def extend_request():
        transaction_state.is_extension = True
        try:
            return PreviewExtendView.as_view()(request, pk=execution_round.id)
        finally:
            transaction_state.is_extension = False

    with patch(
        "django.db.transaction.atomic",
        serialized_atomic,
    ), patch(
        "django.db.models.query.QuerySet.get",
        locking_get,
    ), patch(
        "execution.preview_service.stop_ecs_container",
        side_effect=slow_stop,
    ), concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        stop_future = executor.submit(stop_preview_task.run, str(session.id))
        assert stop_entered.wait(timeout=3)
        extend_future = executor.submit(extend_request)
        assert extension_lock_attempted.wait(timeout=3)
        release_stop.set()
        stop_result = stop_future.result(timeout=3)
        extend_response = extend_future.result(timeout=3)

    session.refresh_from_db()
    assert stop_result["status"] == "stopped"
    assert extend_response.data["status"] == "not_running"
    assert session.status == "stopped"


@pytest.mark.django_db
def test_generic_cleanup_paginates_active_and_terminal_previews(preview_rows):
    """Later ECI pages must preserve active previews and reclaim leftovers."""
    tenant, project, active_round = preview_rows
    _create_preview(
        active_round,
        expires_at=timezone.now() + timedelta(days=3),
    )
    stopped_round = ExecutionRound.objects.create(
        tenant=tenant,
        project=project,
        status="completed",
        ecs_context={
            "task_arn": "eci-terminal-page-2",
            "container_group_id": "eci-terminal-page-2",
        },
    )
    _create_preview(
        stopped_round,
        expires_at=timezone.now() - timedelta(days=1),
        status="stopped",
    )
    stopping_round = ExecutionRound.objects.create(
        tenant=tenant,
        project=project,
        status="completed",
        ecs_context={
            "task_arn": "eci-stopping-page-2",
            "container_group_id": "eci-stopping-page-2",
        },
    )
    _create_preview(
        stopping_round,
        expires_at=timezone.now() + timedelta(hours=1),
        status="stopping",
    )
    created_at = (
        datetime.now(dt_timezone.utc) - timedelta(hours=72)
    ).isoformat().replace("+00:00", "Z")

    def group(container_id, execution_id):
        return SimpleNamespace(
            container_group_id=container_id,
            container_group_name=container_id,
            creation_time=created_at,
            tags=[
                SimpleNamespace(key="execution_id", value=execution_id),
                SimpleNamespace(key="tenant_id", value=str(tenant.id)),
                SimpleNamespace(key="role", value="orchestrator"),
            ],
        )

    pages = {
        None: SimpleNamespace(
            body=SimpleNamespace(
                container_groups=[group("eci-ordinary-page-1", "ordinary-1")],
                next_token="page-2",
            ),
        ),
        "page-2": SimpleNamespace(
            body=SimpleNamespace(
                container_groups=[
                    group("eci-preview-extended", str(active_round.id)),
                    group("eci-terminal-page-2", str(stopped_round.id)),
                    group("eci-stopping-page-2", str(stopping_round.id)),
                ],
                next_token=None,
            ),
        ),
    }
    requests = []
    fake_client = MagicMock()

    def describe(request):
        requests.append((request.limit, request.next_token))
        return pages[request.next_token]

    fake_client.describe_container_groups.side_effect = describe
    with patch(
        "alibabacloud_eci20180808.client.Client",
        return_value=fake_client,
    ), patch(
        "alibabacloud_tea_openapi.models.Config",
        return_value=MagicMock(),
    ):
        result = _cleanup_stale_eci_tasks(max_age_hours=24, dry_run=False)

    deleted_ids = [
        call.args[0].container_group_id
        for call in fake_client.delete_container_group.call_args_list
    ]
    assert requests == [(20, None), (20, "page-2")]
    assert result["checked"] == 4
    assert deleted_ids == ["eci-ordinary-page-1", "eci-terminal-page-2"]
