# -*- coding: utf-8 -*-
"""Tests for the P3 user-gate (human-in-the-loop confirmation) channel.

Covers three layers:
- The ``user_gate_reply`` viewset action + ``MarkWaitingUserView`` internal
  endpoint + cancel-whitelist transitions on ExecutionRound.
- The ``check_stale_executions`` waiting_user timeout sweep.
- The container-side user_gate MCP server's pure wait loop
  (``_resolve_confirmation``) driven by a fake async HTTP client + clock.
"""
from __future__ import annotations

import asyncio
import os
import sys
from unittest import mock

import pytest
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory


def _json_request(raw):
    """Wrap a factory request in a DRF Request that can parse JSON bodies."""
    return Request(raw, parsers=[JSONParser()])

from core._exceptions import BusinessError
from execution.models import ExecutionProgress, ExecutionRound
from execution.views import ExecutionRoundViewSet, MarkWaitingUserView


# ---------------------------------------------------------------------------
# Factories
# ---------------------------------------------------------------------------

def _make_round(slug, status="running"):
    """Create a tenant + project + round in the given status."""
    from tenants.models import Tenant
    from api.models import Project

    t = Tenant.objects.create(name="t", slug=slug)
    p = Project.objects.create(name="p", tenant=t)
    er = ExecutionRound.objects.create(
        tenant=t, project=p, round_number=1,
        requirement_text="r", status=status,
    )
    return t, p, er


def _viewset_for(er, tenant):
    """Build an ExecutionRoundViewSet bound to a DRF request for ``er``."""
    from django.contrib.auth import get_user_model

    User = get_user_model()
    u = User.objects.create(username=f"u-{er.id}", password="x")

    factory = APIRequestFactory()
    raw = factory.post(f"/api/v1/execution/rounds/{er.id}/x/", {}, format="json")
    raw.user = u
    raw.tenant = tenant

    drf_request = _json_request(raw)
    drf_request.user = u
    drf_request.tenant = tenant

    view = ExecutionRoundViewSet()
    view.request = drf_request
    view.kwargs = {"pk": str(er.id)}
    view.format_kwarg = None
    return view, drf_request


# ---------------------------------------------------------------------------
# user_gate_reply action
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_user_gate_reply_publishes_and_resumes():
    _t, _p, er = _make_round("ug-reply", status="waiting_user")
    er.mark_waiting_user(gate={
        "question": "允许发布吗？",
        "agent_id": "orchestrator",
        "task_id": "round-preflight",
        "request_id": "req-1",
    })
    view, _req = _viewset_for(er, _t)

    factory = APIRequestFactory()
    raw = factory.post(
        f"/api/v1/execution/rounds/{er.id}/user-gate-reply/",
        {"answer": "yes", "request_id": "req-1",
         "agent_id": "backend", "task_id": "t1"},
        format="json",
    )
    drf_request = _json_request(raw)
    drf_request.user = view.request.user
    drf_request.tenant = _t
    view.request = drf_request

    with mock.patch("observability.pubsub.publish_event") as pub:
        resp = view.user_gate_reply(drf_request, pk=str(er.id))

    assert resp.status_code == 200
    assert resp.data["answer"] == "yes"
    assert resp.data["request_id"] == "req-1"
    # Event published to the round's execution channel.
    assert pub.call_count == 1
    kwargs = pub.call_args.kwargs
    assert kwargs["event_type"] == "user_gate_reply"
    assert kwargs["data"]["answer"] == "yes"
    assert kwargs["data"]["request_id"] == "req-1"
    assert kwargs["execution_round_id"] == str(er.id)
    # Round resumed to running.
    er.refresh_from_db()
    assert er.status == "running"


@pytest.mark.django_db
def test_user_gate_reply_rejects_non_waiting_round():
    _t, _p, er = _make_round("ug-reply-bad", status="running")
    view, _req = _viewset_for(er, _t)

    factory = APIRequestFactory()
    raw = factory.post(
        f"/api/v1/execution/rounds/{er.id}/user-gate-reply/",
        {"answer": "yes"}, format="json",
    )
    drf_request = _json_request(raw)
    drf_request.user = view.request.user
    drf_request.tenant = _t
    view.request = drf_request

    with pytest.raises(BusinessError):
        view.user_gate_reply(drf_request, pk=str(er.id))
    er.refresh_from_db()
    assert er.status == "running"


