"""Tests for _ensure_project_and_notify — early project creation + attach.

The frontend navigates to the project shell as soon as the `project_attached`
event arrives. Historically the project was created only after the ~21s
parallel requirement generation, forcing a long blank window on the home page.
`_ensure_project_and_notify` is now called at the start of `_run_parallel_chat`
so the event fires early; these tests pin its create-and-notify and idempotent
behaviour.
"""
import pytest

from api.models import Project, Conversation
from api.tasks.chat_tasks import _ensure_project_and_notify


@pytest.fixture()
def tenant():
    from tenants.models import Tenant

    return Tenant.objects.create(name="Early Attach Tenant", slug="early-attach-tenant")


@pytest.mark.django_db
def test_creates_project_and_publishes_attached(tenant):
    """New conversation → project created, linked, project_attached published once."""
    conv = Conversation.objects.create(title="咖啡店官网")
    pubs = []

    project = _ensure_project_and_notify(conv, tenant.id, lambda et, data: pubs.append((et, data)))

    assert project.id is not None
    assert project.name == "项目 咖啡店官网"
    conv.refresh_from_db()
    assert conv.project_id == project.id
    assert project.main_conversation_id == conv.id
    attached = [d for et, d in pubs if et == "project_attached"]
    assert len(attached) == 1
    assert attached[0] == {"project_id": project.id, "name": project.name}


@pytest.mark.django_db
def test_idempotent_when_project_exists(tenant):
    """Second call with an already-attached project: no new project, no re-publish."""
    conv = Conversation.objects.create(title="已有项目")
    first = _ensure_project_and_notify(conv, tenant.id, lambda et, data: None)

    pubs = []
    second = _ensure_project_and_notify(conv, tenant.id, lambda et, data: pubs.append((et, data)))

    assert second.id == first.id
    assert Project.objects.filter(main_conversation=conv).count() == 1
    assert [et for et, _ in pubs if et == "project_attached"] == []


@pytest.mark.django_db
def test_falls_back_to_conversation_id_when_no_title(tenant):
    """Untitled conversation → placeholder name uses the conversation id."""
    conv = Conversation.objects.create()
    project = _ensure_project_and_notify(conv, tenant.id, lambda et, data: None)

    assert project.name == f"项目 {conv.id}"
