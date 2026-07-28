"""Regression tests for pinning a newly created execution round."""
from datetime import timedelta
from decimal import Decimal
import threading
from unittest import mock

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from api.models import Conversation, DeliveryStandard, Project, Requirement
from api.views import ProjectViewSetExtended
from execution.models import ExecutionRound, ScheduledRound
from execution.scheduled_rounds import dispatch_scheduled_rounds
from execution.views import ProjectExecuteView
from tenants.models import Tenant


_APPLY_ASYNC = "orchestration.tasks.execute_project_a2a.apply_async"


def _make_tenant(slug: str) -> Tenant:
    """Create a tenant that passes execution balance checks."""
    return Tenant.objects.create(
        name=slug,
        slug=slug,
        credits_balance=1000,
        wallet_balance=Decimal("100"),
        overdraft_limit=Decimal("0"),
    )


def _lifecycle(tenant: Tenant, user, project: Project):
    """Call the real lifecycle action through tenant filtering."""
    factory = APIRequestFactory()
    raw = factory.get(f"/api/v1/projects/{project.id}/lifecycle/")
    raw.tenant = tenant
    force_authenticate(raw, user=user)
    view = ProjectViewSetExtended.as_view({"get": "lifecycle"})
    return view(raw, pk=project.id)


@pytest.mark.django_db
def test_execute_post_pins_continuation_before_enqueue_and_202():
    """A delivered project must expose its new pending round immediately."""
    tenant = _make_tenant("execute-pointer")
    user = get_user_model().objects.create(username="execute-pointer")
    project = Project.objects.create(
        tenant=tenant,
        name="delivered",
        phase=Project.Phase.DELIVERY,
        status=Project.Status.COMPLETED,
    )
    old_round = ExecutionRound.objects.create(
        tenant=tenant,
        project=project,
        round_number=1,
        status="completed",
        user_acceptance="accepted",
    )
    project.latest_execution_round_id = str(old_round.id)
    project.save(update_fields=["latest_execution_round_id"])

    pointer_seen_at_enqueue = []
    celery_task = mock.Mock()
    celery_task.id = "celery-pointer-test"

    def record_enqueue(*, args, queue=None):
        project.refresh_from_db()
        pointer_seen_at_enqueue.append(project.latest_execution_round_id)
        return celery_task

    factory = APIRequestFactory()
    raw = factory.post(
        f"/api/v1/projects/{project.id}/execute/",
        {"requirement": "继续完善", "max_rounds": 1},
        format="json",
    )
    raw.tenant = tenant
    force_authenticate(raw, user=user)

    with mock.patch("redis.from_url") as redis_from_url, mock.patch(
        _APPLY_ASYNC,
        side_effect=record_enqueue,
    ):
        redis_from_url.return_value.ping.return_value = True
        response = ProjectExecuteView.as_view()(raw, project_id=project.id)

    assert response.status_code == 202
    new_round_id = response.data["execution_round_id"]
    assert pointer_seen_at_enqueue == [new_round_id]

    project.refresh_from_db()
    assert project.latest_execution_round_id == new_round_id
    lifecycle = _lifecycle(tenant, user, project)
    assert lifecycle.status_code == 200
    assert lifecycle.data["stage"] == "execute"
    assert lifecycle.data["round"]["id"] == new_round_id
    assert lifecycle.data["round"]["round_number"] == 2