@pytest.mark.django_db
def test_user_gate_reply_requires_answer():
    _t, _p, er = _make_round("ug-reply-noans", status="waiting_user")
    view, _req = _viewset_for(er, _t)

    factory = APIRequestFactory()
    raw = factory.post(
        f"/api/v1/execution/rounds/{er.id}/user-gate-reply/",
        {}, format="json",
    )
    drf_request = _json_request(raw)
    drf_request.user = view.request.user
    drf_request.tenant = _t
    view.request = drf_request

    with pytest.raises(BusinessError):
        view.user_gate_reply(drf_request, pk=str(er.id))


# ---------------------------------------------------------------------------
# cancel whitelist
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_cancel_allows_waiting_user():
    _t, _p, er = _make_round("ug-cancel", status="waiting_user")
    progress = ExecutionProgress.objects.create(
        execution_round=er,
        current_phase="ecs_started",
        current_agent="frontend",
        current_task="task-2",
    )
    view, drf_request = _viewset_for(er, _t)

    with mock.patch(
        "execution.tasks._publish_progress",
    ) as publish_progress, mock.patch(
        "execution.tasks._publish_status_change",
    ) as publish_status:
        resp = view.cancel(drf_request, pk=str(er.id))
    assert resp.status_code == 200
    er.refresh_from_db()
    progress.refresh_from_db()
    assert er.status == "cancelled"
    assert er.execution_phase == "cancelled"
    assert progress.current_phase == "cancelled"
    assert progress.current_agent == ""
    assert progress.current_task == ""
    assert progress.last_event == "execution_cancelled"
    publish_progress.assert_called_once()
    publish_status.assert_called_once()


# ---------------------------------------------------------------------------
# mark-waiting-user internal endpoint
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_mark_waiting_user_running_to_waiting():
    _t, _p, er = _make_round("ug-mark", status="running")

    factory = APIRequestFactory()
    raw = factory.post(
        f"/api/v1/execution/rounds/{er.id}/mark-waiting-user/",
        {"agent_id": "backend", "task_id": "t1", "request_id": "req-9"},
        format="json",
    )
    drf_request = _json_request(raw)

    resp = MarkWaitingUserView().post(drf_request, pk=str(er.id))
    assert resp.status_code == 200
    assert resp.data["status"] == "waiting_user"
    er.refresh_from_db()
    assert er.status == "waiting_user"


@pytest.mark.django_db
def test_mark_waiting_user_idempotent():
    _t, _p, er = _make_round("ug-mark-idem", status="waiting_user")

    factory = APIRequestFactory()
    raw = factory.post(
        f"/api/v1/execution/rounds/{er.id}/mark-waiting-user/", {},
        format="json",
    )
    drf_request = _json_request(raw)
    resp = MarkWaitingUserView().post(drf_request, pk=str(er.id))
    assert resp.data.get("note") == "already_waiting"


@pytest.mark.django_db
def test_mark_waiting_same_request_preserves_active_gate():
    _t, _p, er = _make_round("ug-mark-same")
    factory = APIRequestFactory()
    payload = {
        "question": "允许发布吗？", "agent_id": "orchestrator",
        "task_id": "round-preflight", "request_id": "req-old",
    }
    first = MarkWaitingUserView().post(
        _json_request(factory.post("/internal", payload, format="json")),
        pk=str(er.id),
    )
    assert first.status_code == 200
    er.refresh_from_db()
    requested_at = er.ecs_context["user_gate"]["requested_at"]

    second = MarkWaitingUserView().post(
        _json_request(factory.post("/internal", payload, format="json")),
        pk=str(er.id),
    )
    assert second.status_code == 200
    er.refresh_from_db()
    assert er.ecs_context["user_gate"]["request_id"] == "req-old"
    assert er.ecs_context["user_gate"]["requested_at"] == requested_at


