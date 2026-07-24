# -*- coding: utf-8 -*-
"""Tests for ``bind_attachment_file_to_project`` (api/tasks/chat_tasks.py).

Regression anchor for the round-797 finding: chat-uploaded files stay
``project=None``, so the execution container's
``GET /api/v1/files/?project=`` fetch returns nothing and user
materials never reach ``/workspace/shared/references/``.
"""
import pytest
from django.contrib.auth import get_user_model

from api.models import Conversation, File, Project
from api.tasks.chat_tasks import bind_attachment_file_to_project


@pytest.fixture
def conv_and_project(db):
    User = get_user_model()
    user = User.objects.create(username="apb-user", password="x")
    project = Project.objects.create(name="apb-project")
    conv = Conversation.objects.create(
        created_by=user, title="apb-conv", project=project,
    )
    return conv, project, user


def test_unbound_file_gets_project(conv_and_project):
    conv, project, user = conv_and_project
    f = File.objects.create(
        uploaded_by=user, name="photo.png", file_type="image",
        url="https://cdn.example.com/photo.png",
    )

    bind_attachment_file_to_project(f, conv)

    f.refresh_from_db()
    assert f.project_id == project.id


def test_already_bound_file_untouched(conv_and_project):
    conv, _, user = conv_and_project
    other = Project.objects.create(name="apb-other")
    f = File.objects.create(
        uploaded_by=user, name="bound.png", file_type="image",
        project=other,
    )

    bind_attachment_file_to_project(f, conv)

    f.refresh_from_db()
    assert f.project_id == other.id


def test_unbound_conversation_noop(db):
    User = get_user_model()
    user = User.objects.create(username="apb-user2", password="x")
    conv = Conversation.objects.create(
        created_by=user, title="apb-noproj", project=None,
    )
    f = File.objects.create(
        uploaded_by=user, name="floating.png", file_type="image",
    )

    bind_attachment_file_to_project(f, conv)

    f.refresh_from_db()
    assert f.project_id is None
