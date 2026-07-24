# -*- coding: utf-8 -*-
"""Tests for ``_collect_project_files`` (orchestration/tasks.py).

Regression anchor for the round-797 finding: product photos uploaded
in the chat conversation are stored as ``File`` rows with
``project=None`` / ``content_status='failed'`` (image text extraction
does not apply), linked to the project only through
``MessageAttachment``.  The original implementation queried
``File.objects.filter(project=project, content_status__in=[...])``
only, so user materials silently never reached
``/workspace/shared/references/`` and agents fabricated replacement
products.
"""
import pytest
from django.contrib.auth import get_user_model

from api.models import Conversation, File, Message, MessageAttachment, Project
from orchestration.tasks import _collect_project_files


@pytest.fixture
def project_with_conversation(db):
    User = get_user_model()
    user = User.objects.create(username="cpf-user", password="x")
    conv = Conversation.objects.create(created_by=user, title="cpf-conv")
    project = Project.objects.create(
        name="cpf-project", main_conversation=conv,
    )
    conv.project = project
    conv.save(update_fields=["project"])
    return project, conv, user


def _attach_file(conv, user, **file_kwargs):
    file_obj = File.objects.create(uploaded_by=user, **file_kwargs)
    msg = Message.objects.create(
        conversation=conv, type="user", content="材料",
    )
    MessageAttachment.objects.create(
        message=msg,
        file=file_obj,
        filename=file_obj.name,
        file_type=file_obj.file_type,
    )
    return file_obj


class TestChatAttachmentCollection:
    def test_chat_attachment_with_failed_extraction_included(
        self, project_with_conversation,
    ):
        """Binary chat uploads (project=None, status=failed) must be
        collected as long as they have a downloadable URL."""
        project, conv, user = project_with_conversation
        _attach_file(
            conv, user,
            project=None,
            name="product-mug.png",
            file_type="image",
            url="https://cdn.example.com/uploads/product-mug.png",
            s3_key="uploads/users/2/product-mug.png",
            content_status="failed",
        )

        result = _collect_project_files(project)

        assert [e["name"] for e in result] == ["product-mug.png"]
        assert result[0]["url"] == (
            "https://cdn.example.com/uploads/product-mug.png"
        )

    def test_attachment_without_url_or_key_excluded(
        self, project_with_conversation,
    ):
        project, conv, user = project_with_conversation
        _attach_file(
            conv, user,
            project=None,
            name="ghost.png",
            file_type="image",
            url="",
            s3_key="",
            content_status="pending_upload",
        )

        assert _collect_project_files(project) == []

    def test_attachment_in_other_conversation_excluded(
        self, project_with_conversation,
    ):
        project, conv, user = project_with_conversation
        other_conv = Conversation.objects.create(
            created_by=user, title="other",
        )
        _attach_file(
            other_conv, user,
            project=None,
            name="unrelated.png",
            file_type="image",
            url="https://cdn.example.com/unrelated.png",
            content_status="failed",
        )

        assert _collect_project_files(project) == []

    def test_no_main_conversation_is_safe(self, db):
        project = Project.objects.create(name="cpf-no-conv")
        assert _collect_project_files(project) == []


class TestMergeWithProjectFiles:
    def test_project_files_and_chat_attachments_merge(
        self, project_with_conversation,
    ):
        project, conv, user = project_with_conversation
        File.objects.create(
            project=project,
            uploaded_by=user,
            name="spec.md",
            file_type="document",
            url="https://cdn.example.com/spec.md",
            content_status="ready",
            extracted_text="# spec",
        )
        _attach_file(
            conv, user,
            project=None,
            name="photo.png",
            file_type="image",
            url="https://cdn.example.com/photo.png",
            content_status="failed",
        )

        names = {e["name"] for e in _collect_project_files(project)}
        assert names == {"spec.md", "photo.png"}

    def test_file_in_both_sources_not_duplicated(
        self, project_with_conversation,
    ):
        project, conv, user = project_with_conversation
        file_obj = _attach_file(
            conv, user,
            project=project,
            name="both.png",
            file_type="image",
            url="https://cdn.example.com/both.png",
            content_status="uploaded",
        )

        result = _collect_project_files(project)
        assert [e["name"] for e in result] == ["both.png"]
        assert file_obj.message_attachments.count() == 1