@pytest.mark.django_db
def test_mark_waiting_same_runtime_request_without_digest_is_idempotent():
    _t, _p, er = _make_round("ug-mark-runtime-idempotent")
    factory = APIRequestFactory()
    payload = {
        "question": "继续执行吗？", "agent_id": "agent-a",
        "task_id": "task-a", "request_id": "runtime-same",
    }
    first = MarkWaitingUserView().post(
        _json_request(factory.post("/internal", payload, format="json")),
        pk=str(er.id),
    )
    second = MarkWaitingUserView().post(
        _json_request(factory.post("/internal", payload, format="json")),
        pk=str(er.id),
    )
    assert first.status_code == second.status_code == 200
    assert second.data["note"] == "idempotent"


@pytest.mark.django_db
def test_mark_waiting_rejects_second_active_request_without_overwrite():
    _t, _p, er = _make_round("ug-mark-conflict")
    factory = APIRequestFactory()
    old = {
        "question": "允许发布吗？", "agent_id": "orchestrator",
        "task_id": "round-preflight", "request_id": "req-old",
    }
    new = {**old, "request_id": "req-new"}
    MarkWaitingUserView().post(
        _json_request(factory.post("/internal", old, format="json")),
        pk=str(er.id),
    )
    response = MarkWaitingUserView().post(
        _json_request(factory.post("/internal", new, format="json")),
        pk=str(er.id),
    )
    assert response.status_code == 409
    er.refresh_from_db()
    assert er.ecs_context["user_gate"]["request_id"] == "req-old"


@pytest.mark.django_db
def test_mark_waiting_rejects_same_request_with_different_digest():
    _t, _p, er = _make_round("ug-mark-same-request-conflict")
    factory = APIRequestFactory()
    original = {
        "question": "允许发布吗？", "agent_id": "orchestrator",
        "task_id": "round-preflight", "request_id": "req-same",
        "scope": "round_preflight", "question_digest": "digest-old",
    }
    altered = {**original, "question_digest": "digest-new"}
    MarkWaitingUserView().post(
        _json_request(factory.post("/internal", original, format="json")),
        pk=str(er.id),
    )
    response = MarkWaitingUserView().post(
        _json_request(factory.post("/internal", altered, format="json")),
        pk=str(er.id),
    )
    assert response.status_code == 409
    er.refresh_from_db()
    assert er.ecs_context["user_gate"]["question_digest"] == "digest-old"


@pytest.mark.django_db
def test_mark_waiting_replaces_stale_round_preflight_with_new_identity():
    _t, _p, er = _make_round("ug-mark-preflight-replace")
    factory = APIRequestFactory()
    original = {
        "question": "允许发布旧文案吗？",
        "agent_id": "orchestrator",
        "task_id": "round-preflight",
        "request_id": "req-old",
        "scope": "round_preflight",
        "question_digest": "digest-old",
    }
    replacement = {
        **original,
        "question": "允许发布新文案吗？",
        "request_id": "req-new",
        "question_digest": "digest-new",
    }
    MarkWaitingUserView().post(
        _json_request(factory.post("/internal", original, format="json")),
        pk=str(er.id),
    )

    response = MarkWaitingUserView().post(
        _json_request(factory.post("/internal", replacement, format="json")),
        pk=str(er.id),
    )

    assert response.status_code == 200
    assert response.data["gate"]["request_id"] == "req-new"
    er.refresh_from_db()
    assert er.status == "waiting_user"
    assert er.ecs_context["user_gate"]["request_id"] == "req-new"
    assert er.ecs_context["user_gate"]["question_digest"] == "digest-new"


@pytest.mark.django_db
def test_mark_waiting_reuses_matching_answered_history_without_second_gate():
    """A POST racing a committed yes must not reopen the same gate."""
    _t, _p, er = _make_round("ug-mark-history-race")
    original = {
        "question": "允许发布吗？",
        "agent_id": "orchestrator",
        "task_id": "round-preflight",
        "request_id": "req-original",
        "scope": "round_preflight",
        "question_digest": "digest-same",
    }
    er.mark_waiting_user(gate=original)
    er.record_user_gate_reply("yes")
    er.resume_from_waiting()

    factory = APIRequestFactory()
    response = MarkWaitingUserView().post(
        _json_request(factory.post(
            "/internal",
            {**original, "request_id": "req-racing"},
            format="json",
        )),
        pk=str(er.id),
    )

    assert response.status_code == 200
    assert response.data["note"] == "already_answered"
    assert response.data["gate"]["request_id"] == "req-original"
    assert response.data["gate"]["state"] == "approved"
    er.refresh_from_db()
    assert er.status == "running"
    assert "user_gate" not in er.ecs_context
    assert len(er.ecs_context["user_gate_history"]) == 1


