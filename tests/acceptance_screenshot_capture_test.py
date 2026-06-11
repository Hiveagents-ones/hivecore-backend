"""Screenshot capture from CLI runner stream events (both channels).

Round 0a140b0d shipped ZERO ``screenshot_captured`` events because the
old pipeline (a) lived only on the legacy ``_emit_sse`` path that the
ClaudeRunner-based validators never hit, and (b) only handled inline
base64 image blocks while ``browser_take_screenshot`` typically saves a
file and echoes the path. ``_capture_screenshots_from_evt`` covers both
channels and is wired into the UX runner via ``on_raw_event``.
"""
import base64
from unittest.mock import MagicMock, patch

from orchestration import _acceptance as acc


def _validator(tmp_path):
    v = object.__new__(acc.AcceptanceValidator)
    v.sse = MagicMock()
    v.sse.execution_round_id = "round-1"
    v.current_inner_round = 2
    v.workspace = MagicMock()
    v.workspace.repo_dir = str(tmp_path)
    return v


def _user_evt(blocks):
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "content": blocks},
    ]}}


def test_inline_base64_image_uploads_and_publishes(tmp_path):
    v = _validator(tmp_path)
    img = base64.b64encode(b"fake-png-bytes").decode()
    evt = _user_evt([{"type": "image", "source": {"type": "base64", "data": img}}])

    with patch.object(acc, "upload_to_s3") as up:
        v._capture_screenshots_from_evt(evt, node_id="accept-main")

    up.assert_called_once()
    assert up.call_args.args[0] == b"fake-png-bytes"
    pub = v.sse._publish
    pub.assert_called_once()
    etype, data = pub.call_args.args
    assert etype == "screenshot_captured"
    assert data["node_id"] == "accept-main"
    assert data["inner_round_number"] == 2
    assert data["phase"] == "acceptance_ux"


def test_png_path_in_text_uploads_once(tmp_path):
    v = _validator(tmp_path)
    shot = tmp_path / "shots" / "page.png"
    shot.parent.mkdir()
    shot.write_bytes(b"png-on-disk")
    evt = _user_evt([
        {"type": "text", "text": f"Screenshot saved to {shot}"},
    ])

    with patch.object(acc, "upload_to_s3") as up:
        v._capture_screenshots_from_evt(evt, node_id="accept-main")
        # Same path mentioned again → deduped, no second upload
        v._capture_screenshots_from_evt(evt, node_id="accept-main")

    up.assert_called_once()
    assert up.call_args.args[0] == b"png-on-disk"
    assert v.sse._publish.call_count == 1


def test_missing_file_and_non_user_events_are_ignored(tmp_path):
    v = _validator(tmp_path)
    with patch.object(acc, "upload_to_s3") as up:
        v._capture_screenshots_from_evt(
            _user_evt([{"type": "text", "text": "see /no/such/file.png"}]),
            node_id="accept-main",
        )
        v._capture_screenshots_from_evt(
            {"type": "assistant", "message": {"content": []}},
            node_id="accept-main",
        )
    up.assert_not_called()
    v.sse._publish.assert_not_called()


def test_ux_runner_wired_with_raw_event_and_sse_node():
    import inspect
    src = inspect.getsource(acc.AcceptanceValidator._run_ux_validation)
    assert "on_raw_event=_ux_raw_event" in src
    assert 'sse_phase="acceptance_ux"' in src
