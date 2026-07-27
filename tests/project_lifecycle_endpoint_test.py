"""Tests for the project lifecycle aggregation endpoint."""
import pytest
from datetime import timedelta
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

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


def _tenant_lifecycle(tenant, user, project):
    """Call lifecycle through the real TenantQuerySetMixin path."""
    factory = APIRequestFactory()
    raw = factory.get(f"/api/v1/projects/{project.id}/lifecycle/")
    raw.tenant = tenant
    force_authenticate(raw, user=user)
    view = ProjectViewSetExtended.as_view({"get": "lifecycle"})
    return view(raw, pk=project.id)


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
def test_lifecycle_failed_round_returns_to_clarify(client_all_projects, tenant):
    """A terminal failure must expose the retry path instead of fake activity."""
    conv = Conversation.objects.create()
    project = Project.objects.create(
        name="p-failed",
        phase=Project.Phase.WORKING,
        main_conversation=conv,
    )
    rnd = ExecutionRound.objects.create(
        project=project,
        tenant=tenant,
        round_number=2,
        status="failed",
        error_message="用户拒绝了执行前确认",
    )
    project.latest_execution_round_id = str(rnd.id)
    project.save(update_fields=["latest_execution_round_id"])

    resp = client_all_projects.get(f"/api/v1/projects/{project.id}/lifecycle/")

    assert resp.status_code == 200
    body = resp.json()
    assert body["stage"] == "clarify"
    assert body["conversation_id"] == conv.id
    assert body["round"]["id"] == str(rnd.id)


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


@pytest.mark.django_db
def test_lifecycle_delivered_project_with_new_round_flips_to_execute(
    client_all_projects, tenant,
):
    """P0 continuation: firing a new round on a delivered project must
    surface stage=execute, not stay stuck on deliver."""
    project = Project.objects.create(name="p-cont", phase=Project.Phase.DELIVERY)
    old = ExecutionRound.objects.create(
        project=project, tenant=tenant, round_number=1, status="completed",
    )
    new = ExecutionRound.objects.create(
        project=project, tenant=tenant, round_number=2, status="pending",
    )
    project.latest_execution_round_id = str(new.id)
    project.save(update_fields=["latest_execution_round_id"])
    resp = client_all_projects.get(f"/api/v1/projects/{project.id}/lifecycle/")
    body = resp.json()
    assert body["stage"] == "execute"
    assert body["round"]["round_number"] == 2
    assert old.round_number == 1


@pytest.mark.django_db
def test_lifecycle_waiting_user_round_maps_to_execute(
    client_all_projects, tenant,
):
    """waiting_user renders the confirmation card, which lives in
    ExecuteStage — even on a delivery-phase project."""
    project = Project.objects.create(name="p-gate", phase=Project.Phase.DELIVERY)
    rnd = ExecutionRound.objects.create(
        project=project, tenant=tenant, round_number=2, status="waiting_user",
    )
    project.latest_execution_round_id = str(rnd.id)
    project.save(update_fields=["latest_execution_round_id"])
    resp = client_all_projects.get(f"/api/v1/projects/{project.id}/lifecycle/")
    assert resp.json()["stage"] == "execute"


@pytest.mark.django_db
def test_lifecycle_cancelled_latest_round_restores_previous_completed_round(
    client_all_projects, tenant,
):
    """A cancelled retry must not hide the round awaiting acceptance."""
    project = Project.objects.create(
        name="p-cancelled",
        phase=Project.Phase.WORKING,
    )
    completed = ExecutionRound.objects.create(
        project=project,
        tenant=tenant,
        round_number=1,
        status="completed",
        user_acceptance="pending",
    )
    cancelled = ExecutionRound.objects.create(
        project=project,
        tenant=tenant,
        round_number=2,
        status="cancelled",
    )
    project.latest_execution_round_id = str(cancelled.id)
    project.save(update_fields=["latest_execution_round_id"])

    resp = client_all_projects.get(f"/api/v1/projects/{project.id}/lifecycle/")

    body = resp.json()
    assert body["stage"] == "accept"
    assert body["round"]["id"] == str(completed.id)
    assert body["round"]["round_number"] == 1