@pytest.mark.django_db
def test_mark_waiting_does_not_merge_distinct_runtime_requests_by_digest():
    """Runtime agents may independently ask the same wording."""
    _t, _p, er = _make_round("ug-mark-runtime-history")
    original = {
        "question": "允许继续吗？",
        "agent_id": "agent-a",
        "task_id": "task-a",
        "request_id": "runtime-a",
        "scope": "task_runtime",
        "question_digest": "digest-same-runtime",
    }
    er.mark_waiting_user(gate=original)
    er.record_user_gate_reply("yes")
    er.resume_from_waiting()

    factory = APIRequestFactory()
    response = MarkWaitingUserView().post(
        _json_request(factory.post(
            "/internal",
            {
                **original,
                "agent_id": "agent-b",
                "task_id": "task-b",
                "request_id": "runtime-b",
            },
            format="json",
        )),
        pk=str(er.id),
    )

    assert response.status_code == 200
    assert response.data["status"] == "waiting_user"
    assert response.data.get("note") != "already_answered"
    er.refresh_from_db()
    assert er.ecs_context["user_gate"]["request_id"] == "runtime-b"


@pytest.mark.django_db
def test_mark_waiting_reuses_answered_runtime_request_by_request_id():
    """An exact runtime retry remains idempotent after its reply commits."""
    _t, _p, er = _make_round("ug-mark-runtime-exact-retry")
    gate = {
        "question": "允许继续吗？",
        "agent_id": "agent-a",
        "task_id": "task-a",
        "request_id": "runtime-a",
        "scope": "task_runtime",
        "question_digest": "digest-runtime-a",
    }
    er.mark_waiting_user(gate=gate)
    er.record_user_gate_reply("yes")
    er.resume_from_waiting()

    factory = APIRequestFactory()
    response = MarkWaitingUserView().post(
        _json_request(factory.post("/internal", gate, format="json")),
        pk=str(er.id),
    )

    assert response.status_code == 200
    assert response.data["note"] == "already_answered"
    er.refresh_from_db()
    assert er.status == "running"
    assert "user_gate" not in er.ecs_context


@pytest.mark.django_db
def test_matching_round_preflight_no_records_evidence_without_resuming_workers():
    _t, _p, er = _make_round("ug-preflight-no", status="waiting_user")
    er.mark_waiting_user(gate={
        "question": "允许发布吗？", "agent_id": "orchestrator",
        "task_id": "round-preflight", "request_id": "req-no",
        "scope": "round_preflight",
    })
    view, _req = _viewset_for(er, _t)
    factory = APIRequestFactory()
    raw = factory.post("/reply", {"answer": "no", "request_id": "req-no"}, format="json")
    req = _json_request(raw)
    req.user = view.request.user
    req.tenant = _t
    view.request = req
    with mock.patch("observability.pubsub.publish_event") as publish:
        response = view.user_gate_reply(req, pk=str(er.id))
    assert response.status_code == 200
    publish.assert_called_once()
    er.refresh_from_db()
    assert er.status == "failed"
    assert er.ecs_context["user_gate_history"][0]["answer"] == "no"
    assert "user_gate" not in er.ecs_context


@pytest.mark.django_db
def test_user_gate_reply_requires_matching_request_without_side_effects():
    _t, _p, er = _make_round("ug-reply-stale", status="waiting_user")
    er.mark_waiting_user(gate={
        "question": "允许发布吗？", "agent_id": "orchestrator",
        "task_id": "round-preflight", "request_id": "req-old",
    })
    view, _req = _viewset_for(er, _t)
    factory = APIRequestFactory()

    for payload in ({"answer": "yes"}, {"answer": "yes", "request_id": "req-new"}):
        raw = factory.post("/reply", payload, format="json")
        req = _json_request(raw)
        req.user = view.request.user
        req.tenant = _t
        view.request = req
        with mock.patch("observability.pubsub.publish_event") as publish:
            response = view.user_gate_reply(req, pk=str(er.id))
        assert response.status_code == 409
        publish.assert_not_called()
        er.refresh_from_db()
        assert er.status == "waiting_user"


