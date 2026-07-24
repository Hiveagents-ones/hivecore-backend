# -*- coding: utf-8 -*-
"""Tests for the DashScope-backed multimodal MCP tools and billing."""
import json
from unittest import mock

import pytest


def test_pricing_entry_exists():
    """dashscope/image_edit must have a per-call price."""
    from src.agentscope.observability._pricing import calculate_multimodal_cost

    cost = calculate_multimodal_cost(provider="dashscope", tool_name="image_edit")
    assert cost > 0


def test_pricing_unknown_tool_is_free():
    from src.agentscope.observability._pricing import calculate_multimodal_cost

    assert calculate_multimodal_cost(provider="dashscope", tool_name="nope") == 0.0


@pytest.mark.asyncio
async def test_image_edit_calls_dashscope_and_bills_per_image():
    from execution import mcp_server

    fake_resp = mock.Mock()
    fake_resp.text = json.dumps(
        {"output": {"choices": [{"message": {"content": [{"image": "https://x/1.png"}]}}]}}
    )
    fake_resp.raise_for_status = mock.Mock()

    async_client = mock.AsyncMock()
    async_client.post.return_value = fake_resp
    async_client.__aenter__.return_value = async_client

    with mock.patch.object(mcp_server, "DASHSCOPE_API_KEY", "test-key"), \
         mock.patch.object(mcp_server, "_check_and_deduct") as deduct, \
         mock.patch.object(mcp_server.httpx, "AsyncClient", return_value=async_client):
        result = await mcp_server.image_edit(
            image_url="https://example.com/product.png",
            prompt="换成北欧客厅场景",
            n=3,
        )

    deduct.assert_awaited_once_with("image_edit", provider="dashscope", count=3)
    payload = async_client.post.call_args.kwargs["json"]
    assert payload["model"] == "qwen-image-edit-plus"
    assert payload["input"]["messages"][0]["content"][0]["image"] == (
        "https://example.com/product.png"
    )
    assert payload["parameters"]["n"] == 3
    assert "https://x/1.png" in result


@pytest.mark.asyncio
async def test_image_edit_clamps_n():
    from execution import mcp_server

    fake_resp = mock.Mock()
    fake_resp.text = "{}"
    fake_resp.raise_for_status = mock.Mock()
    async_client = mock.AsyncMock()
    async_client.post.return_value = fake_resp
    async_client.__aenter__.return_value = async_client

    with mock.patch.object(mcp_server, "DASHSCOPE_API_KEY", "test-key"), \
         mock.patch.object(mcp_server, "_check_and_deduct") as deduct, \
         mock.patch.object(mcp_server.httpx, "AsyncClient", return_value=async_client):
        await mcp_server.image_edit(image_url="u", prompt="p", n=99)

    deduct.assert_awaited_once_with("image_edit", provider="dashscope", count=4)


@pytest.mark.asyncio
async def test_image_edit_without_key_returns_error():
    from execution import mcp_server

    with mock.patch.object(mcp_server, "DASHSCOPE_API_KEY", ""):
        result = await mcp_server.image_edit(image_url="u", prompt="p")

    assert "DASHSCOPE_API_KEY" in result


def _mock_client(resp_json: dict | None = None, text: str = "{}"):
    fake_resp = mock.Mock()
    fake_resp.text = text
    fake_resp.json.return_value = resp_json if resp_json is not None else {}
    fake_resp.raise_for_status = mock.Mock()
    client = mock.AsyncMock()
    client.post.return_value = fake_resp
    client.get.return_value = fake_resp
    client.__aenter__.return_value = client
    return client


@pytest.mark.asyncio
async def test_text_to_image_uses_dashscope_qwen_image():
    from execution import mcp_server

    client = _mock_client()
    with mock.patch.object(mcp_server, "DASHSCOPE_API_KEY", "test-key"), \
         mock.patch.object(mcp_server, "_check_and_deduct") as deduct, \
         mock.patch.object(mcp_server.httpx, "AsyncClient", return_value=client):
        await mcp_server.text_to_image(prompt="a red circle", aspect_ratio="16:9", n=2)

    deduct.assert_awaited_once_with("text_to_image", provider="dashscope", count=2)
    url = client.post.call_args.args[0]
    assert "dashscope" in url and "multimodal-generation" in url
    payload = client.post.call_args.kwargs["json"]
    assert payload["model"].startswith("qwen-image")
    assert payload["input"]["messages"][0]["content"][0]["text"] == "a red circle"
    assert payload["parameters"]["size"] == "1664*928"