@pytest.mark.django_db
def test_execute_uses_active_structured_requirements_not_chat_history():
    """Contradictory historical messages must not become the round scope."""
    tenant = _make_tenant("execute-structured-requirements")
    user = get_user_model().objects.create(username="execute-structured")
    conversation = Conversation.objects.create()
    project = Project.objects.create(
        tenant=tenant,
        name="structured",
        phase=Project.Phase.WORKING,
        main_conversation=conversation,
    )
    ExecutionRound.objects.create(
        tenant=tenant,
        project=project,
        round_number=1,
        status="completed",
    )
    Requirement.objects.create(
        conversation=conversation,
        content="旧公告文案 A",
        status=Requirement.RequirementStatus.PASSED,
    )
    active = Requirement.objects.create(
        conversation=conversation,
        content="今日豆单前端展示模块",
        status=Requirement.RequirementStatus.ACTIVE,
        role="前端开发",
    )
    DeliveryStandard.objects.create(
        requirement=active,
        content="页面显示唯一标记 P0P4-R15-0728",
        order=0,
    )

    factory = APIRequestFactory()
    raw = factory.post(
        f"/api/v1/projects/{project.id}/execute/",
        {
            "requirement": "旧公告文案 A\n旧公告文案 B\n当前豆单需求",
            "max_rounds": 1,
        },
        format="json",
    )
    raw.tenant = tenant
    force_authenticate(raw, user=user)
    celery_task = mock.Mock(id="structured-task")

    with mock.patch("redis.from_url") as redis_from_url, mock.patch(
        _APPLY_ASYNC,
        return_value=celery_task,
    ), mock.patch.object(
        ProjectExecuteView,
        "_ensure_team_members",
    ):
        redis_from_url.return_value.ping.return_value = True
        response = ProjectExecuteView.as_view()(raw, project_id=project.id)

    assert response.status_code == 202
    execution_round = ExecutionRound.objects.get(
        id=response.data["execution_round_id"],
    )
    assert "今日豆单前端展示模块" in execution_round.requirement_text
    assert "负责人领域：前端开发" in execution_round.requirement_text
    assert "页面显示唯一标记 P0P4-R15-0728" in execution_round.requirement_text
    assert "旧公告文案 A" not in execution_round.requirement_text
    assert "旧公告文案 B" not in execution_round.requirement_text
    assert execution_round.options["submitted_requirement"] == (
        "旧公告文案 A\n旧公告文案 B\n当前豆单需求"
    )


@pytest.mark.django_db
def test_execute_scope_matches_continuation_requirement_reset():
    """The round snapshot must include failed work but exclude delivered work."""
    tenant = _make_tenant("execute-continuation-scope")
    user = get_user_model().objects.create(username="execute-continuation")
    conversation = Conversation.objects.create()
    project = Project.objects.create(
        tenant=tenant,
        name="continuation",
        phase=Project.Phase.WORKING,
        main_conversation=conversation,
    )
    ExecutionRound.objects.create(
        tenant=tenant,
        project=project,
        round_number=1,
        status="completed",
    )
    Requirement.objects.create(
        conversation=conversation,
        content="已交付的旧功能",
        status=Requirement.RequirementStatus.PASSED,
    )
    Requirement.objects.create(
        conversation=conversation,
        content="上轮验收失败功能",
        status=Requirement.RequirementStatus.FAILED,
    )
    Requirement.objects.create(
        conversation=conversation,
        content="本轮新需求",
        status=Requirement.RequirementStatus.ACTIVE,
    )

    factory = APIRequestFactory()
    raw = factory.post(
        f"/api/v1/projects/{project.id}/execute/",
        {"requirement": "含有历史的客户端文本", "max_rounds": 1},
        format="json",
    )
    raw.tenant = tenant
    force_authenticate(raw, user=user)

    with mock.patch("redis.from_url") as redis_from_url, mock.patch(
        _APPLY_ASYNC,
        return_value=mock.Mock(id="continuation-task"),
    ), mock.patch.object(ProjectExecuteView, "_ensure_team_members"):
        redis_from_url.return_value.ping.return_value = True
        response = ProjectExecuteView.as_view()(raw, project_id=project.id)

    assert response.status_code == 202
    execution_round = ExecutionRound.objects.get(
        id=response.data["execution_round_id"],
    )
    assert "本轮新需求" in execution_round.requirement_text
    assert "上轮验收失败功能" in execution_round.requirement_text
    assert "已交付的旧功能" not in execution_round.requirement_text
    assert "含有历史的客户端文本" not in execution_round.requirement_text


