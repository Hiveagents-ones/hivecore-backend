"""Tests for the project lifecycle aggregation endpoint."""
import pytest
from datetime import timedelta
from unittest.mock import patch
from django.utils import timezone
from rest_framework.test import APIClient

from api.models import Project, Conversation
from api.views import ProjectViewSetExtended
from execution.models import ExecutionRound


@pytest.fixture()
def client_all_projects():
    """APIClient with tenant filtering bypassed (pattern from tests/team_endpoint_no_autoseed_test.py)."""
    with patch.object(
        ProjectViewSetExtended, "get_queryset", lambda self: Project.objects.all()
    ):
        yield APIClient()


@pytest.fixture()
def tenant():
    """A Tenant row, required because ExecutionRound.tenant (TenantModelMixin,
    execution/models.py:13 -> tenants/mixins.py) is a NOT NULL FK.
    """
    from tenants.models import Tenant

    return Tenant.objects.create(name="Test Tenant", slug="lifecycle-test-tenant")


@pytest.mark.django_db
def test_lifecycle_clarify_stage_without_round(client_all_projects):
    conv = Conversation.objects.create()
    project = Project.objects.create(
        name="p1", phase=Project.Phase.CONVERSATION, main_conversation=conv
    )
    resp = client_all_projects.get(f"/api/v1/projects/{project.id}/lifecycle/")
    assert resp.status_code == 200
    body = resp.json()
    assert body["stage"] == "clarify"
    assert body["conversation_id"] == conv.id
    assert body["round"] is None
    assert body["preview_url"] is None


@pytest.mark.django_db
def test_lifecycle_execute_stage_with_running_round(client_all_projects, tenant):
    project = Project.objects.create(name="p2", phase=Project.Phase.WORKING)
    rnd = ExecutionRound.objects.create(
        project=project, tenant=tenant, round_number=1, status="running",
        execution_phase="agents_running",
        passed_requirements=3, total_requirements=8,
    )
    project.latest_execution_round_id = str(rnd.id)
    project.save(update_fields=["latest_execution_round_id"])
    resp = client_all_projects.get(f"/api/v1/projects/{project.id}/lifecycle/")
    body = resp.json()
    assert body["stage"] == "execute"
    assert body["round"]["id"] == str(rnd.id)
    assert body["round"]["passed_requirements"] == 3


@pytest.mark.django_db
def test_lifecycle_accept_stage_when_round_completed_pending_acceptance(client_all_projects, tenant):
    project = Project.objects.create(name="p3", phase=Project.Phase.WORKING)
    rnd = ExecutionRound.objects.create(
        project=project, tenant=tenant, round_number=1, status="completed",
        user_acceptance="pending",
    )
    project.latest_execution_round_id = str(rnd.id)
    project.save(update_fields=["latest_execution_round_id"])
    resp = client_all_projects.get(f"/api/v1/projects/{project.id}/lifecycle/")
    assert resp.json()["stage"] == "accept"


@pytest.mark.django_db
def test_lifecycle_accept_stage_when_round_completed_rejected_acceptance(client_all_projects, tenant):
    """A rejected round must not surface as 'deliver' — the user asked for changes."""
    project = Project.objects.create(name="p5", phase=Project.Phase.WORKING)
    rnd = ExecutionRound.objects.create(
        project=project, tenant=tenant, round_number=1, status="completed",
        user_acceptance="rejected",
    )
    project.latest_execution_round_id = str(rnd.id)
    project.save(update_fields=["latest_execution_round_id"])
    resp = client_all_projects.get(f"/api/v1/projects/{project.id}/lifecycle/")
    assert resp.json()["stage"] == "accept"


@pytest.mark.django_db
def test_lifecycle_deliver_stage(client_all_projects):
    project = Project.objects.create(name="p4", phase=Project.Phase.DELIVERY)
    resp = client_all_projects.get(f"/api/v1/projects/{project.id}/lifecycle/")
    assert resp.json()["stage"] == "deliver"


@pytest.mark.django_db
def test_lifecycle_running_round_has_eta_seconds(client_all_projects, tenant):
    project = Project.objects.create(name="p6", phase=Project.Phase.WORKING)
    rnd = ExecutionRound.objects.create(
        project=project, tenant=tenant, round_number=1, status="running",
        execution_phase="agents_running",
        started_at=timezone.now() - timedelta(minutes=30),
        passed_requirements=0, total_requirements=8,
    )
    project.latest_execution_round_id = str(rnd.id)
    project.save(update_fields=["latest_execution_round_id"])
    resp = client_all_projects.get(f"/api/v1/projects/{project.id}/lifecycle/")
    body = resp.json()
    assert isinstance(body["eta_seconds"], int)
    assert 600 <= body["eta_seconds"] <= 14400


@pytest.mark.django_db
def test_lifecycle_completed_round_has_no_eta_seconds(client_all_projects, tenant):
    project = Project.objects.create(name="p7", phase=Project.Phase.WORKING)
    rnd = ExecutionRound.objects.create(
        project=project, tenant=tenant, round_number=1, status="completed",
        user_acceptance="pending",
    )
    project.latest_execution_round_id = str(rnd.id)
    project.save(update_fields=["latest_execution_round_id"])
    resp = client_all_projects.get(f"/api/v1/projects/{project.id}/lifecycle/")
    assert resp.json()["eta_seconds"] is None
