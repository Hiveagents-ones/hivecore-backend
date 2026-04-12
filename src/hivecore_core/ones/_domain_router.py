"""Requirement-level domain routing.

Tags each requirement with a domain (code/media/design/data) using
a single batched LLM call. No heuristic — all routing decisions are
made by the LLM based on requirement text.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .._logging import logger
from ._llm_utils import extract_json_array

if TYPE_CHECKING:
    from ..aa._types import Requirement

VALID_DOMAINS = frozenset(("code", "media", "design", "data"))

DOMAIN_TAG_PROMPT = """你是需求分拣员。逐条判断每个需求属于哪个领域。

可选领域：
- code: 需要写代码（网站、API、数据库、CLI 等）
- media: 需要写内容（文案、报告、脚本、文章等）
- design: 需要做视觉设计（logo、海报、UI 稿、设计规范、色板、空状态插画等）
- data: 需要做数据分析（报表、图表、建模等）

注意：
- "UI 设计规范"、"配色方案"、"空状态设计"、"视觉风格定义" 属于 design，不是 code
- "实现页面/组件/功能" 属于 code，即使涉及 UI 交互
- 一个需求只能属于一个领域

用户总体需求：{utterance}

需求列表：
{req_list}

输出严格 JSON 数组：
[{{"id": "req-x1", "domain": "code"}}]
"""


class DomainRouter:
    """Tag each requirement with a domain via LLM."""

    def __init__(self, model: Any = None) -> None:
        self._model = model

    def tag(
        self,
        utterance: str,
        requirements: dict[str, Requirement],
    ) -> dict[str, str]:
        """Return {requirement_id: domain} for all requirements.

        Args:
            utterance (`str`):
                Original user request.
            requirements (`dict[str, Requirement]`):
                Map of requirement IDs to Requirement objects.

        Returns:
            `dict[str, str]`:
                Mapping from requirement ID to domain string.
        """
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
        result = self._parse_response(text, set(requirements.keys()))
        logger.info("[DomainRouter] Tagged %d reqs: %s", len(result), result)
        return result

    def _parse_response(self, text: str, valid_ids: set[str]) -> dict[str, str]:
        """Extract domain tags from LLM response."""
        items = extract_json_array(text, "DomainRouter")
        if not items:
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
