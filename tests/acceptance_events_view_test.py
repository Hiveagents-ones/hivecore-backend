"""Verify GET /rounds/{id}/acceptance-events filters Redis history by node + inner_round."""
import json
from unittest.mock import MagicMock, patch

from django.test import RequestFactory
import pytest


@pytest.fixture
def factory():
    return RequestFactory()


def _make_payload(node_id="accept-main", inner_round=1, evt_type="agent_thinking_delta", delta="x"):
    return json.dumps({
        "type": evt_type,
        "data": {
            "node_id": node_id,
            "inner_round_number": inner_round,
            "delta": delta,
        },
        "timestamp": "2026-05-24T00:00:00Z",
    })


def test_view_returns_only_acceptance_events_for_requested_inner_round(factory):
    from api.views import AcceptanceEventsView

    raw_events = [
        _make_payload("accept-main", 1, delta="r1-a"),
        _make_payload("accept-main", 2, delta="r2-a"),
        _make_payload("agent-1", 1, delta="non-accept"),
        _make_payload("accept-main", 2, delta="r2-b"),
    ]
    redis_mock = MagicMock()
    redis_mock.lrange.return_value = raw_events

    with patch("api.views._get_redis_client", return_value=redis_mock):
        req = factory.get("/api/v1/rounds/rid-1/acceptance-events/?inner_round=2")
        view = AcceptanceEventsView.as_view()
        resp = view(req, round_id="rid-1")

    assert resp.status_code == 200
    events = resp.data["events"]
    assert len(events) == 2  # only inner_round=2 acceptance events
    deltas = [e["data"]["delta"] for e in events]
    assert deltas == ["r2-a", "r2-b"]


def test_view_returns_empty_when_redis_unavailable(factory):
    from api.views import AcceptanceEventsView

    with patch("api.views._get_redis_client", return_value=None):
        req = factory.get("/api/v1/rounds/rid-1/acceptance-events/?inner_round=1")
        view = AcceptanceEventsView.as_view()
        resp = view(req, round_id="rid-1")

    assert resp.status_code == 200
    assert resp.data["events"] == []


def test_view_default_inner_round_is_1(factory):
    from api.views import AcceptanceEventsView

    raw_events = [_make_payload("accept-main", 1, delta="ok")]
    redis_mock = MagicMock()
    redis_mock.lrange.return_value = raw_events

    with patch("api.views._get_redis_client", return_value=redis_mock):
        req = factory.get("/api/v1/rounds/rid-1/acceptance-events/")
        view = AcceptanceEventsView.as_view()
        resp = view(req, round_id="rid-1")

    assert resp.status_code == 200
    assert len(resp.data["events"]) == 1