@pytest.mark.django_db
def test_matching_yes_reply_is_idempotent_and_records_one_history_entry():
    _t, _p, er = _make_round("ug-reply-idempotent", status="waiting_user")
    er.mark_waiting_user(gate={
        "question": "允许发布吗？", "agent_id": "orchestrator",
        "task_id": "round-preflight", "request_id": "req-one",
    })
    view, _req = _viewset_for(er, _t)
    factory = APIRequestFactory()
    payload = {"answer": "YES", "request_id": "req-one"}
    for _ in range(2):
        raw = factory.post("/reply", payload, format="json")
        req = _json_request(raw)
        req.user = view.request.user
        req.tenant = _t
        view.request = req
        with mock.patch("observability.pubsub.publish_event"):
            response = view.user_gate_reply(req, pk=str(er.id))
        assert response.status_code == 200
    er.refresh_from_db()
    history = er.ecs_context["user_gate_history"]
    assert len(history) == 1
    assert history[0]["answer"] == "yes"


@pytest.mark.django_db
def test_mark_waiting_user_ignores_terminal_round():
    _t, _p, er = _make_round("ug-mark-term", status="completed")

    factory = APIRequestFactory()
    raw = factory.post(
        f"/api/v1/execution/rounds/{er.id}/mark-waiting-user/", {},
        format="json",
    )
    drf_request = _json_request(raw)
    resp = MarkWaitingUserView().post(drf_request, pk=str(er.id))
    assert resp.data["status"] == "ignored"
    er.refresh_from_db()
    assert er.status == "completed"


# ---------------------------------------------------------------------------
# waiting_user timeout sweep
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_sweep_never_times_out_waiting_user_on_wall_clock():
    """No wall-clock threshold: a positive-balance tenant may wait forever."""
    from datetime import timedelta
    from django.utils import timezone
    from tenants.models import Tenant
    from orchestration.tasks import check_stale_executions

    t, _p, er = _make_round("ug-sweep-old", status="waiting_user")
    Tenant.objects.filter(id=t.id).update(credits_balance=10_000)
    old = timezone.now() - timedelta(hours=6)
    ExecutionRound.objects.filter(id=er.id).update(updated_at=old)

    result = check_stale_executions()

    er.refresh_from_db()
    assert er.status == "waiting_user"
    assert result["gate_timed_out"] == 0


@pytest.mark.django_db
def test_sweep_overdraft_end_to_end_two_sweeps():
    """Sweep 1 requests rescue; sweep 2 fails once the key has landed."""
    from datetime import timedelta
    from django.utils import timezone
    from tenants.models import Tenant
    from orchestration.tasks import check_stale_executions

    t, _p, er = _make_round("ug-sweep-od", status="waiting_user")
    Tenant.objects.filter(id=t.id).update(credits_balance=-5)

    with mock.patch("observability.pubsub.publish_event"):
        first = check_stale_executions()
    assert first["gate_timed_out"] == 0
    er.refresh_from_db()
    assert er.status == "waiting_user"

    # Container rescue lands the tarball key between sweeps.
    ctx = dict(er.ecs_context)
    ctx["continuation_s3_key"] = "deliveries/od/continuation/repos.tar.gz"
    ExecutionRound.objects.filter(id=er.id).update(ecs_context=ctx)

    second = check_stale_executions()
    assert second["gate_timed_out"] >= 1
    er.refresh_from_db()
    assert er.status == "failed"
    assert "余额已透支" in er.error_message
    assert "已保存" in er.error_message


@pytest.mark.django_db
def test_mark_waiting_user_persists_gate_and_serializer_exposes_it():
    _, _, er = _make_round("gate-hydrate")
    er.mark_waiting_user(gate={
        "question": "要采用方案 A 吗?",
        "agent_id": "builder-1",
        "task_id": "t-9",
        "request_id": "req-abc",
    })
    er.refresh_from_db()
    stored = er.ecs_context["user_gate"]
    assert stored["question"] == "要采用方案 A 吗?"
    assert stored["request_id"] == "req-abc"
    assert stored["requested_at"]

    from execution.serializers import ExecutionRoundDetailSerializer
    data = ExecutionRoundDetailSerializer(er).data
    assert data["user_gate"]["question"] == "要采用方案 A 吗?"


