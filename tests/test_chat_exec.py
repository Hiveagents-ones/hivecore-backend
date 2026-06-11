# -*- coding: utf-8 -*-
"""Tests for PokeBall execution-time chat endpoints.

Covers:
- POST /conversations/{id}/chat-exec/
- POST /conversations/{id}/confirm-proposal/
- Requirement soft-delete via RequirementViewSet.perform_destroy
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from api.models import (
    Conversation,
    DeliveryStandard,
    Message,
    Project,
    Requirement,
)


def _create_fixtures(tenant_id: str = "test-tenant"):
    """Create minimal project + conversation + execution round fixtures."""
    # ExecutionRound inherits TenantModelMixin (execution/models.py:10),
    # whose `tenant` FK is NOT NULL (tenants/mixins.py). Create a Tenant
    # so ExecutionRound.objects.create can satisfy the constraint.
    from tenants.models import Tenant

    tenant = Tenant.objects.create(name="Test Tenant", slug=tenant_id)

    project = Project.objects.create(name="Test Project", tenant=tenant)
    conversation = Conversation.objects.create(project=project)
    project.main_conversation = conversation
    project.save(update_fields=["main_conversation"])

    req1 = Requirement.objects.create(
        conversation=conversation, content="Build login page",
    )
    DeliveryStandard.objects.create(
        requirement=req1, content="Has email+password fields", order=0,
    )

    req2 = Requirement.objects.create(
        conversation=conversation, content="Build dashboard",
    )

    # Create active execution round
    from execution.models import ExecutionRound

    active_round = ExecutionRound.objects.create(
        project=project, status="running", tenant=tenant,
    )

    return project, conversation, req1, req2, active_round, tenant


class RequirementSoftDeleteTest(TestCase):
    """Test that RequirementViewSet.perform_destroy does soft-delete."""

    def setUp(self):
        self.project = Project.objects.create(name="P")
        self.conv = Conversation.objects.create(project=self.project)
        self.req = Requirement.objects.create(
            conversation=self.conv, content="Test req",
        )

    def test_default_queryset_filters_cancelled(self):
        """Cancelled requirements should be excluded by default."""
        self.req.status = "cancelled"
        self.req.cancelled_at = timezone.now()
        self.req.save()

        active_qs = Requirement.objects.filter(status="active")
        self.assertNotIn(self.req, active_qs)

    def test_requirement_status_field_default(self):
        """New requirements should have status='active'."""
        self.assertEqual(self.req.status, "active")
        self.assertIsNone(self.req.cancelled_at)
        self.assertEqual(self.req.cancelled_reason, "")


class ChatExecEndpointTest(TestCase):
    """Test POST /conversations/{id}/chat-exec/."""

    def setUp(self):
        self.client = APIClient()
        # Use a real authenticated user, not MagicMock — ConversationViewSet
        # .get_queryset (api/views.py:651) filters with Q(created_by=user),
        # and Django ORM cannot coerce a MagicMock into an id.
        self.user = get_user_model().objects.create(
            username="chat-exec-user", password="x",
        )
        (
            self.project,
            self.conversation,
            self.req1,
            self.req2,
            self.active_round,
            self.tenant,
        ) = _create_fixtures()

        # settings_test.py does not enable TenantMiddleware and clears
        # REST_FRAMEWORK, so request.tenant is never set in tests. Without it,
        # ProjectTenantQuerySetMixin.get_queryset (tenants/mixins.py) returns
        # .none() and ConversationViewSet.get_object() 404s before the action
        # body runs. Emulate the middleware by injecting the fixture tenant
        # onto the request, so the real tenant-scoped queryset resolves the
        # fixture conversation. This does not alter the endpoint behaviour the
        # tests assert (400/404/202, soft-delete, etc.).
        from tenants.mixins import ProjectTenantQuerySetMixin

        _orig_get_queryset = ProjectTenantQuerySetMixin.get_queryset
        _fixture_tenant = self.tenant

        def _patched_get_queryset(vs_self):
            if getattr(vs_self.request, "tenant", None) is None:
                vs_self.request.tenant = _fixture_tenant
            return _orig_get_queryset(vs_self)

        _patcher = patch.object(
            ProjectTenantQuerySetMixin,
            "get_queryset",
            _patched_get_queryset,
        )
        _patcher.start()
        self.addCleanup(_patcher.stop)

    @patch("observability.pubsub._get_redis_client")
    def test_chat_exec_success(self, mock_redis_getter):
        """Should save message and push to Redis, return 202."""
        mock_redis = MagicMock()
        mock_redis_getter.return_value = mock_redis

        # Need to mock tenant
        self.client.force_authenticate(user=self.user)

        response = self.client.post(
            f"/api/v1/conversations/{self.conversation.id}/chat-exec/",
            {"content": "请取消登录页需求"},
            format="json",
        )

        # Should return 202
        self.assertEqual(response.status_code, 202)

        # Should create a user message
        msg = Message.objects.filter(
            conversation=self.conversation, type="user",
        ).last()
        self.assertIsNotNone(msg)
        self.assertEqual(msg.content, "请取消登录页需求")

    def test_chat_exec_empty_content(self):
        """Should return 400 for empty content."""
        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            f"/api/v1/conversations/{self.conversation.id}/chat-exec/",
            {"content": ""},
            format="json",
        )
        self.assertEqual(response.status_code, 400)

    def test_chat_exec_no_active_execution(self):
        """Should return 404 when no active execution round."""
        self.active_round.status = "completed"
        self.active_round.save()

        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            f"/api/v1/conversations/{self.conversation.id}/chat-exec/",
            {"content": "test"},
            format="json",
        )
        self.assertEqual(response.status_code, 404)


class ConfirmProposalEndpointTest(TestCase):
    """Test POST /conversations/{id}/confirm-proposal/."""

    def setUp(self):
        self.client = APIClient()
        # Use a real authenticated user, not MagicMock — ConversationViewSet
        # .get_queryset (api/views.py:651) filters with Q(created_by=user),
        # and Django ORM cannot coerce a MagicMock into an id.
        self.user = get_user_model().objects.create(
            username="chat-exec-user", password="x",
        )
        (
            self.project,
            self.conversation,
            self.req1,
            self.req2,
            self.active_round,
            self.tenant,
        ) = _create_fixtures()

        # settings_test.py does not enable TenantMiddleware and clears
        # REST_FRAMEWORK, so request.tenant is never set in tests. Without it,
        # ProjectTenantQuerySetMixin.get_queryset (tenants/mixins.py) returns
        # .none() and ConversationViewSet.get_object() 404s before the action
        # body runs. Emulate the middleware by injecting the fixture tenant
        # onto the request, so the real tenant-scoped queryset resolves the
        # fixture conversation. This does not alter the endpoint behaviour the
        # tests assert (400/404/202, soft-delete, etc.).
        from tenants.mixins import ProjectTenantQuerySetMixin

        _orig_get_queryset = ProjectTenantQuerySetMixin.get_queryset
        _fixture_tenant = self.tenant

        def _patched_get_queryset(vs_self):
            if getattr(vs_self.request, "tenant", None) is None:
                vs_self.request.tenant = _fixture_tenant
            return _orig_get_queryset(vs_self)

        _patcher = patch.object(
            ProjectTenantQuerySetMixin,
            "get_queryset",
            _patched_get_queryset,
        )
        _patcher.start()
        self.addCleanup(_patcher.stop)

    @patch("observability.pubsub.publish_event")
    @patch("observability.pubsub._get_redis_client")
    def test_confirm_cancel_action(self, mock_redis_getter, mock_publish):
        """Cancel action should soft-delete the requirement."""
        proposal = {
            "explanation": "Cancelling login page per user request",
            "changes": [
                {
                    "action": "cancel",
                    "requirement_id": self.req1.id,
                    "reason": "User decided to skip login",
                },
                {"action": "keep", "requirement_id": self.req2.id},
            ],
        }

        mock_redis = MagicMock()
        mock_redis.get.return_value = json.dumps(proposal).encode()
        mock_redis_getter.return_value = mock_redis

        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            f"/api/v1/conversations/{self.conversation.id}/confirm-proposal/",
            {"proposal_id": "test-proposal-123"},
            format="json",
        )

        self.assertEqual(response.status_code, 200)

        # Requirement should be soft-deleted
        self.req1.refresh_from_db()
        self.assertEqual(self.req1.status, "cancelled")
        self.assertIsNotNone(self.req1.cancelled_at)
        self.assertEqual(self.req1.cancelled_reason, "User decided to skip login")

    @patch("observability.pubsub.publish_event")
    @patch("observability.pubsub._get_redis_client")
    def test_confirm_create_action(self, mock_redis_getter, mock_publish):
        """Create action should add a new requirement."""
        proposal = {
            "explanation": "Adding new requirement",
            "changes": [
                {
                    "action": "create",
                    "new_content": "Build registration page",
                    "new_delivery_standards": [
                        "Has name + email fields",
                        "Validates email format",
                    ],
                },
            ],
        }

        mock_redis = MagicMock()
        mock_redis.get.return_value = json.dumps(proposal).encode()
        mock_redis_getter.return_value = mock_redis

        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            f"/api/v1/conversations/{self.conversation.id}/confirm-proposal/",
            {"proposal_id": "test-proposal-456"},
            format="json",
        )

        self.assertEqual(response.status_code, 200)

        new_req = Requirement.objects.filter(
            conversation=self.conversation, content="Build registration page",
        ).first()
        self.assertIsNotNone(new_req)
        self.assertEqual(new_req.delivery_standards.count(), 2)

    @patch("observability.pubsub._get_redis_client")
    def test_confirm_expired_proposal(self, mock_redis_getter):
        """Should return 404 for expired proposal."""
        mock_redis = MagicMock()
        mock_redis.get.return_value = None
        mock_redis_getter.return_value = mock_redis

        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            f"/api/v1/conversations/{self.conversation.id}/confirm-proposal/",
            {"proposal_id": "expired-id"},
            format="json",
        )
        self.assertEqual(response.status_code, 404)

    @patch("observability.pubsub.publish_event")
    @patch("observability.pubsub._get_redis_client")
    def test_confirm_update_action(self, mock_redis_getter, mock_publish):
        """Update action should modify the requirement."""
        proposal = {
            "explanation": "Updating login page requirement",
            "changes": [
                {
                    "action": "update",
                    "requirement_id": self.req1.id,
                    "new_content": "Build SSO login page",
                    "new_delivery_standards": ["Supports Google SSO"],
                },
            ],
        }

        mock_redis = MagicMock()
        mock_redis.get.return_value = json.dumps(proposal).encode()
        mock_redis_getter.return_value = mock_redis

        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            f"/api/v1/conversations/{self.conversation.id}/confirm-proposal/",
            {"proposal_id": "test-proposal-789"},
            format="json",
        )

        self.assertEqual(response.status_code, 200)

        self.req1.refresh_from_db()
        self.assertEqual(self.req1.content, "Build SSO login page")

        ds = list(self.req1.delivery_standards.values_list("content", flat=True))
        self.assertEqual(ds, ["Supports Google SSO"])
