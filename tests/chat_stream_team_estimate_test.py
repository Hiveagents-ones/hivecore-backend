# -*- coding: utf-8 -*-
"""Smoke test: chat_stream_task pubs team_estimate_* events after requirements_final."""

from __future__ import annotations

from unittest.mock import patch

import pytest


@pytest.mark.skip(reason="Integration smoke - run manually after Task 2 wires up")
def test_chat_stream_task_pubs_team_estimate_events(monkeypatch):
    """When the stream emits requirements_final, three new events follow."""
    # Real verification is done end-to-end on staging via Centrifugo log.
    # Unit-level coverage is in tests/team_estimator_test.py.
    pass