@pytest.mark.asyncio
async def test_text_to_audio_uses_qwen_tts():
    from execution import mcp_server

    client = _mock_client()
    with mock.patch.object(mcp_server, "DASHSCOPE_API_KEY", "test-key"), \
         mock.patch.object(mcp_server, "_check_and_deduct") as deduct, \
         mock.patch.object(mcp_server.httpx, "AsyncClient", return_value=client):
        await mcp_server.text_to_audio(text="你好世界")

    deduct.assert_awaited_once_with(
        "text_to_audio", char_count=4, provider="dashscope",
    )
    payload = client.post.call_args.kwargs["json"]
    assert "tts" in payload["model"]
    assert payload["input"] == {"text": "你好世界", "voice": "Cherry"}


@pytest.mark.asyncio
async def test_generate_video_creates_wan_task_and_polls():
    from execution import mcp_server

    create_resp = mock.Mock()
    create_resp.raise_for_status = mock.Mock()
    create_resp.json.return_value = {"output": {"task_id": "t-1", "task_status": "PENDING"}}
    create_resp.text = "{}"

    poll_resp = mock.Mock()
    poll_resp.raise_for_status = mock.Mock()
    poll_resp.json.return_value = {
        "output": {"task_status": "SUCCEEDED", "video_url": "https://x/v.mp4"}
    }
    poll_resp.text = json.dumps(poll_resp.json.return_value)

    client = mock.AsyncMock()
    client.post.return_value = create_resp
    client.get.return_value = poll_resp
    client.__aenter__.return_value = client

    with mock.patch.object(mcp_server, "DASHSCOPE_API_KEY", "test-key"), \
         mock.patch.object(mcp_server, "_check_and_deduct"), \
         mock.patch.object(mcp_server, "_VIDEO_POLL_INTERVAL", 0), \
         mock.patch.object(mcp_server.httpx, "AsyncClient", return_value=client):
        result = await mcp_server.generate_video(prompt="a cat runs")

    create_payload = client.post.call_args.kwargs["json"]
    assert create_payload["model"].startswith("wan") and "t2v" in create_payload["model"]
    headers = client.post.call_args.kwargs["headers"]
    assert headers.get("X-DashScope-Async") == "enable"
    assert client.get.call_args.args[0].endswith("/api/v1/tasks/t-1")
    assert "v.mp4" in result


@pytest.mark.asyncio
async def test_generate_video_first_frame_switches_to_i2v():
    from execution import mcp_server

    create_resp = mock.Mock()
    create_resp.raise_for_status = mock.Mock()
    create_resp.json.return_value = {"output": {}}
    create_resp.text = "{}"
    client = mock.AsyncMock()
    client.post.return_value = create_resp
    client.__aenter__.return_value = client

    with mock.patch.object(mcp_server, "DASHSCOPE_API_KEY", "test-key"), \
         mock.patch.object(mcp_server, "_check_and_deduct"), \
         mock.patch.object(mcp_server.httpx, "AsyncClient", return_value=client):
        await mcp_server.generate_video(prompt="p", first_frame_image="https://x/f.png")

    payload = client.post.call_args.kwargs["json"]
    assert "i2v" in payload["model"]
    assert payload["input"]["img_url"] == "https://x/f.png"


def test_download_notice_injected_on_success():
    from execution import mcp_server

    out = mcp_server._with_download_notice(
        '{"output": {"choices": [{"message": {"content": '
        '[{"image": "https://dashscope-tmp/x.png"}]}}]}}'
    )
    import json as _json
    data = _json.loads(out)
    assert "_usage_notice" in data
    assert "下载" in data["_usage_notice"]
    assert data["output"]["choices"][0]["message"]["content"][0]["image"]


def test_download_notice_skips_errors_and_garbage():
    from execution import mcp_server

    err = '{"error": "boom"}'
    assert mcp_server._with_download_notice(err) == err
    assert mcp_server._with_download_notice("not-json") == "not-json"
