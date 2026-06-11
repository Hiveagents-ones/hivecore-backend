# -*- coding: utf-8 -*-
"""Delivery Analyzer — LLM-based post-execution delivery manifest generator.

After execution completes, this module analyzes all generated artifacts,
preview sessions, and original requirements to produce a user-facing
delivery manifest.  The manifest uses a two-layer structure:

    deliverables[]  →  items[]

Where each *deliverable* represents a user-visible product (e.g. "Brand
Website", "Market Analysis Report"), and each *item* is a concrete way
to access or interact with that deliverable (link, preview, document,
download, summary).
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Manifest schema version — bump when the structure changes
# ---------------------------------------------------------------------------
MANIFEST_VERSION = 1

# ---------------------------------------------------------------------------
# LLM tool definition for structured output
# ---------------------------------------------------------------------------
_DELIVERY_ANALYSIS_TOOL = {
    "name": "delivery_manifest",
    "description": (
        "Analyze execution artifacts and generate a user-facing delivery "
        "manifest.  Each deliverable is a product the user asked for; each "
        "item is an access method (link, preview, document, download, "
        "summary)."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "deliverables": {
                "type": "array",
                "description": "User-facing deliverables, ordered by importance.",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {
                            "type": "string",
                            "description": "Short title for this deliverable (2-10 chars).",
                        },
                        "description": {
                            "type": "string",
                            "description": "One-line description (10-50 chars).",
                        },
                        "items": {
                            "type": "array",
                            "description": "Access methods for this deliverable.",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "label": {
                                        "type": "string",
                                        "description": "Button/action label.",
                                    },
                                    "type": {
                                        "type": "string",
                                        "enum": [
                                            "link",
                                            "preview",
                                            "document",
                                            "download",
                                            "summary",
                                        ],
                                        "description": (
                                            "link=live URL; preview=embeddable file; "
                                            "document=readable doc; download=file pack; "
                                            "summary=inline text."
                                        ),
                                    },
                                    "artifact_id": {
                                        "type": "string",
                                        "description": "UUID of the primary artifact (for preview/document).",
                                    },
                                    "artifact_ids": {
                                        "type": "array",
                                        "items": {"type": "string"},
                                        "description": "UUIDs of related artifacts (for download).",
                                    },
                                    "content": {
                                        "type": "string",
                                        "description": "Inline markdown content (for summary type).",
                                    },
                                },
                                "required": ["label", "type"],
                            },
                        },
                        "matched_deliverable": {
                            "type": "string",
                            "description": (
                                "Which expected deliverable from the project plan "
                                "this matches (exact name or empty)."
                            ),
                        },
                    },
                    "required": ["title", "description", "items"],
                },
            },
            "covered": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Names of expected deliverables that are covered.",
            },
            "missing": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Names of expected deliverables that are NOT covered.",
            },
        },
        "required": ["deliverables", "covered", "missing"],
    },
}

# OpenAI-compatible function-calling format
_OPENAI_DELIVERY_ANALYSIS_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": _DELIVERY_ANALYSIS_TOOL["name"],
            "description": _DELIVERY_ANALYSIS_TOOL["description"],
            "parameters": _DELIVERY_ANALYSIS_TOOL["input_schema"],
        },
    }
]


def _build_system_prompt() -> str:
    """Build system prompt for delivery analysis."""
    return (
        "你是一个交付分析专家。执行已完成，你需要从用户视角分析实际产出，"
        "生成面向用户的交付物清单。\n\n"
        "## 规则\n"
        "1. 每个 deliverable 必须是用户能直接理解和使用的产品/成果\n"
        "2. 选择最直观的展示方式：\n"
        "   - link: 已部署可访问的网站/服务\n"
        "   - preview: 可内嵌展示的内容（HTML/图片/PDF）\n"
        "   - document: 报告/方案/Markdown 文档\n"
        "   - download: 代码包/资源包（多个文件打包）\n"
        "   - summary: 分析结论/使用说明（内联 Markdown 文本）\n"
        "3. 不要把技术辅助文件（config、test、package.json、node_modules）"
        "作为独立 deliverable\n"
        "4. 相关文件归到同一个 deliverable 下\n"
        "5. 引用 artifact 时必须使用 artifact 列表中的真实 id\n"
        "6. 如果有可访问的预览 URL，优先使用 link 类型\n"
        "7. 一个 deliverable 可以有多个 item（例如：既可预览又可下载）\n"
        "8. 复杂项目（独立站等）应拆分为多个 deliverable（前端、后台、API 等）\n"
    )


def _build_user_prompt(
    requirement_text: str,
    artifact_type: str,
    artifacts: list[dict],
    preview_info: dict | None,
    expected_deliverables: list[dict],
) -> str:
    """Build the user message containing all context for analysis."""
    parts: list[str] = []

    parts.append(f"## 用户原始需求\n{requirement_text}\n")
    parts.append(f"## 项目类型\n{artifact_type or '未指定'}\n")

    if expected_deliverables:
        lines = ["## 预期交付物（对话阶段生成，仅供参考）"]
        for d in expected_deliverables:
            name = d.get("name", "")
            fmt = d.get("format", "")
            desc = d.get("description", "")
            lines.append(f"- {name} ({fmt}): {desc}")
        parts.append("\n".join(lines) + "\n")

    # Artifact list (compact)
    lines = [
        "## 实际生成的文件",
        "| id | file_path | type | language | size |",
        "|---|---|---|---|---|",
    ]
    for a in artifacts:
        size_kb = round(a["size_bytes"] / 1024, 1) if a["size_bytes"] else 0
        lines.append(
            f"| {a['id']} | {a['file_path']} | {a['artifact_type']} "
            f"| {a['language']} | {size_kb}KB |"
        )
    parts.append("\n".join(lines) + "\n")

    if preview_info:
        parts.append(
            "## 预览状态\n"
            f"- status: {preview_info.get('status')}\n"
            f"- preview_type: {preview_info.get('preview_type')}\n"
            f"- preview_url: {preview_info.get('preview_url', 'N/A')}\n"
            f"- entry_files: {preview_info.get('entry_files', [])}\n"
        )

    parts.append(
        "请调用 delivery_manifest 工具，生成面向用户的交付物清单。"
    )

    return "\n".join(parts)


class DeliveryAnalyzer:
    """Analyze execution output and generate user-facing delivery manifest.

    Usage::

        analyzer = DeliveryAnalyzer()
        manifest = analyzer.analyze(execution_round)
        execution_round.delivery_manifest = manifest
        execution_round.save(update_fields=['delivery_manifest'])
    """

    def __init__(self) -> None:
        self._client = None
        self._provider: str = ""
        self._model: str = ""

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def analyze(self, execution_round) -> dict[str, Any]:
        """Analyze an execution round and return a delivery manifest.

        Args:
            execution_round: ExecutionRound model instance (with
                project, artifacts, preview_session loaded).

        Returns:
            `dict[str, Any]`:
                The delivery manifest dict, ready to store in
                ``execution_round.delivery_manifest``.
        """
        t0 = time.monotonic()

        # 1. Collect context
        artifacts = self._collect_artifacts(execution_round)
        preview_info = self._collect_preview(execution_round)
        project = execution_round.project
        expected = getattr(project, "deliverables", None) or []
        requirement_text = execution_round.requirement_text or ""
        artifact_type = getattr(project, "artifact_type", "") or ""

        if not artifacts:
            logger.info(
                "[DeliveryAnalyzer] No artifacts for round %s, returning empty manifest",
                execution_round.id,
            )
            return self._empty_manifest("no_artifacts")

        # 2. Call LLM
        try:
            llm_result = self._call_llm(
                requirement_text=requirement_text,
                artifact_type=artifact_type,
                artifacts=artifacts,
                preview_info=preview_info,
                expected_deliverables=expected,
            )
        except Exception as exc:
            logger.exception(
                "[DeliveryAnalyzer] LLM call failed for round %s: %s",
                execution_round.id,
                exc,
            )
            return self._empty_manifest("llm_error", str(exc))

        # 3. Post-process: enrich URLs, assign IDs
        manifest = self._build_manifest(
            llm_result, artifacts, preview_info,
        )

        elapsed = time.monotonic() - t0
        logger.info(
            "[DeliveryAnalyzer] Generated manifest for round %s: "
            "%d deliverables in %.1fs",
            execution_round.id,
            len(manifest.get("deliverables", [])),
            elapsed,
        )
        return manifest

    # ------------------------------------------------------------------
    # Data collection
    # ------------------------------------------------------------------

    def _collect_artifacts(self, execution_round) -> list[dict]:
        """Collect artifact metadata from DB."""
        return list(
            execution_round.artifacts.values(
                "id", "file_path", "file_name", "artifact_type",
                "language", "size_bytes", "s3_key",
            )
        )

    def _collect_preview(self, execution_round) -> dict | None:
        """Collect preview session info if available."""
        session = getattr(execution_round, "preview_session", None)
        if session is None:
            return None
        return {
            "status": session.status,
            "preview_type": session.preview_type,
            "preview_url": session.preview_url,
            "entry_files": session.preview_config.get("entry_files", [])
            if session.preview_config
            else [],
        }

    # ------------------------------------------------------------------
    # LLM interaction
    # ------------------------------------------------------------------

    def _get_client(self):
        """Lazy-load LLM client using centralized config."""
        if self._client is not None:
            return self._client, self._provider

        from agentscope.scripts._llm_config import get_agent_llm_config

        cfg = get_agent_llm_config(purpose="delivery_analyzer")
        provider = cfg["provider"]
        api_key = cfg["api_key"]
        base_url = cfg["base_url"]
        model = cfg["model"]

        if not api_key:
            raise RuntimeError("AGENT_LLM_API_KEY not configured")

        if provider in ("zhipu-anthropic", "minimax", "anthropic", "siliconflow", "dashscope"):
            from anthropic import Anthropic

            if provider == "minimax":
                self._client = Anthropic(auth_token=api_key, base_url=base_url)
            else:
                self._client = Anthropic(api_key=api_key, base_url=base_url)
        elif provider in ("openai",):
            from openai import OpenAI

            self._client = OpenAI(api_key=api_key, base_url=base_url)
        else:
            raise RuntimeError(f"Unsupported LLM provider: {provider}")

        self._provider = provider
        self._model = model
        return self._client, self._provider

    def _call_llm(
        self,
        requirement_text: str,
        artifact_type: str,
        artifacts: list[dict],
        preview_info: dict | None,
        expected_deliverables: list[dict],
    ) -> dict[str, Any]:
        """Call LLM with tool use to get structured delivery analysis."""
        client, provider = self._get_client()
        system_prompt = _build_system_prompt()
        user_prompt = _build_user_prompt(
            requirement_text=requirement_text,
            artifact_type=artifact_type,
            artifacts=artifacts,
            preview_info=preview_info,
            expected_deliverables=expected_deliverables,
        )

        if provider in ("zhipu-anthropic", "minimax", "anthropic", "siliconflow", "dashscope"):
            return self._call_anthropic(client, system_prompt, user_prompt)
        else:
            return self._call_openai(client, system_prompt, user_prompt)

    def _call_anthropic(
        self, client, system_prompt: str, user_prompt: str,
    ) -> dict[str, Any]:
        """Call Anthropic-compatible API with tool use.

        Explicitly disables thinking/extended-thinking so that
        tool_choice={"type":"any"} is accepted by all providers
        (e.g. Zhipu GLM-4.7 rejects tool_choice in thinking mode).
        """
        response = client.messages.create(
            model=self._model,
            system=system_prompt,
            messages=[{"role": "user", "content": user_prompt}],
            max_tokens=4096,
            tools=[_DELIVERY_ANALYSIS_TOOL],
            tool_choice={"type": "any"},
            thinking={"type": "disabled"},
        )

        for block in response.content:
            if block.type == "tool_use" and block.name == "delivery_manifest":
                return block.input

        # Fallback: try to extract JSON from text
        return self._extract_json_fallback(response)

    def _call_openai(
        self, client, system_prompt: str, user_prompt: str,
    ) -> dict[str, Any]:
        """Call OpenAI-compatible API with function calling."""
        response = client.chat.completions.create(
            model=self._model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            max_tokens=4096,
            tools=_OPENAI_DELIVERY_ANALYSIS_TOOLS,
            tool_choice={
                "type": "function",
                "function": {"name": "delivery_manifest"},
            },
        )

        choice = response.choices[0]
        if choice.message.tool_calls:
            call = choice.message.tool_calls[0]
            return json.loads(call.function.arguments)

        # Fallback
        if choice.message.content:
            return self._parse_json_from_text(choice.message.content)

        raise RuntimeError("No tool_calls or content in OpenAI response")

    def _extract_json_fallback(self, response) -> dict[str, Any]:
        """Try to extract JSON from text blocks when tool use fails."""
        for block in response.content:
            if hasattr(block, "text") and block.text:
                return self._parse_json_from_text(block.text)
        raise RuntimeError("No usable content in LLM response")

    @staticmethod
    def _parse_json_from_text(text: str) -> dict[str, Any]:
        """Extract JSON from text (possibly wrapped in ```json ... ```)."""
        # Try direct parse
        text = text.strip()
        if text.startswith("{"):
            return json.loads(text)

        # Try ```json block
        import re
        match = re.search(r"```(?:json)?\s*\n?(.*?)\n?```", text, re.DOTALL)
        if match:
            return json.loads(match.group(1).strip())

        raise RuntimeError(f"Cannot parse JSON from LLM response: {text[:200]}")

    # ------------------------------------------------------------------
    # Post-processing
    # ------------------------------------------------------------------

    def _build_manifest(
        self,
        llm_result: dict[str, Any],
        artifacts: list[dict],
        preview_info: dict | None,
    ) -> dict[str, Any]:
        """Build the final manifest from LLM output.

        Enriches with CDN URLs, assigns stable IDs, and computes stats.
        """
        deliverables = llm_result.get("deliverables", [])
        artifact_map = {str(a["id"]): a for a in artifacts}
        referenced_ids: set[str] = set()

        for idx, d in enumerate(deliverables):
            d["id"] = f"d{idx}"
            d["sort_order"] = idx

            for item in d.get("items", []):
                # Enrich link items with preview URL
                if item["type"] == "link" and not item.get("url"):
                    if preview_info and preview_info.get("preview_url"):
                        item["url"] = preview_info["preview_url"]

                # Enrich preview/document items with CDN URL
                aid = item.get("artifact_id")
                if aid and aid in artifact_map:
                    referenced_ids.add(aid)
                    s3_key = artifact_map[aid].get("s3_key")
                    if s3_key and not item.get("url"):
                        item["url"] = self._get_cdn_url(s3_key)

                # Track referenced artifacts
                for aid in item.get("artifact_ids", []):
                    if aid in artifact_map:
                        referenced_ids.add(str(aid))

        return {
            "version": MANIFEST_VERSION,
            "status": "analyzed",
            "analyzed_at": _now_iso(),
            "deliverables": deliverables,
            "expected": [
                d.get("name", "") for d in
                (llm_result.get("_expected_raw", []) or [])
            ] if "_expected_raw" in llm_result else
            llm_result.get("covered", []) + llm_result.get("missing", []),
            "covered": llm_result.get("covered", []),
            "missing": llm_result.get("missing", []),
            "total_artifacts": len(artifacts),
            "referenced_artifact_ids": sorted(referenced_ids),
        }

    @staticmethod
    def _get_cdn_url(s3_key: str) -> str | None:
        """Get CloudFront CDN URL for an S3 key."""
        try:
            from execution.storage import get_cloudfront_url
            return get_cloudfront_url(s3_key)
        except Exception:
            return None

    @staticmethod
    def _empty_manifest(reason: str, detail: str = "") -> dict[str, Any]:
        """Return an empty/failed manifest."""
        return {
            "version": MANIFEST_VERSION,
            "status": "failed" if "error" in reason else "empty",
            "analyzed_at": _now_iso(),
            "failure_reason": reason,
            "failure_detail": detail,
            "deliverables": [],
            "expected": [],
            "covered": [],
            "missing": [],
            "total_artifacts": 0,
            "referenced_artifact_ids": [],
        }


def _now_iso() -> str:
    """Return current UTC time in ISO 8601 format."""
    from django.utils import timezone
    return timezone.now().isoformat()
