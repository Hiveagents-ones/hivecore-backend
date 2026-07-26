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
from execution.models import ExecutionRound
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
    view, drf_request = _viewset_for(er, _t)

    resp = view.cancel(drf_request, pk=str(er.id))
    assert resp.status_code == 200
    er.refresh_from_db()
    assert er.status == "cancelled"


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
    ExecutionRound.objects.filter(id=er.id).update(
        updated_at=old,
        ecs_context={"container_group_id": "eci-x"},
    )

    result = check_stale_executions()

    er.refresh_from_db()
    assert er.status == "waiting_user"
    assert result["gate_timed_out"] == 0


@pytest.mark.django_db
def test_sweep_bills_dwell_time_between_passes():
    """Second sweep charges the dwell since the first sweep's checkpoint."""
    from datetime import timedelta
    from django.utils import timezone
    from tenants.models import Tenant
    from orchestration.tasks import check_stale_executions

    t, _p, er = _make_round("ug-sweep-bill", status="waiting_user")
    Tenant.objects.filter(id=t.id).update(credits_balance=10_000)
    # Simulate a checkpoint written by a sweep half an hour ago.
    past = (timezone.now() - timedelta(minutes=30)).isoformat()
    ExecutionRound.objects.filter(id=er.id).update(
        ecs_context={
            "container_group_id": "eci-x",
            "container_billing": {"billed_until": past},
        },
    )

    check_stale_executions()

    t.refresh_from_db()
    # 30 min @ ¥2/h = ¥1 = 10 credits (1 CNY == 10 credits).
    assert t.credits_balance < 10_000
    assert t.credits_balance >= 10_000 - 15
    er.refresh_from_db()
    assert er.status == "waiting_user"
    from django.utils.dateparse import parse_datetime
    new_cp = parse_datetime(
        er.ecs_context["container_billing"]["billed_until"])
    assert new_cp > parse_datetime(past)


@pytest.mark.django_db
def test_sweep_bills_running_rounds_with_same_logic():
    """Running rounds are billed identically — one dwell logic for both."""
    from datetime import timedelta
    from django.utils import timezone
    from tenants.models import Tenant
    from orchestration.tasks import check_stale_executions

    t, _p, er = _make_round("ug-sweep-run", status="running")
    Tenant.objects.filter(id=t.id).update(credits_balance=10_000)
    past = (timezone.now() - timedelta(minutes=30)).isoformat()
    marker = timezone.now() - timedelta(minutes=7)
    ExecutionRound.objects.filter(id=er.id).update(
        started_at=timezone.now(),  # keep clear of the 10-min stale sweep
        updated_at=marker,
        ecs_context={
            "container_group_id": "eci-x",
            "container_billing": {"billed_until": past},
        },
    )

    check_stale_executions()

    t.refresh_from_db()
    assert t.credits_balance < 10_000
    er.refresh_from_db()
    # Still running — overdraft termination never applies to running rounds.
    assert er.status == "running"
    # Billing checkpoint writes must NOT refresh updated_at (stale-round
    # recovery in execution.tasks depends on it going stale).
    assert abs((er.updated_at - marker).total_seconds()) < 2


@pytest.mark.django_db
def test_sweep_skips_rounds_without_container():
    """Queued/containerless rounds cost nothing and are never billed."""
    from tenants.models import Tenant
    from orchestration.tasks import check_stale_executions

    t, _p, er = _make_round("ug-sweep-noeci", status="waiting_user")
    Tenant.objects.filter(id=t.id).update(credits_balance=100)

    check_stale_executions()

    t.refresh_from_db()
    assert t.credits_balance == 100
    er.refresh_from_db()
    assert not (er.ecs_context or {}).get("container_billing")


@pytest.mark.django_db
def test_sweep_overdraft_end_to_end_two_sweeps():
    """Sweep 1 requests rescue; sweep 2 fails once the key has landed."""
    from datetime import timedelta
    from django.utils import timezone
    from tenants.models import Tenant
    from orchestration.tasks import check_stale_executions

    t, _p, er = _make_round("ug-sweep-od", status="waiting_user")
    # Balance so low the dwell charge pushes it negative.
    Tenant.objects.filter(id=t.id).update(credits_balance=1)
    past = (timezone.now() - timedelta(hours=2)).isoformat()
    ExecutionRound.objects.filter(id=er.id).update(
        ecs_context={
            "container_group_id": "eci-x",
            "container_billing": {"billed_until": past},
        },
    )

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
def test_sweep_first_pass_anchors_checkpoint_without_charge():
    """First pass after the container appears only anchors billing."""
    from tenants.models import Tenant
    from orchestration.tasks import check_stale_executions

    t, _p, er = _make_round("ug-sweep-anchor", status="waiting_user")
    Tenant.objects.filter(id=t.id).update(credits_balance=100)
    ExecutionRound.objects.filter(id=er.id).update(
        ecs_context={"container_group_id": "eci-x"},
    )

    check_stale_executions()

    t.refresh_from_db()
    assert t.credits_balance == 100
    er.refresh_from_db()
    assert er.ecs_context["container_billing"]["billed_until"]
    assert er.status == "waiting_user"



# ---------------------------------------------------------------------------
# Container-side MCP server wait loop
# ---------------------------------------------------------------------------

_AGENT_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "deploy", "agent"),
)
if _AGENT_DIR not in sys.path:
    sys.path.insert(0, _AGENT_DIR)

