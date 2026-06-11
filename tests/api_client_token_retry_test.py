"""401 → token refresh → single retry in HiveCoreAPIClient.

Long rounds (fix_round loops) outlive the 2h internal-token MAX_AGE; the
client must exchange the expired token via /internal/tokens/refresh
(REFRESH_GRACE = 24h) and retry the original request once, instead of
silently dropping every ingest with 401 (observed live on round
0a140b0d 2026-06-11: current_phase froze at the exact +2h mark).
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from orchestration.api_client import HiveCoreAPIClient, _TOKEN_REFRESH_PATH


def _resp(status=200, json_data=None):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = {} if json_data is None else json_data
    r.text = ""
    if status >= 400:
        r.raise_for_status.side_effect = RuntimeError(f"HTTP {status}")
    else:
        r.raise_for_status.return_value = None
    return r


def _make_client():
    c = HiveCoreAPIClient(base_url="http://test", auth_token="old-token")
    return c


def test_sync_get_refreshes_on_401_and_retries():
    c = _make_client()
    http = MagicMock()
    http.headers = {}
    # 1st GET → 401; refresh POST → new token; 2nd GET → 200
    http.get.side_effect = [_resp(401), _resp(200, {"ok": True})]
    http.post.return_value = _resp(200, {"token": "new-token"})
    c._sync_http = http

    out = c.get("/api/v1/whatever")

    assert out == {"ok": True}
    assert c.auth_token == "new-token"
    assert http.headers["Authorization"] == "Bearer new-token"
    http.post.assert_called_once_with(_TOKEN_REFRESH_PATH)
    assert http.get.call_count == 2


def test_sync_get_propagates_401_when_refresh_fails():
    c = _make_client()
    http = MagicMock()
    http.headers = {}
    http.get.return_value = _resp(401)
    http.post.return_value = _resp(401)  # refresh rejected (outside grace)
    c._sync_http = http

    with pytest.raises(RuntimeError):
        c.get("/api/v1/whatever")

    assert c.auth_token == "old-token"
    assert http.get.call_count == 1  # no retry without a fresh token


def test_async_post_refreshes_on_401_and_retries():
    c = _make_client()
    http = MagicMock()
    http.headers = {}
    http.post = AsyncMock(
        side_effect=[
            _resp(401),                          # original POST → 401
            _resp(200, {"token": "new-token"}),  # refresh POST
            _resp(200, {"ok": 1}),               # retried POST
        ],
    )
    c._client = http

    out = asyncio.run(c._post("/api/v1/ingest", {"x": 1}))

    assert out == {"ok": 1}
    assert c.auth_token == "new-token"
    assert http.headers["Authorization"] == "Bearer new-token"
    assert http.post.call_count == 3
    # 2nd call must be the refresh endpoint
    assert http.post.call_args_list[1].args[0] == _TOKEN_REFRESH_PATH
