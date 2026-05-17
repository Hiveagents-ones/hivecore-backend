"""Tests for the SkillCreatorSession model (Roadmap 阶段 2 G5 T5)."""
import uuid as uuidlib

import pytest
from django.contrib.auth import get_user_model

from execution.models import SkillCreatorSession


@pytest.mark.django_db
def test_skill_creator_session_defaults():
    u = get_user_model().objects.create_user('s1', 's1@x.com', 'p')
    s = SkillCreatorSession.objects.create(user=u)
    assert s.status == SkillCreatorSession.Status.IN_PROGRESS
    assert s.history == []
    assert s.materials == []
    assert s.draft_metadata == {}
    assert s.draft_skill_md_body == ''
    assert s.test_run_summary == {}
    assert s.published_skill_release is None


@pytest.mark.django_db
def test_skill_creator_session_uuid_id():
    u = get_user_model().objects.create_user('s2', 's2@x.com', 'p')
    s = SkillCreatorSession.objects.create(user=u)
    assert isinstance(s.id, uuidlib.UUID)