@pytest.mark.django_db
def test_resume_clears_gate_and_serializer_hides_it():
    _, _, er = _make_round("gate-clear")
    er.mark_waiting_user(gate={"question": "q", "request_id": "r"})
    er.resume_from_waiting()
    er.refresh_from_db()
    assert "user_gate" not in (er.ecs_context or {})

    from execution.serializers import ExecutionRoundDetailSerializer
    assert ExecutionRoundDetailSerializer(er).data["user_gate"] is None


@pytest.mark.django_db
def test_snapshot_sync_on_waiting_and_terminal():
    from api.models import Project
    _, _, er = _make_round("gate-snap")
    er.mark_waiting_user()
    snap = Project.objects.get(id=er.project_id).execution_snapshot
    assert snap["status"] == "waiting_user"
    assert snap["round_number"] == er.round_number

    er.resume_from_waiting()
    assert Project.objects.get(
        id=er.project_id).execution_snapshot["status"] == "running"

    er.complete(summary="ok")
    assert Project.objects.get(
        id=er.project_id).execution_snapshot["status"] == "completed"


@pytest.mark.django_db
def test_snapshot_sync_preserves_delivery_keys():
    from api.models import Project
    _, _, er = _make_round("gate-snap-merge")
    Project.objects.filter(id=er.project_id).update(
        execution_snapshot={"deployed_url": "https://x", "score": 0.97},
    )
    er.mark_waiting_user()
    snap = Project.objects.get(id=er.project_id).execution_snapshot
    assert snap["deployed_url"] == "https://x"
    assert snap["score"] == 0.97
    assert snap["status"] == "waiting_user"


# ---------------------------------------------------------------------------
# Overdraft two-phase rescue (lossless termination)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_overdraft_phase1_requests_rescue_without_failing():
    from datetime import timedelta
    from django.utils import timezone
    from tenants.models import Tenant
    from orchestration.tasks import check_stale_executions

    t, _p, er = _make_round("ug-od-p1", status="waiting_user")
    Tenant.objects.filter(id=t.id).update(credits_balance=-5)

    with mock.patch("observability.pubsub.publish_event") as pub:
        result = check_stale_executions()

    assert result["gate_timed_out"] == 0
    er.refresh_from_db()
    assert er.status == "waiting_user"
    assert er.ecs_context.get("overdraft_abort_at")
    abort_calls = [
        c for c in pub.call_args_list
        if c.kwargs.get("event_type") == "user_gate_abort"
    ]
    assert len(abort_calls) == 1


@pytest.mark.django_db
def test_overdraft_phase2_fails_after_rescue_key_lands():
    from datetime import timedelta
    from django.utils import timezone
    from tenants.models import Tenant
    from orchestration.tasks import check_stale_executions

    t, _p, er = _make_round("ug-od-p2", status="waiting_user")
    Tenant.objects.filter(id=t.id).update(credits_balance=-5)
    now = timezone.now()
    ExecutionRound.objects.filter(id=er.id).update(
        ecs_context={
            "overdraft_abort_at": (now - timedelta(minutes=6)).isoformat(),
            "continuation_s3_key": "deliveries/x/continuation/repos.tar.gz",
        },
    )

    result = check_stale_executions()

    assert result["gate_timed_out"] == 1
    er.refresh_from_db()
    assert er.status == "failed"
    assert "已保存" in er.error_message


@pytest.mark.django_db
def test_overdraft_phase2_waits_for_grace_window():
    from datetime import timedelta
    from django.utils import timezone
    from tenants.models import Tenant
    from orchestration.tasks import check_stale_executions

    t, _p, er = _make_round("ug-od-grace", status="waiting_user")
    Tenant.objects.filter(id=t.id).update(credits_balance=-5)
    now = timezone.now()
    ExecutionRound.objects.filter(id=er.id).update(
        ecs_context={
            "overdraft_abort_at": (now - timedelta(minutes=6)).isoformat(),
        },
    )

    result = check_stale_executions()

    assert result["gate_timed_out"] == 0
    er.refresh_from_db()
    assert er.status == "waiting_user"