@pytest.mark.django_db
def test_lifecycle_cancelled_pin_only_uses_completed_rounds_before_it(tenant):
    """A later completed row cannot replace the cancelled pinned attempt."""
    user = get_user_model().objects.create(username="lifecycle-boundary")
    project = Project.objects.create(
        name="p-cancelled-boundary",
        tenant=tenant,
        phase=Project.Phase.WORKING,
    )
    previous = ExecutionRound.objects.create(
        project=project,
        tenant=tenant,
        round_number=1,
        status="completed",
        user_acceptance="pending",
    )
    cancelled = ExecutionRound.objects.create(
        project=project,
        tenant=tenant,
        round_number=2,
        status="cancelled",
    )
    ExecutionRound.objects.create(
        project=project,
        tenant=tenant,
        round_number=3,
        status="completed",
        user_acceptance="accepted",
    )
    project.latest_execution_round_id = str(cancelled.id)
    project.save(update_fields=["latest_execution_round_id"])

    resp = _tenant_lifecycle(tenant, user, project)

    assert resp.status_code == 200
    assert resp.data["stage"] == "accept"
    assert resp.data["round"]["id"] == str(previous.id)


@pytest.mark.django_db
def test_lifecycle_ignores_pinned_round_from_another_project(tenant):
    """A mutable project pointer cannot expose another project's round."""
    user = get_user_model().objects.create(username="lifecycle-isolation")
    project = Project.objects.create(
        name="p-lifecycle-owner",
        tenant=tenant,
        phase=Project.Phase.WORKING,
    )
    from tenants.models import Tenant

    other_tenant = Tenant.objects.create(
        name="Other Tenant",
        slug="lifecycle-other-tenant",
    )
    other_project = Project.objects.create(
        name="p-lifecycle-other",
        tenant=other_tenant,
        phase=Project.Phase.WORKING,
    )
    foreign_round = ExecutionRound.objects.create(
        project=other_project,
        tenant=other_tenant,
        round_number=1,
        status="completed",
        user_acceptance="pending",
    )
    project.latest_execution_round_id = str(foreign_round.id)
    project.save(update_fields=["latest_execution_round_id"])

    resp = _tenant_lifecycle(tenant, user, project)

    assert resp.status_code == 200
    assert resp.data["stage"] == "execute"
    assert resp.data["round"] is None


@pytest.mark.django_db
def test_lifecycle_cancelled_only_round_returns_to_clarify(
    client_all_projects, tenant,
):
    """A cancelled first attempt must not be shown as an active execution."""
    conversation = Conversation.objects.create()
    project = Project.objects.create(
        name="p-cancelled-only",
        phase=Project.Phase.WORKING,
        main_conversation=conversation,
    )
    cancelled = ExecutionRound.objects.create(
        project=project,
        tenant=tenant,
        round_number=1,
        status="cancelled",
    )
    project.latest_execution_round_id = str(cancelled.id)
    project.save(update_fields=["latest_execution_round_id"])

    resp = client_all_projects.get(f"/api/v1/projects/{project.id}/lifecycle/")

    body = resp.json()
    assert body["stage"] == "clarify"
    assert body["round"]["id"] == str(cancelled.id)
    assert body["conversation_id"] == conversation.id


@pytest.mark.django_db
def test_lifecycle_payload_includes_artifact_type(client_all_projects):
    project = Project.objects.create(
        name="p-doc", phase=Project.Phase.CONVERSATION, artifact_type="document",
    )
    resp = client_all_projects.get(f"/api/v1/projects/{project.id}/lifecycle/")
    assert resp.json()["artifact_type"] == "document"
