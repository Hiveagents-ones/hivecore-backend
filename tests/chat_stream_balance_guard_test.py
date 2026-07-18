"""Tests for ConversationViewSet.chat_stream balance precheck.

Validates that ``chat_stream`` rejects unbound conversations
(``project IS NULL``) when the tenant has no available balance,
because the downstream ``chat_stream_task`` would auto-create a
Project — which is the action that costs credits.

Bound conversations (``project_id != NULL``) are NOT precheck-gated:
chatting against an existing project is free; only ``execute`` spends.

Uses ``APIRequestFactory`` + manual ``request.tenant`` injection
(mirroring P1-T4 ``business_error_balance_test`` and P2-T1
``quota_endpoint_test``) because:
1. ``Conversation`` has no direct ``tenant`` FK — tenant comes via
   ``project``, so a NULL-project conversation has no path for the
   middleware to recover the tenant from URL routing alone.
2. ``APIClient.force_authenticate`` does not run ``TenantMiddleware``,
   so ``request.tenant`` would always be ``None`` and the guard
   would silently no-op under test.
"""
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIRequestFactory, force_authenticate

from api.models import Conversation, Project
from api.views import ConversationViewSet
from core._exceptions import BusinessError
from tenants.models import Tenant, TenantUser


@pytest.fixture
def insufficient_user(db):
    User = get_user_model()
    u = User.objects.create(username="cu-insuf", password="x")
    t = Tenant.objects.create(
        name="ct-insuf",
        slug="ct-insuf",
        credits_balance=-21,
        wallet_balance=Decimal("-0.38"),
        overdraft_limit=Decimal("0"),
    )
    TenantUser.objects.create(tenant=t, user=u, role="owner")
    return u, t


@pytest.fixture
def sufficient_user(db):
    User = get_user_model()
    u = User.objects.create(username="cu-suff", password="x")
    t = Tenant.objects.create(
        name="ct-suff",
        slug="ct-suff",
        credits_balance=100,
        wallet_balance=Decimal("10"),
        overdraft_limit=Decimal("0"),
    )
    TenantUser.objects.create(tenant=t, user=u, role="owner")
    return u, t


def _invoke_chat_stream(user, tenant, conversation, content="hi"):
    """Invoke ``ConversationViewSet.chat_stream`` directly on a built-up viewset.

    We call the action method on a manually-instantiated viewset (rather than
    going through ``as_view()``) so that ``BusinessError`` propagates as a
    real exception. This lets each test assert on ``code`` and ``params``
    without depending on the project's custom DRF exception handler being
    wired into the test settings (``settings_test.py`` resets
    ``REST_FRAMEWORK = {}`` and so falls back to the default handler).

    ``request.tenant`` is set manually because ``TenantMiddleware`` does not
    run under ``APIRequestFactory``.
    """
    factory = APIRequestFactory()
    raw_request = factory.post(
        f"/api/v1/conversations/{conversation.id}/chat-stream/",
        {"content": content},
        format="json",
    )
    force_authenticate(raw_request, user=user)
    raw_request.tenant = tenant

    from rest_framework.parsers import JSONParser
    from rest_framework.request import Request
    drf_request = Request(raw_request, parsers=[JSONParser()])
    drf_request.user = user
    drf_request.tenant = tenant

    viewset = ConversationViewSet()
    viewset.kwargs = {"pk": conversation.id}
    viewset.action = "chat_stream"
    viewset.action_map = {"post": "chat_stream"}
    viewset.format_kwarg = None
    viewset.request = drf_request
    return viewset.chat_stream(drf_request, pk=conversation.id)


def test_unbound_conversation_blocked_when_insufficient(insufficient_user):
    u, t = insufficient_user
    conv = Conversation.objects.create(
        created_by=u,
        title="c-unbound",
        project=None,
    )
    with patch("api.tasks.chat_tasks.chat_stream_task.delay") as mock_delay:
        with pytest.raises(BusinessError) as exc_info:
            _invoke_chat_stream(u, t, conv)

    err = exc_info.value
    assert err.code == 4050003
    # Real balance value, not a hard-coded "0".
    assert err.params == {"balance": "-21"}
    mock_delay.assert_not_called()


def test_unbound_conversation_allowed_when_sufficient(sufficient_user):
    u, t = sufficient_user
    conv = Conversation.objects.create(
        created_by=u,
        title="c-unbound",
        project=None,
    )
    with patch("api.tasks.chat_tasks.chat_stream_task.delay") as mock_delay:
        resp = _invoke_chat_stream(u, t, conv)

    assert resp.status_code == 200
    mock_delay.assert_called_once()


def test_response_returns_project_id_and_creates_project(sufficient_user):
    """chat_stream creates the project synchronously and returns its id.

    This lets the frontend navigate immediately without waiting on the Celery
    task or a realtime event. The project must be created AFTER the balance
    precheck (unbound + sufficient here), so credit checks still fire.
    """
    u, t = sufficient_user
    conv = Conversation.objects.create(created_by=u, title="c-unbound", project=None)
    assert Project.objects.filter(main_conversation=conv).count() == 0

    with patch("api.tasks.chat_tasks.chat_stream_task.delay"):
        resp = _invoke_chat_stream(u, t, conv)

    assert resp.status_code == 200
    assert resp.data["project_id"] is not None
    conv.refresh_from_db()
    assert conv.project_id == resp.data["project_id"]
    assert Project.objects.filter(main_conversation=conv).count() == 1


def test_bound_conversation_returns_existing_project_id(insufficient_user):
    """A bound conversation returns its existing project id, creating nothing new."""
    u, t = insufficient_user
    p = Project.objects.create(tenant=t, name="p-bound", status="draft")
    conv = Conversation.objects.create(created_by=u, title="c-bound", project=p)

    with patch("api.tasks.chat_tasks.chat_stream_task.delay"):
        resp = _invoke_chat_stream(u, t, conv)

    assert resp.status_code == 200
    assert resp.data["project_id"] == p.id
    assert Project.objects.filter(tenant=t).count() == 1


def test_bound_conversation_not_checked(insufficient_user):
    """A conversation already bound to a project skips the precheck.

    Rationale: chatting in an existing project is free; only ``execute``
    spends credits. No new Project is auto-created for bound conversations.
    """
    u, t = insufficient_user
    p = Project.objects.create(tenant=t, name="p-bound", status="draft")
    conv = Conversation.objects.create(
        created_by=u,
        title="c-bound",
        project=p,
    )
    with patch("api.tasks.chat_tasks.chat_stream_task.delay") as mock_delay:
        resp = _invoke_chat_stream(u, t, conv)

    assert resp.status_code == 200
    mock_delay.assert_called_once()