@pytest.mark.django_db
def test_overdraft_phase2_fails_unrescued_after_grace():
    from datetime import timedelta
    from django.utils import timezone
    from tenants.models import Tenant
    from orchestration.tasks import check_stale_executions

    t, _p, er = _make_round("ug-od-expire", status="waiting_user")
    Tenant.objects.filter(id=t.id).update(credits_balance=-5)
    now = timezone.now()
    ExecutionRound.objects.filter(id=er.id).update(
        ecs_context={
            "overdraft_abort_at": (now - timedelta(minutes=20)).isoformat(),
        },
    )

    result = check_stale_executions()

    assert result["gate_timed_out"] == 1
    er.refresh_from_db()
    assert er.status == "failed"
    assert "上一个完成轮" in er.error_message


@pytest.mark.django_db
def test_save_continuation_view_merges_key():
    from execution.views import SaveContinuationKeyView

    _t, _p, er = _make_round("ug-savekey", status="waiting_user")
    ExecutionRound.objects.filter(id=er.id).update(
        ecs_context={"container_billing": {"billed_until": "x"}},
    )
    factory = APIRequestFactory()
    raw = factory.post(
        f"/api/v1/execution/rounds/{er.id}/save-continuation/",
        {"continuation_s3_key": "deliveries/y/continuation/repos.tar.gz"},
        format="json",
    )
    resp = SaveContinuationKeyView().post(_json_request(raw), pk=str(er.id))
    assert resp.status_code == 200
    er.refresh_from_db()
    assert er.ecs_context["continuation_s3_key"].endswith("repos.tar.gz")
    # Merge, not overwrite: the billing checkpoint must survive.
    assert er.ecs_context["container_billing"]["billed_until"] == "x"

    raw2 = factory.post(
        f"/api/v1/execution/rounds/{er.id}/save-continuation/", {},
        format="json",
    )
    resp2 = SaveContinuationKeyView().post(_json_request(raw2), pk=str(er.id))
    assert resp2.status_code == 400


@pytest.mark.django_db
def test_periodic_ecs_billing_covers_waiting_rounds():
    """One billing pipeline: bill_running_ecs_containers charges
    waiting_user rounds exactly like running ones (same checkpoint)."""
    from datetime import timedelta
    from django.utils import timezone
    from tenants.models import Tenant
    from orchestration.tasks import bill_running_ecs_containers

    t, _p, er = _make_round("ug-bill-wait", status="waiting_user")
    Tenant.objects.filter(id=t.id).update(credits_balance=10_000)
    started = timezone.now() - timedelta(minutes=30)
    ExecutionRound.objects.filter(id=er.id).update(
        started_at=started,
        ecs_context={"container_group_id": "eci-x",
                     "total_vcpu": 8.0, "total_memory_gb": 24.0},
    )

    bill_running_ecs_containers()

    t.refresh_from_db()
    assert t.credits_balance < 10_000
    er.refresh_from_db()
    assert er.ecs_last_billed_at is not None
    assert er.status == "waiting_user"


def test_beat_schedule_has_single_assignment_with_stale_sweep():
    """check-stale-executions must survive settings import.

    A second top-level ``CELERY_BEAT_SCHEDULE = {`` assignment silently
    overwrote the first, unscheduling the orphan sweep / stale recovery
    / P3 overdraft rescue in production for months. Static check on the
    settings source (settings_test does not define the setting).
    """
    from pathlib import Path

    settings_src = Path(__file__).resolve().parents[1] / "backend" / "settings.py"
    text = settings_src.read_text(encoding="utf-8")
    assignments = [
        ln for ln in text.splitlines()
        if ln.startswith("CELERY_BEAT_SCHEDULE = {")
    ]
    assert len(assignments) == 1, (
        f"expected exactly one CELERY_BEAT_SCHEDULE assignment, "
        f"found {len(assignments)} — a later one overwrites the earlier"
    )
    assert "'check-stale-executions'" in text
    assert "'dispatch-scheduled-rounds'" in text
