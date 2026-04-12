"""Domain Reviewer (门下) — per-domain blueprint audit with round-aware escalation.

Round 1: Full review across 7 dimensions; any fail → rejected.
Round 2: Strict escalation — only "deliverable completely unusable" level defects
         can fail; all other improvements downgrade to warn.
"""
from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from .._logging import logger
from ._blueprint_types import Blueprint, ReviewResult

if TYPE_CHECKING:
    from ..aa._types import Requirement

# ---------------------------------------------------------------------------
# Domain labels
# ---------------------------------------------------------------------------

_DOMAIN_LABELS: dict[str, str] = {
    "code": "代码",
    "media": "内容/媒体",
    "design": "视觉设计",
    "data": "数据分析",
}

# ---------------------------------------------------------------------------
# Prompt templates
# ---------------------------------------------------------------------------

_REVIEW_PROMPT = """你是一位严格的蓝图审查官（门下），负责审查{domain_label}领域的工作蓝图。

用户总体需求：{utterance}

需求列表：
{req_list}

待审查蓝图：
```json
{blueprint_json}
```

请从以下 7 个维度逐一评估，每个维度给出 pass / warn / fail 之一，并附简短说明：

1. **completeness**（完整性）：所有需求是否都被 fragment 覆盖？
2. **non_overlapping**（无重叠）：各 fragment 的工作范围是否有重叠？
3. **granularity**（粒度）：fragment 粒度是否合理（既不过细也不过粗）？
4. **integration_clear**（整合清晰）：integration 字段是否清晰描述了如何整合？
5. **executable_acceptance**（可执行验收）：每个 fragment 的 acceptance 标准是否可量化、可验证？
6. **role_fit**（角色匹配）：required_role 是否与 fragment 的工作内容匹配？
7. **cross_domain_interface**（跨域接口）：cross_domain_inputs/outputs 是否清晰描述了跨域依赖？

审查规则：
- 任何维度出现 fail → approved 为 false
- 有改进空间但不影响执行 → warn
- 完全符合预期 → pass

输出严格 JSON 对象（不含 markdown 围栏）：
{{
  "approved": true/false,
  "checks": {{
    "completeness": {{"status": "pass|warn|fail", "note": "说明"}},
    "non_overlapping": {{"status": "pass|warn|fail", "note": "说明"}},
    "granularity": {{"status": "pass|warn|fail", "note": "说明"}},
    "integration_clear": {{"status": "pass|warn|fail", "note": "说明"}},
    "executable_acceptance": {{"status": "pass|warn|fail", "note": "说明"}},
    "role_fit": {{"status": "pass|warn|fail", "note": "说明"}},
    "cross_domain_interface": {{"status": "pass|warn|fail", "note": "说明"}}
  }},
  "feedback_to_zhongshu": "若 approved=false，给出修改建议；否则填 null"
}}"""

_V2_EXTRA = """
## ⚠️ 第 2 轮审查（修订稿）
你在第 1 轮封驳了以下问题：
{v1_feedback}

中书已按你的意见修改。本轮审查规则不同于第 1 轮：
- 只有「交付物完全无法使用」级别的缺陷才能 fail
- 已修复的问题标记为 pass
- 新发现的改进空间一律降为 warn，不得 fail
- 你的职责是"确认修复到位 + 标记遗留 warning"，不是从零重审"""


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
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if m:
        payload = m.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            return {}
        payload = text[start : end + 1]

    try:
        return json.loads(payload)
    except json.JSONDecodeError:
        logger.warning("[DomainReviewer] JSON parse failed, returning empty dict")
        return {}


