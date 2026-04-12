# backend/src/hivecore_core/ones/_domain_router.py
"""Requirement-level domain routing.

Tags each requirement with a domain (code/media/design/data) using
a single batched LLM call. Falls back to heuristic when possible.
"""
from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from .._logging import logger

if TYPE_CHECKING:
    from ..aa._types import Requirement

VALID_DOMAINS = frozenset(("code", "media", "design", "data"))

_CODE_DOMAIN_HINTS = frozenset((
    "frontend", "backend", "fullstack", "api", "database", "devops",
    "mobile", "qa", "architecture",
))
_MEDIA_DOMAIN_HINTS = frozenset(("content", "copywriting", "editorial"))
_DESIGN_DOMAIN_HINTS = frozenset(("design", "brand", "visual", "illustration"))
_DATA_DOMAIN_HINTS = frozenset(("data", "analytics", "ml", "statistics"))

DOMAIN_TAG_PROMPT = """你是需求分拣员。逐条判断每个需求属于哪个领域。

可选领域：
- code: 需要写代码（网站、API、数据库、CLI 等）
- media: 需要写内容（文案、报告、脚本、文章等）
- design: 需要做视觉设计（logo、海报、UI 稿等）
- data: 需要做数据分析（报表、图表、建模等）

用户总体需求：{utterance}

需求列表：
{req_list}

输出严格 JSON 数组：
[{{"id": "req-x1", "domain": "code"}}]
"""


class DomainRouter:
    """Tag each requirement with a domain via heuristic or LLM."""

    def __init__(self, model: Any = None) -> None:
        self._model = model

    def tag(
        self,
        utterance: str,
        requirements: dict[str, Requirement],
    ) -> dict[str, str]:
        """Return {requirement_id: domain} for all requirements."""
        heuristic = self._heuristic_tag(requirements)
        if heuristic is not None:
            logger.debug("[DomainRouter] Heuristic resolved all to '%s'", next(iter(heuristic.values())))
            return heuristic
        return self._llm_tag(utterance, requirements)

    def _heuristic_tag(self, requirements: dict[str, Requirement]) -> dict[str, str] | None:
        """Try to resolve without LLM. Returns mapping if ALL resolve to same domain."""
        detected: set[str] = set()
        for req in requirements.values():
            req_domains = set(req.domains) if req.domains else set()
            if req_domains & _CODE_DOMAIN_HINTS:
                detected.add("code")
            elif req_domains & _MEDIA_DOMAIN_HINTS:
                detected.add("media")
            elif req_domains & _DESIGN_DOMAIN_HINTS:
                detected.add("design")
            elif req_domains & _DATA_DOMAIN_HINTS:
                detected.add("data")
        if len(detected) == 1:
            domain = detected.pop()
            return {rid: domain for rid in requirements}
        return None

    def _llm_tag(self, utterance: str, requirements: dict[str, Requirement]) -> dict[str, str]:
        """Use LLM to tag domains."""
        if self._model is None:
            logger.warning("[DomainRouter] No model, defaulting all to 'code'")
            return {rid: "code" for rid in requirements}
        req_list = "\n".join(
            f"- {rid}: {req.notes or '(no description)'}"
            for rid, req in requirements.items()
        )
        prompt = DOMAIN_TAG_PROMPT.format(utterance=utterance, req_list=req_list)
        messages = [{"role": "user", "content": prompt}]
        response = self._model(messages)
        text = response.text if hasattr(response, "text") else str(response)
        return self._parse_response(text, set(requirements.keys()))

    def _parse_response(self, text: str, valid_ids: set[str]) -> dict[str, str]:
        """Extract domain tags from LLM response."""
        m = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", text, re.DOTALL)
        payload = m.group(1) if m else text
        start = payload.find("[")
        end = payload.rfind("]")
        if start < 0 or end <= start:
            return {rid: "code" for rid in valid_ids}
        try:
            items = json.loads(payload[start : end + 1])
        except json.JSONDecodeError:
            return {rid: "code" for rid in valid_ids}
        result: dict[str, str] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            rid = item.get("id", "")
            domain = item.get("domain", "code")
            if rid in valid_ids:
                result[rid] = domain if domain in VALID_DOMAINS else "code"
        for rid in valid_ids:
            if rid not in result:
                result[rid] = "code"
        return result
