# -*- coding: utf-8 -*-
"""Tests for ProjectDecision dual-write via _save_project_decision +
IngestTimelineView._dual_write_snapshot decision branch.

Covers the P0-A fix: round-table R2/R3 consensus output now lands in
ProjectDecision so the Manager card stops showing 0 decisions.
"""

from __future__ import annotations

import pytest

from api.models import Agent, Project, ProjectDecision


@pytest.mark.django_db
def test_save_project_decision_creates_row():
    from observability.pubsub import _save_project_decision

    project = Project.objects.create(name="P-decision-1")

    _save_project_decision(
        project_id=project.id,
        category="tech_stack",
        key="frontend_framework",
        value="Vue 3",
        description="Composition API",
        made_by_agent_name="manager",
        round_index=2,
    )

    decisions = ProjectDecision.objects.filter(project=project)
    assert decisions.count() == 1
    d = decisions.first()
    assert d.category == "tech_stack"
    assert d.key == "frontend_framework"
    assert d.value == "Vue 3"
    assert d.description == "Composition API"
    assert d.round_index == 2
    assert d.made_by_agent_name == "manager"
    assert d.is_active is True


@pytest.mark.django_db
def test_save_project_decision_links_agent_if_name_matches():
    from observability.pubsub import _save_project_decision

    project = Project.objects.create(name="P-decision-agent")
    agent = Agent.objects.create(name="manager", agent_no="m-1")

    _save_project_decision(
        project_id=project.id,
        category="architecture",
        key="api_pattern",
        value="REST",
        made_by_agent_name="manager",
    )

    d = ProjectDecision.objects.get(project=project)
    assert d.made_by_agent_id == agent.id
    assert d.made_by_agent_name == "manager"


@pytest.mark.django_db
def test_save_project_decision_is_idempotent_on_same_value():
    """Re-emitting the same decision doesn't create duplicates."""
    from observability.pubsub import _save_project_decision

    project = Project.objects.create(name="P-decision-idem")

    for _ in range(3):
        _save_project_decision(
            project_id=project.id,
            category="tech_stack",
            key="lang",
            value="Python",
        )

    assert ProjectDecision.objects.filter(project=project).count() == 1


@pytest.mark.django_db
def test_save_project_decision_supersedes_when_value_changes():
    """R3 conflict-resolution may overwrite an R2 decision."""
    from observability.pubsub import _save_project_decision

    project = Project.objects.create(name="P-decision-supersede")

    _save_project_decision(
        project_id=project.id,
        category="tech_stack",
        key="db",
        value="MySQL",
        round_index=2,
    )
    _save_project_decision(
        project_id=project.id,
        category="tech_stack",
        key="db",
        value="PostgreSQL",
        round_index=3,
    )

    all_rows = ProjectDecision.objects.filter(
        project=project, category="tech_stack", key="db"
    ).order_by("created_at")
    assert all_rows.count() == 2
    old, new = all_rows[0], all_rows[1]
    assert old.value == "MySQL"
    assert old.is_active is False
    assert old.superseded_by_id == new.id
    assert new.value == "PostgreSQL"
    assert new.is_active is True


@pytest.mark.django_db
def test_save_project_decision_drops_empty_required_fields():
    from observability.pubsub import _save_project_decision

    project = Project.objects.create(name="P-decision-empty")

    _save_project_decision(
        project_id=project.id, category="", key="x", value="y"
    )
    _save_project_decision(
        project_id=project.id, category="tech_stack", key="", value="y"
    )
    _save_project_decision(
        project_id=project.id, category="tech_stack", key="x", value=""
    )

    assert ProjectDecision.objects.filter(project=project).count() == 0


@pytest.mark.django_db
def test_dual_write_snapshot_routes_decision_event():
    """End-to-end: IngestTimelineView._dual_write_snapshot('decision', ...)
    persists a ProjectDecision row using metadata fields."""
    from observability.views import IngestTimelineView

    project = Project.objects.create(name="P-decision-e2e")
    view = IngestTimelineView()

    view._dual_write_snapshot(
        event_type="decision",
        project_id_str=str(project.id),
        agent_id="manager",
        message="we chose Vue 3 for composition api ergonomics",
        metadata={
            "category": "tech_stack",
            "key": "frontend_framework",
            "value": "Vue 3",
            "description": "composition api",
            "round_index": 2,
        },
    )

    d = ProjectDecision.objects.get(project=project)
    assert d.category == "tech_stack"
    assert d.key == "frontend_framework"
    assert d.value == "Vue 3"
    assert d.round_index == 2


@pytest.mark.django_db
def test_dual_write_snapshot_decision_falls_back_to_message_when_value_missing():
    """If metadata lacks ``value``, message body is used as the decision value."""
    from observability.views import IngestTimelineView

    project = Project.objects.create(name="P-decision-msg-fallback")
    view = IngestTimelineView()

    view._dual_write_snapshot(
        event_type="decision",
        project_id_str=str(project.id),
        agent_id="manager",
        message="React 19",
        metadata={"category": "tech_stack", "key": "frontend_framework"},
    )

    d = ProjectDecision.objects.get(project=project)
    assert d.value == "React 19"