def _serialize_blueprint(blueprint: Blueprint) -> str:
    """Serialize a Blueprint to a compact JSON string for prompt injection.

    Args:
        blueprint (`Blueprint`):
            The Blueprint to serialize.

    Returns:
        `str`:
            JSON string representation.
    """
    fragments_data = [
        {
            "fragment_id": f.fragment_id,
            "title": f.title,
            "description": f.description,
            "required_role": f.required_role,
            "acceptance": f.acceptance,
            **({"files_touched": f.files_touched} if f.files_touched else {}),
            **({"word_count": f.word_count} if f.word_count else {}),
            **({"deliverable_format": f.deliverable_format} if f.deliverable_format else {}),
            **({"data_source": f.data_source} if f.data_source else {}),
        }
        for f in blueprint.fragments
    ]

    data: dict[str, Any] = {
        "domain": blueprint.domain,
        "fragments": fragments_data,
        "integration": blueprint.integration,
    }
    if blueprint.dependencies:
        data["dependencies"] = [
            {"from": src, "to": dst} for src, dst in blueprint.dependencies
        ]
    if blueprint.cross_domain_inputs:
        data["cross_domain_inputs"] = blueprint.cross_domain_inputs
    if blueprint.cross_domain_outputs:
        data["cross_domain_outputs"] = blueprint.cross_domain_outputs

    return json.dumps(data, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# DomainReviewer
# ---------------------------------------------------------------------------


class DomainReviewer:
    """Per-domain blueprint auditor (门下).

    Reviews a Blueprint across 7 dimensions and returns a ReviewResult.
    Supports round-aware escalation: on round 2 (v1_feedback provided),
    only critical defects can result in fail.
    """

    def __init__(self, model: Any = None) -> None:
        """Initialise the reviewer.

        Args:
            model (`Any`, optional):
                Callable LLM model. Accepts a list of message dicts and
                returns an object with a `.text` attribute. If None, a
                default approved ReviewResult is returned on every call.
        """
        self._model = model

    def review(
        self,
        domain: str,
        utterance: str,
        requirements: dict[str, "Requirement"],
        blueprint: Blueprint,
        v1_feedback: str | None = None,
    ) -> ReviewResult:
        """Audit a Blueprint for a single domain.

        Args:
            domain (`str`):
                Target domain: one of ``code``, ``media``, ``design``, ``data``.
            utterance (`str`):
                The user's original request text.
            requirements (`dict[str, Requirement]`):
                Requirement objects keyed by requirement ID.
            blueprint (`Blueprint`):
                The Blueprint produced by the domain Planner to review.
            v1_feedback (`str | None`, optional):
                Feedback from round 1 review. When provided, round 2 rules
                apply: only critical defects can fail; improvements → warn.

        Returns:
            `ReviewResult`:
                Structured review result with per-dimension checks and overall
                approval status.
        """
        if self._model is None:
            logger.warning("[DomainReviewer] No model configured, returning approved ReviewResult")
            return ReviewResult(approved=True)

        domain_label = _DOMAIN_LABELS.get(domain, domain)

        req_list = "\n".join(
            f"- {rid}: {req.notes or '(no description)'}"
            for rid, req in requirements.items()
        )

        blueprint_json = _serialize_blueprint(blueprint)

        prompt = _REVIEW_PROMPT.format(
            domain_label=domain_label,
            utterance=utterance,
            req_list=req_list,
            blueprint_json=blueprint_json,
        )

        if v1_feedback:
            prompt += _V2_EXTRA.format(v1_feedback=v1_feedback)

        messages = [{"role": "user", "content": prompt}]
        response = self._model(messages)
        text = response.text if hasattr(response, "text") else str(response)

        raw = _extract_json(text)
        if not raw:
            logger.warning(
                "[DomainReviewer] Empty parse result for domain '%s', defaulting to approved",
                domain,
            )
            return ReviewResult(approved=True)

        # Map feedback_to_zhongshu → feedback for ReviewResult.from_dict
        if "feedback_to_zhongshu" in raw and "feedback" not in raw:
            raw["feedback"] = raw["feedback_to_zhongshu"] or ""

        result = ReviewResult.from_dict(raw)

        logger.debug(
            "[DomainReviewer] domain=%s approved=%s fails=%d",
            domain,
            result.approved,
            sum(1 for c in result.checks.values() if c.status == "fail"),
        )
        return result