@pytest.mark.django_db
def test_execute_empty_continuation_scope_uses_structured_passed_rows():
    """The reset fallback must never fall back to contradictory chat text."""
    tenant = _make_tenant("execute-empty-continuation")
    user = get_user_model().objects.create(username="execute-empty")
    conversation = Conversation.objects.create()
    project = Project.objects.create(
        tenant=tenant,
        name="empty-continuation",
        phase=Project.Phase.WORKING,
        main_conversation=conversation,
    )
    ExecutionRound.objects.create(
        tenant=tenant,
        project=project,
        round_number=1,
        status="completed",
    )
    Requirement.objects.create(
        conversation=conversation,
        content="已交付结构化需求",
        status=Requirement.RequirementStatus.PASSED,
        type=Requirement.RequirementType.CONSTRAINT,
    )

    factory = APIRequestFactory()
    raw = factory.post(
        f"/api/v1/projects/{project.id}/execute/",
        {"requirement": "已作废历史聊天", "max_rounds": 1},
        format="json",
    )
    raw.tenant = tenant
    force_authenticate(raw, user=user)

    with mock.patch("redis.from_url") as redis_from_url, mock.patch(
        _APPLY_ASYNC,
        return_value=mock.Mock(id="empty-task"),
    ), mock.patch.object(ProjectExecuteView, "_ensure_team_members"):
        redis_from_url.return_value.ping.return_value = True
        response = ProjectExecuteView.as_view()(raw, project_id=project.id)

    assert response.status_code == 202
    execution_round = ExecutionRound.objects.get(
        id=response.data["execution_round_id"],
    )
    assert "[约束] 已交付结构化需求" in execution_round.requirement_text
    assert "已作废历史聊天" not in execution_round.requirement_text


@pytest.mark.django_db(transaction=True)
def test_execute_thread_fallback_calls_real_async_entrypoint():
    """Redis failure must run the existing A2A coroutine in the fallback."""
    tenant = _make_tenant("execute-thread-fallback")
    user = get_user_model().objects.create(username="execute-thread-fallback")
    project = Project.objects.create(
        tenant=tenant,
        name="thread-fallback",
        phase=Project.Phase.CONVERSATION,
    )
    executed = threading.Event()
    calls = []

    async def record_execute(execution_round_id, celery_task):
        calls.append((execution_round_id, celery_task.request.id))
        executed.set()
        return {"success": True}

    factory = APIRequestFactory()
    raw = factory.post(
        f"/api/v1/projects/{project.id}/execute/",
        {"requirement": "线程回退", "max_rounds": 1},
        format="json",
    )
    raw.tenant = tenant
    force_authenticate(raw, user=user)

    with mock.patch("redis.from_url") as redis_from_url, mock.patch(
        "orchestration.tasks._execute_a2a_async",
        new=record_execute,
    ):
        redis_from_url.return_value.ping.side_effect = OSError(
            "redis unavailable"
        )
        response = ProjectExecuteView.as_view()(raw, project_id=project.id)
        assert executed.wait(timeout=2)

    assert response.status_code == 202
    round_id = response.data["execution_round_id"]
    assert response.data["execution_mode"] == "thread"
    assert calls == [(round_id, f"thread-{round_id}")]


@pytest.mark.django_db
def test_execute_initialization_failure_rolls_back_before_retry():
    """Team initialization failure must not leave a blocking pending round."""
    tenant = _make_tenant("execute-init-rollback")
    user = get_user_model().objects.create(username="execute-init-rollback")
    project = Project.objects.create(
        tenant=tenant,
        name="init-rollback",
        phase=Project.Phase.DELIVERY,
        status=Project.Status.COMPLETED,
    )
    old_round = ExecutionRound.objects.create(
        tenant=tenant,
        project=project,
        round_number=1,
        status="completed",
        user_acceptance="accepted",
    )
    project.latest_execution_round_id = str(old_round.id)
    project.save(update_fields=["latest_execution_round_id"])

    def make_request():
        factory = APIRequestFactory()
        raw = factory.post(
            f"/api/v1/projects/{project.id}/execute/",
            {"requirement": "初始化后重试", "max_rounds": 1},
            format="json",
        )
        raw.tenant = tenant
        force_authenticate(raw, user=user)
        return raw

    with mock.patch.object(
        ProjectExecuteView,
        "_ensure_team_members",
        side_effect=RuntimeError("team initialization failed"),
    ), pytest.raises(RuntimeError, match="team initialization failed"):
        ProjectExecuteView.as_view()(
            make_request(),
            project_id=project.id,
        )

    project.refresh_from_db()
    assert project.latest_execution_round_id == str(old_round.id)
    assert not ExecutionRound.objects.filter(
        project=project,
        status="pending",
    ).exists()
    assert ExecutionRound.objects.filter(project=project).count() == 1

    celery_task = mock.Mock()
    celery_task.id = "celery-init-retry"
    with mock.patch("redis.from_url") as redis_from_url, mock.patch(
        _APPLY_ASYNC,
        return_value=celery_task,
    ):
        redis_from_url.return_value.ping.return_value = True
        response = ProjectExecuteView.as_view()(
            make_request(),
            project_id=project.id,
        )

    assert response.status_code == 202
    assert response.data["round_number"] == 2
    assert ExecutionRound.objects.filter(project=project).count() == 2


