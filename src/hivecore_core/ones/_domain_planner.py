"""Domain Planner (中书) — per-domain blueprint generation.

Uses 4 prompt presets (code/media/design/data) to produce structured
Blueprint objects via an LLM call.
"""
from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from .._logging import logger
from ._blueprint_types import Blueprint

if TYPE_CHECKING:
    from ..aa._types import Requirement

# ---------------------------------------------------------------------------
# Prompt templates
# ---------------------------------------------------------------------------

_CODE_PROMPT = """你是一位软件架构师，负责制定编程任务的详细蓝图。

用户总体需求：{utterance}

需求列表：
{req_list}

请将上述需求拆分为不重叠的工作单元（fragments），每个 fragment 只分配给一名角色。

可用角色：frontend_dev, backend_dev, fullstack_dev, ui_designer, qa_engineer, devops

重要：
- cross_domain_inputs: 本模块**依赖其他域**提供的内容（如设计稿、品牌色、logo 文件、内容文案等）。如有依赖，必须填写具体描述，例如 "设计域提供的品牌色值和 logo SVG 文件"。
- cross_domain_outputs: 本模块**向其他域**输出的内容（如部署 URL、API 接口文档等）。
- 若本项目同时有 design/media 域，code 域通常需要引用设计稿、logo、文案，请在 cross_domain_inputs 中明确填写。

输出严格 JSON 对象：
{{
  "domain": "code",
  "tech_stack": {{"frontend": "...", "backend": "...", "infra": "..."}},
  "fragments": [
    {{
      "fragment_id": "code-1",
      "title": "简短标题",
      "description": "详细描述",
      "required_role": "backend_dev",
      "acceptance": "验收标准",
      "files_touched": ["src/api.py", "tests/test_api.py"]
    }}
  ],
  "integration": "如何整合各 fragment",
  "dependencies": [{{"from": "code-1", "to": "code-2", "reason": "原因"}}],
  "cross_domain_inputs": ["设计域提供的品牌色值、logo SVG 和设计规范"],
  "cross_domain_outputs": ["部署 URL", "API 文档"]
}}
{feedback_section}"""

_MEDIA_PROMPT = """你是一位内容策划总监，负责制定内容创作任务的详细蓝图。

用户总体需求：{utterance}

需求列表：
{req_list}

请将上述需求拆分为不重叠的工作单元（fragments），每个 fragment 只分配给一名角色。

可用角色：content_writer, copywriter, researcher, fact_checker, editor

重要：
- cross_domain_inputs: 本模块**依赖其他域**提供的内容（如品牌定位、设计规范、产品信息等）。如有依赖，必须填写具体描述。
- cross_domain_outputs: 本模块**向其他域**输出的内容（如最终文案、SEO 摘要等）。
- 若本项目同时有 design/code 域，media 域通常依赖品牌设计信息，请在 cross_domain_inputs 中填写。

输出严格 JSON 对象：
{{
  "domain": "media",
  "tone": "内容风格/语气",
  "fragments": [
    {{
      "fragment_id": "media-1",
      "title": "简短标题",
      "description": "详细描述",
      "required_role": "content_writer",
      "acceptance": "验收标准",
      "word_count": 1000
    }}
  ],
  "integration": "如何整合各 fragment",
  "dependencies": [{{"from": "media-1", "to": "media-2", "reason": "原因"}}],
  "cross_domain_inputs": ["设计域提供的品牌调性和视觉规范"],
  "cross_domain_outputs": ["最终文案", "SEO 摘要"]
}}
{feedback_section}"""

_DESIGN_PROMPT = """你是一位创意总监，负责制定视觉设计任务的详细蓝图。

用户总体需求：{utterance}

需求列表：
{req_list}

请将上述需求拆分为不重叠的工作单元（fragments），每个 fragment 只分配给一名角色。

可用角色：graphic_designer, ui_designer, brand_strategist

重要：
- cross_domain_inputs: 本模块**依赖其他域**提供的内容（如产品需求文档、内容大纲等）。如有依赖，必须填写具体描述。
- cross_domain_outputs: 本模块**向其他域**输出的内容（如品牌色值、logo 文件、设计规范、组件库等）。
- 设计域通常会向 code 域输出设计稿、品牌色、logo 等资产，请在 cross_domain_outputs 中明确填写。

输出严格 JSON 对象：
{{
  "domain": "design",
  "brand_guidelines": "品牌规范说明",
  "fragments": [
    {{
      "fragment_id": "design-1",
      "title": "简短标题",
      "description": "详细描述",
      "required_role": "graphic_designer",
      "acceptance": "验收标准",
      "deliverable_format": "PNG/SVG/Figma"
    }}
  ],
  "integration": "如何整合各 fragment",
  "dependencies": [{{"from": "design-1", "to": "design-2", "reason": "原因"}}],
  "cross_domain_inputs": [],
  "cross_domain_outputs": ["品牌色值和设计规范文档", "logo SVG/PNG 文件", "设计稿标注文档"]
}}
{feedback_section}"""