from user_gate.server import (  # noqa: E402
    _normalize_answer,
    _pick_active_task_id,
    _resolve_confirmation,
)


class _FakeResp:
    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data

    def raise_for_status(self):
        return None


class _FakeClient:
    """Async httpx-like stub over a single-task board.

    Args:
        inject_reply_at_poll: 1-based poll number at which the user's reply
            first appears in the board metadata; ``None`` means never (the
            timeout path).
        reply: The reply value the board surfaces once it appears.
    """

    def __init__(self, *, inject_reply_at_poll=None, reply="yes"):
        self.status = "in_progress"
        self.metadata: dict = {}
        self.request_id = None
        self.blocked = False
        self.poll_count = 0
        self.inject_reply_at_poll = inject_reply_at_poll
        self.reply = reply
        self.patches: list = []

    async def get(self, url):
        meta = dict(self.metadata)
        if self.blocked:
            self.poll_count += 1
            if (
                self.inject_reply_at_poll is not None
                and self.poll_count >= self.inject_reply_at_poll
                and self.request_id
            ):
                meta["user_gate_reply"] = self.reply
                meta["user_gate_request_id"] = self.request_id
        board = {
            "current_task_id": None if self.blocked else "t1",
            "tasks": [{"task_id": "t1", "status": self.status, "metadata": meta}],
        }
        return _FakeResp(board)

    async def patch(self, url, json=None):
        body = json or {}
        self.patches.append(body)
        if body.get("status"):
            self.status = body["status"]
            if body["status"] == "blocked":
                self.blocked = True
        if body.get("metadata"):
            self.metadata.update(body["metadata"])
            rid = body["metadata"].get("user_gate_request_id")
            if rid:
                self.request_id = rid
        return _FakeResp({})


async def _no_sleep(_seconds):
    return None


def test_pick_active_task_id_prefers_current():
    assert _pick_active_task_id(
        {"current_task_id": "abc", "tasks": []}
    ) == "abc"
    assert _pick_active_task_id({
        "current_task_id": None,
        "tasks": [{"task_id": "z", "status": "in_progress", "metadata": {}}],
    }) == "z"
    assert _pick_active_task_id({"current_task_id": None, "tasks": []}) == ""


def test_normalize_answer():
    assert _normalize_answer(True) == "yes"
    assert _normalize_answer(False) == "no"
    assert _normalize_answer("Yes") == "yes"
    assert _normalize_answer("拒绝") == "no"
    assert _normalize_answer("maybe later") == "maybe later"


def test_resolve_confirmation_immediate_reply():
    client = _FakeClient(inject_reply_at_poll=1, reply="yes")
    out = asyncio.run(_resolve_confirmation(
        "delete table?",
        client=client, base_url="http://x", agent_id="backend",
        poll_interval=0.0, timeout_seconds=1800.0,
        now=lambda: 0.0, sleep=_no_sleep,
    ))
    assert out == "yes"
    # First PATCH blocked the task with the question.
    assert client.patches[0]["status"] == "blocked"
    assert "user_gate_question" in client.patches[0]["metadata"]
    # Last PATCH restored it to in_progress.
    assert client.patches[-1]["status"] == "in_progress"


def test_resolve_confirmation_reply_after_polling():
    client = _FakeClient(inject_reply_at_poll=3, reply="no")
    out = asyncio.run(_resolve_confirmation(
        "proceed?",
        client=client, base_url="http://x", agent_id="backend",
        poll_interval=0.0, timeout_seconds=1800.0,
        now=lambda: 0.0, sleep=_no_sleep,
    ))
    assert out == "no"
    assert client.poll_count >= 3


def test_resolve_confirmation_timeout():
    client = _FakeClient(inject_reply_at_poll=None)

    clock = {"t": 0.0}

    def _now():
        v = clock["t"]
        clock["t"] += 1.0
        return v

    out = asyncio.run(_resolve_confirmation(
        "proceed?",
        client=client, base_url="http://x", agent_id="backend",
        poll_interval=0.0, timeout_seconds=5.0,
        now=_now, sleep=_no_sleep,
    ))
    assert out.startswith("timeout:")
    # Timed out path still restores the task to in_progress.
    assert client.patches[-1]["status"] == "in_progress"


def test_resolve_confirmation_no_active_task():
    class _EmptyClient(_FakeClient):
        async def get(self, url):
            return _FakeResp({"current_task_id": None, "tasks": []})

    client = _EmptyClient()
    out = asyncio.run(_resolve_confirmation(
        "proceed?",
        client=client, base_url="http://x",
        now=lambda: 0.0, sleep=_no_sleep,
    ))
    assert out.startswith("error:")


# ---------------------------------------------------------------------------
# Gate hydration + project snapshot sync (browser-test gap fixes)
# ---------------------------------------------------------------------------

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
    Tenant.objects.filter(id=t.id).update(credits_balance=1)
    past = (timezone.now() - timedelta(hours=2)).isoformat()
    ExecutionRound.objects.filter(id=er.id).update(
        ecs_context={
            "container_group_id": "eci-x",
            "container_billing": {"billed_until": past},
        },
    )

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
            "container_group_id": "eci-x",
            "container_billing": {"billed_until": now.isoformat()},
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
            "container_group_id": "eci-x",
            "container_billing": {"billed_until": now.isoformat()},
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
            "container_group_id": "eci-x",
            "container_billing": {"billed_until": now.isoformat()},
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
