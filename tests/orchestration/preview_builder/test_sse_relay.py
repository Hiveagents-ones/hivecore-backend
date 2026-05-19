"""SSE relay tests (Phase C Task 9)."""
import pytest
from unittest.mock import MagicMock, patch


def test_publish_event_calls_centrifugo():
    from orchestration.preview_builder.sse_relay import publish_event

    with patch('orchestration.preview_builder.sse_relay._centrifugo_publish') as mock_pub:
        publish_event(
            channel='wizard-preview:abc-123',
            stage='drafting_evals',
            payload={'foo': 'bar'},
        )
        mock_pub.assert_called_once()
        args, kwargs = mock_pub.call_args
        # channel name
        assert args[0] == 'wizard-preview:abc-123'
        # event body contains stage + payload + timestamp
        body = args[1]
        assert body['stage'] == 'drafting_evals'
        assert body['foo'] == 'bar'
        assert 'ts' in body


def test_publish_event_skipped_when_channel_none():
    """ECI path passes channel=None → publish_event is a no-op."""
    from orchestration.preview_builder.sse_relay import publish_event

    with patch('orchestration.preview_builder.sse_relay._centrifugo_publish') as mock_pub:
        publish_event(channel=None, stage='drafting_evals')
        mock_pub.assert_not_called()


def test_publish_event_resilient_to_centrifugo_failure(caplog):
    """A flaky Centrifugo must NOT crash the task — log warning + continue."""
    from orchestration.preview_builder.sse_relay import publish_event

    with patch(
        'orchestration.preview_builder.sse_relay._centrifugo_publish',
        side_effect=RuntimeError('connection refused'),
    ):
        # must NOT raise
        publish_event(channel='wizard-preview:x', stage='running')

    assert 'SSE publish failed' in caplog.text
