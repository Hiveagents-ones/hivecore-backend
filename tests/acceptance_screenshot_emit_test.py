"""Verify _emit_sse extracts image block, uploads to S3, emits screenshot_captured."""
import base64
from unittest.mock import MagicMock, patch

from orchestration._acceptance import AcceptanceValidator


def _make_av(execution_round_id="rid-1", inner_round=2):
    av = AcceptanceValidator.__new__(AcceptanceValidator)
    av.sse = MagicMock()
    av.sse._publish = MagicMock()
    av.sse.execution_round_id = execution_round_id
    av.current_inner_round = inner_round
    av._ACCEPT_NODE = "accept-main"
    av._ACCEPT_AGENT = "验收验证"
    return av


def test_image_block_uploads_to_s3_and_emits_event():
    av = _make_av()
    png_bytes = b"\x89PNG\r\n\x1a\nfake"
    image_block = {
        "type": "image",
        "source": {"type": "base64", "data": base64.b64encode(png_bytes).decode()},
    }
    evt = {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "content": [image_block]}]},
    }

    with patch("orchestration._acceptance.upload_to_s3") as mock_upload:
        mock_upload.return_value = True
        av._emit_sse(
            evt, text_chunks=[],
            node_id="accept-main", agent_name="验收验证",
            phase="acceptance_ux",
        )

    # Upload was called with png bytes
    assert mock_upload.called, "upload_to_s3 should have been called"
    args, kwargs = mock_upload.call_args
    # signature: upload_to_s3(content, s3_key, content_type)
    assert args[0] == png_bytes
    assert args[1].startswith("acceptance/rid-1/inner_2/screenshot_")
    assert args[1].endswith(".png")
    assert args[2] == "image/png"

    # SSE screenshot_captured event was published
    publishes = [
        c for c in av.sse._publish.call_args_list
        if c.args[0] == "screenshot_captured"
    ]
    assert publishes, "Expected a screenshot_captured publish"
    data = publishes[0].args[1]
    assert data["phase"] == "acceptance_ux"
    assert data["node_id"] == "accept-main"
    assert data["inner_round_number"] == 2
    assert data["url"].startswith("acceptance/rid-1/inner_2/screenshot_")


def test_non_image_blocks_do_not_trigger_upload():
    av = _make_av()
    evt = {
        "type": "user",
        "message": {
            "content": [
                {"type": "tool_result", "content": "plain text result"},
            ],
        },
    }
    with patch("orchestration._acceptance.upload_to_s3") as mock_upload:
        av._emit_sse(
            evt, text_chunks=[],
            node_id="accept-main", agent_name="验收验证",
            phase="acceptance_ux",
        )
    assert not mock_upload.called


def test_s3_upload_failure_does_not_raise():
    """Screenshot upload is fire-and-forget; errors must not break validation."""
    av = _make_av()
    image_block = {
        "type": "image",
        "source": {"type": "base64", "data": base64.b64encode(b"x").decode()},
    }
    evt = {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "content": [image_block]}]},
    }
    with patch(
        "orchestration._acceptance.upload_to_s3",
        side_effect=RuntimeError("S3 down"),
    ):
        av._emit_sse(
            evt, text_chunks=[],
            node_id="accept-main", agent_name="验收验证",
            phase="acceptance_ux",
        )
    # No exception raised
    publishes = [
        c for c in av.sse._publish.call_args_list
        if c.args[0] == "screenshot_captured"
    ]
    assert not publishes
