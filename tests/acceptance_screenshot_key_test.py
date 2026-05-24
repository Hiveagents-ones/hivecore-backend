"""Verify S3 key construction for acceptance screenshots."""
import re

from orchestration._acceptance import _make_screenshot_key


def test_screenshot_key_format():
    key = _make_screenshot_key("round-abc-123", inner_round=2, ts=1716500000.0)
    assert key == "acceptance/round-abc-123/inner_2/screenshot_1716500000000.png"


def test_screenshot_key_increasing_ts_orders_lexicographically():
    """Two keys with different ts should sort in time order."""
    k1 = _make_screenshot_key("rid", 1, ts=1716500000.0)
    k2 = _make_screenshot_key("rid", 1, ts=1716500001.5)
    assert k1 < k2


def test_screenshot_key_pattern():
    key = _make_screenshot_key("xyz", 5, ts=1.0)
    assert re.match(r"acceptance/xyz/inner_5/screenshot_\d+\.png", key)