_DATA_PROMPT = """你是一位数据科学主管，负责制定数据分析任务的详细蓝图。

用户总体需求：{utterance}

需求列表：
{req_list}

请将上述需求拆分为不重叠的工作单元（fragments），每个 fragment 只分配给一名角色。

可用角色：data_analyst, researcher

输出严格 JSON 对象：
{{
  "domain": "data",
  "data_sources": ["数据来源列表"],
  "fragments": [
    {{
      "fragment_id": "data-1",
      "title": "简短标题",
      "description": "详细描述",
      "required_role": "data_analyst",
      "acceptance": "验收标准",
      "data_source": "数据来源说明"
    }}
  ],
  "integration": "如何整合各 fragment",
  "dependencies": [{{"from": "data-1", "to": "data-2", "reason": "原因"}}],
  "cross_domain_inputs": [],
  "cross_domain_outputs": ["分析报告", "可视化图表"]
}}
{feedback_section}"""

_DOMAIN_PROMPTS: dict[str, str] = {
    "code": _CODE_PROMPT,
    "media": _MEDIA_PROMPT,
    "design": _DESIGN_PROMPT,
    "data": _DATA_PROMPT,
}

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _extract_json(text: str) -> dict[str, Any]:
    """Parse JSON from LLM output, handling markdown fences.

    Args:
        text (`str`):
            Raw LLM response text, possibly containing markdown code fences.

    Returns:
        `dict[str, Any]`:
            Parsed JSON dict, or empty dict on failure.
    """
    # Strip markdown fences
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if m:
        payload = m.group(1)
    else:
        # Find the outermost {...}
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            return {}
        payload = text[start : end + 1]

    try:
        return json.loads(payload)
    except json.JSONDecodeError:
        logger.warning("[DomainPlanner] JSON parse failed, returning empty dict")
        return {}


# ---------------------------------------------------------------------------
# DomainPlanner
# ---------------------------------------------------------------------------


class DomainPlanner:
    """Per-domain blueprint generator (中书).

    Sends a domain-specific prompt to the LLM and parses the response
    into a Blueprint object.
    """

    def __init__(self, model: Any = None) -> None:
        """Initialise the planner.

        Args:
            model (`Any`, optional):
                Callable LLM model. Accepts a list of message dicts and
                returns an object with a `.text` attribute. If None, an
                empty Blueprint is returned on every call.
        """
        self._model = model

    def plan(
        self,
        domain: str,
        utterance: str,
        requirements: dict[str, "Requirement"],
        feedback: str | None = None,
    ) -> Blueprint:
        """Generate a Blueprint for a single domain.

        Args:
            domain (`str`):
                Target domain: one of ``code``, ``media``, ``design``, ``data``.
            utterance (`str`):
                The user's original request text.
            requirements (`dict[str, Requirement]`):
                Requirement objects keyed by requirement ID.
            feedback (`str | None`, optional):
                Rejection feedback from the reviewer (门下). When provided
                it is appended to the prompt so the LLM can revise the plan.

        Returns:
            `Blueprint`:
                Structured blueprint with fragments tagged with the domain.
        """
        if self._model is None:
            logger.warning("[DomainPlanner] No model configured, returning empty Blueprint")
            return Blueprint(domain=domain)

        template = _DOMAIN_PROMPTS.get(domain, _CODE_PROMPT)

        req_list = "\n".join(
            f"- {rid}: {req.notes or '(no description)'}"
            for rid, req in requirements.items()
        )

        feedback_section = (
            f"\n【审查反馈，请根据以下意见修改方案】\n{feedback}"
            if feedback
            else ""
        )

        prompt = template.format(
            utterance=utterance,
            req_list=req_list,
            feedback_section=feedback_section,
        )

        messages = [{"role": "user", "content": prompt}]
        response = self._model(messages)
        text = response.text if hasattr(response, "text") else str(response)

        raw = _extract_json(text)
        if not raw:
            logger.warning("[DomainPlanner] Empty parse result for domain '%s'", domain)
            return Blueprint(domain=domain)

        bp = Blueprint.from_dict(raw)
        bp.domain = domain
        for frag in bp.fragments:
            frag.domain = domain

        logger.debug(
            "[DomainPlanner] domain=%s fragments=%d",
            domain,
            len(bp.fragments),
        )
        return bp
