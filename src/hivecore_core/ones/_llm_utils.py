"""Shared LLM output parsing utilities."""
from __future__ import annotations

import json
import re
from typing import Any

from .._logging import logger

# ---------------------------------------------------------------------------
# Shared domain labels
# ---------------------------------------------------------------------------

DOMAIN_LABELS: dict[str, str] = {
    "code": "代码",
    "media": "内容/媒体",
    "design": "视觉设计",
    "data": "数据分析",
}


# ---------------------------------------------------------------------------
# JSON extraction
# ---------------------------------------------------------------------------


def extract_json_object(text: str, context: str = "") -> dict[str, Any]:
    """Extract first JSON object from LLM output.

    Handles markdown fences and nested braces correctly.

    Args:
        text (`str`):
            Raw LLM output.
        context (`str`, optional):
            Label for log messages (e.g. "Planner/code").

    Returns:
        `dict[str, Any]`:
            Parsed dict, or empty dict on failure.
    """
    if not text:
        return {}

    # Step 1: If markdown fence exists, extract content between fences first
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text)
    payload = fence_match.group(1) if fence_match else text

    # Step 2: Find outermost { and } using the LAST } (not first)
    start = payload.find("{")
    end = payload.rfind("}")
    if start < 0 or end <= start:
        if context:
            logger.warning("[%s] No JSON object found in response", context)
        return {}

    candidate = payload[start : end + 1]

    # Step 3: Parse
    try:
        result = json.loads(candidate)
        if isinstance(result, dict):
            return result
        if context:
            logger.warning("[%s] JSON parsed but not a dict: %s", context, type(result))
        return {}
    except json.JSONDecodeError as e:
        if context:
            logger.warning("[%s] JSON parse failed: %s", context, e)
        return {}
