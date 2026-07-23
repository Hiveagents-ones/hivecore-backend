# -*- coding: utf-8 -*-
"""Unit tests for ``_estimate_and_publish_team`` (parallel-chat path).

These cover the wiring that feeds the frontend 团队 tab under parallel mode:
the three ``team_estimate_*`` SSE events and the ``project.team_plan`` write.
No DB is needed — ``estimate_team`` is mocked and ``project`` is a fake stub.
"""

from __future__ import annotations

from unittest.mock import patch


class _FakeProject:
    """Minimal stand-in for ``api.models.Project`` capturing ``team_plan``."""

    def __init__(self):
        self.team_plan = None
        self.saved_fields = None

    def save(self, update_fields=None):
        self.saved_fields = update_fields


def _collect_pub():
    """Return (events_list, pub_callable) where pub appends (type, data)."""
    events: list[tuple[str, dict]] = []

    def pub(event_type, data):
        events.append((event_type, data))

    return events, pub


def test_team_helper_pubs_events_and_persists_plan():
    from api.tasks.chat_tasks import _estimate_and_publish_team

    events, pub = _collect_pub()
    project = _FakeProject()
    roles = [
        {"name": "前端工程师", "brief": "负责 UI", "assigned_requirement_ids": ["1"]},
        {"name": "后端工程师", "brief": "负责 API", "assigned_requirement_ids": ["2"]},
    ]
    with patch(
        "api.team_estimator.estimate_team",
        return_value={"roles": roles, "error": ""},
    ) as m:
        _estimate_and_publish_team(
            pub=pub,
            requirements_created=[{"id": "1", "content": "做一个登录页"}],
            requirements_updated=[{"id": "2", "content": "做一个后台 API"}],
            project=project,
            conversation_id=953,
        )

    # estimator called once with id+content+role of all saved reqs
    m.assert_called_once()
    sent_input = m.call_args.args[0]
    assert sent_input == [
        {"id": "1", "content": "做一个登录页", "role": ""},
        {"id": "2", "content": "做一个后台 API", "role": ""},
    ]

    # exactly start -> role_estimate per role -> end, in order
    types = [t for t, _ in events]
    assert types == [
        "team_estimate_start",
        "role_estimate",
        "role_estimate",
        "team_estimate_end",
    ]

    role_events = [d for t, d in events if t == "role_estimate"]
    assert role_events[0]["role"]["name"] == "前端工程师"
    assert role_events[0]["index"] == 0
    assert role_events[0]["total"] == 2

    end = next(d for t, d in events if t == "team_estimate_end")
    assert end["role_count"] == 2
    assert end["error"] == ""

    # team_plan persisted to the project
    assert project.team_plan == roles
    assert project.saved_fields is not None
    assert "team_plan" in project.saved_fields


def test_team_helper_empty_requirements_skips_estimator():
    from api.tasks.chat_tasks import _estimate_and_publish_team

    events, pub = _collect_pub()
    project = _FakeProject()
    with patch("api.team_estimator.estimate_team") as m:
        _estimate_and_publish_team(
            pub=pub,
            requirements_created=[],
            requirements_updated=[],
            project=project,
            conversation_id=1,
        )

    # no requirements => estimator not called, but tab still gets start/end
    m.assert_not_called()
    assert [t for t, _ in events] == ["team_estimate_start", "team_estimate_end"]
    assert project.team_plan == []


def test_team_helper_never_raises_on_estimator_failure():
    from api.tasks.chat_tasks import _estimate_and_publish_team

    events, pub = _collect_pub()
    project = _FakeProject()
    # estimate_team is documented not to raise, but a failure here must never
    # propagate (it would corrupt the chat `done` payload).
    with patch(
        "api.team_estimator.estimate_team",
        side_effect=RuntimeError("boom"),
    ):
        _estimate_and_publish_team(
            pub=pub,
            requirements_created=[{"id": "1", "content": "x"}],
            requirements_updated=[],
            project=project,
            conversation_id=1,
        )

    types = [t for t, _ in events]
    assert types[0] == "team_estimate_start"
    assert types[-1] == "team_estimate_end"
    end = next(d for t, d in events if t == "team_estimate_end")
    assert end["role_count"] == 0
    assert "boom" in end["error"]