@pytest.mark.django_db(transaction=True)
def test_scheduled_round_pins_new_round_before_enqueue():
    """A schedule firing on a delivered project must pin the fresh round."""
    tenant = _make_tenant("schedule-pointer")
    user = get_user_model().objects.create(username="schedule-pointer")
    project = Project.objects.create(
        tenant=tenant,
        name="scheduled-delivered",
        phase=Project.Phase.DELIVERY,
        status=Project.Status.COMPLETED,
    )
    old_round = ExecutionRound.objects.create(
        tenant=tenant,
        project=project,
        round_number=1,
        status="completed",
        user_acceptance="accepted",
    )
    project.latest_execution_round_id = str(old_round.id)
    project.save(update_fields=["latest_execution_round_id"])
    ScheduledRound.objects.create(
        tenant=tenant,
        project=project,
        name="continuation",
        requirement_template="继续定期完善",
        interval_minutes=60,
        enabled=True,
        next_run_at=timezone.now() - timedelta(minutes=1),
    )

    pointer_seen_at_enqueue = []
    atomic_state_seen_at_enqueue = []

    def record_enqueue(*, args):
        project.refresh_from_db()
        pointer_seen_at_enqueue.append(project.latest_execution_round_id)
        atomic_state_seen_at_enqueue.append(connection.in_atomic_block)

    with mock.patch(_APPLY_ASYNC, side_effect=record_enqueue):
        stats = dispatch_scheduled_rounds()

    new_round = ExecutionRound.objects.get(project=project, round_number=2)
    assert stats["fired"] == 1
    assert pointer_seen_at_enqueue == [str(new_round.id)]
    assert atomic_state_seen_at_enqueue == [False]

    project.refresh_from_db()
    assert project.latest_execution_round_id == str(new_round.id)
    lifecycle = _lifecycle(tenant, user, project)
    assert lifecycle.status_code == 200
    assert lifecycle.data["stage"] == "execute"
    assert lifecycle.data["round"]["id"] == str(new_round.id)


@pytest.mark.django_db(transaction=True)
def test_scheduled_enqueue_failure_commits_a_terminal_failed_round():
    """A post-commit broker failure must not leave a blocking pending round."""
    tenant = _make_tenant("schedule-enqueue-failure")
    project = Project.objects.create(
        tenant=tenant,
        name="scheduled-enqueue-failure",
        phase=Project.Phase.DELIVERY,
        status=Project.Status.COMPLETED,
    )
    old_round = ExecutionRound.objects.create(
        tenant=tenant,
        project=project,
        round_number=1,
        status="completed",
        user_acceptance="accepted",
    )
    project.latest_execution_round_id = str(old_round.id)
    project.save(update_fields=["latest_execution_round_id"])
    schedule = ScheduledRound.objects.create(
        tenant=tenant,
        project=project,
        name="failing-continuation",
        requirement_template="继续定期完善",
        interval_minutes=60,
        enabled=True,
        next_run_at=timezone.now() - timedelta(minutes=1),
    )

    with mock.patch(
        _APPLY_ASYNC,
        side_effect=RuntimeError("broker unavailable"),
    ):
        stats = dispatch_scheduled_rounds()

    failed_round = ExecutionRound.objects.filter(
        project=project,
        round_number=2,
    ).first()
    assert failed_round is not None
    assert failed_round.status == "failed"
    assert failed_round.completed_at is not None
    assert failed_round.error_message == (
        "Scheduled execution enqueue failed: RuntimeError: broker unavailable"
    )
    assert stats["fired"] == 1
    assert stats["errors"] == 1

    project.refresh_from_db()
    schedule.refresh_from_db()
    assert project.latest_execution_round_id == str(failed_round.id)
    assert schedule.last_round_id == str(failed_round.id)
