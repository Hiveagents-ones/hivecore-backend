# -*- coding: utf-8 -*-
"""LLM-driven requirement resolver with APO-optimizable prompt.

Replaces the pure rule-based ``_infer_tags`` approach with an LLM call
that extracts structured requirement information from a user utterance.
Falls back to a caller-provided rule-based resolver when the LLM is
unavailable or returns unparseable output.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Callable, TYPE_CHECKING

if TYPE_CHECKING:
    from ..aa._types import Requirement

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Default prompt template (registered into PromptRegistry on import)
# ---------------------------------------------------------------------------

REQUIREMENT_ANALYSIS_PROMPT = '''你是一个专业的需求分析师。根据用户描述，提取结构化的需求信息。

## 用户需求描述
{utterance}

## 任务
从用户描述中提取以下信息，输出 JSON 格式。如果某个字段无法从描述中推断，使用空列表。

### 字段说明
- **requirements**: 需求列表，每个需求包含：
  - **id**: 唯一标识符，格式为 "req-1", "req-2" 等
  - **title**: 需求简要标题
  - **description**: 需求详细描述
  - **tags**: 技术标签列表，从以下类别中选择适用的：
    - 前端：frontend, react, vue, angular, html, css, javascript, typescript, tailwind, nextjs, mobile
    - 后端：backend, fastapi, django, flask, express, nestjs, spring, gin, rails, laravel
    - 数据库：database, mysql, postgres, mongodb, redis, sqlite, elasticsearch
    - 测试：testing, pytest, jest, cypress, playwright, e2e
    - 部署：deployment, docker, kubernetes, cicd, aws, azure, gcp
    - 设计：design, figma, prototype, wireframe, ux
    - 安全：security, authentication, authorization, encryption, oauth, jwt
  - **tools**: 可能需要的工具列表（如 docker, npm, pip 等）
  - **domains**: 领域标签列表（frontend, backend, database, testing, design, deployment, security）
  - **languages**: 编程语言列表（python, javascript, typescript, go, rust, java 等）
  - **notes**: 补充说明

### 分析原则
1. 从用户描述中推断尽可能多的结构化信息
2. 一个用户需求可能包含多个子需求（如前端+后端）
3. tags 应该具体到技术栈（如 react, fastapi），domains 是更高层的分类
4. 如果用户没有指定具体技术栈，根据需求类型推断合理的默认选择

输出JSON格式：
```json
{{
  "requirements": [
    {{
      "id": "req-1",
      "title": "需求标题",
      "description": "需求描述",
      "tags": ["tag1", "tag2"],
      "tools": ["tool1"],
      "domains": ["frontend", "backend"],
      "languages": ["python", "javascript"],
      "notes": "补充说明"
    }}
  ],
  "summary": "需求概述",
  "complexity": "low/medium/high"
}}
```
'''


def _register_prompt() -> None:
    """Register the requirement analysis prompt in the global registry."""
    try:
        from ._prompt_registry import get_prompt_registry

        registry = get_prompt_registry()
        # Only overwrite the placeholder if it's still empty
        current = registry.get("requirement.analysis")
        if not current:
            registry.register(
                "requirement.analysis",
                REQUIREMENT_ANALYSIS_PROMPT,
                source="default",
            )
    except Exception:  # pragma: no cover
        pass


# Auto-register on module import
_register_prompt()


class LLMRequirementResolver:
    """LLM-driven requirement resolver with automatic fallback.

    Calls an LLM to extract structured requirements from a user utterance.
    If the LLM call fails or produces unparseable output, automatically
    falls back to the provided rule-based resolver.

    The ``resolve_sync`` method maintains the same signature as
    ``RequirementResolver = Callable[[str], dict[str, Requirement]]``.

    Args:
        model: LLM model instance (ChatModelBase or compatible).
        prompt_registry: Optional PromptRegistry for APO-managed prompts.
        fallback_resolver: Optional fallback callable with RequirementResolver
            signature.  Used when LLM fails or output cannot be parsed.

    Example:
        >>> resolver = LLMRequirementResolver(
        ...     model=llm,
        ...     fallback_resolver=rule_based_resolver,
        ... )
        >>> requirements = resolver.resolve_sync("做一个展示新品发布的单页网站")
    """

    def __init__(
        self,
        model: Any,
        prompt_registry: "Any | None" = None,
        fallback_resolver: "Callable[[str], dict[str, Requirement]] | None" = None,
    ) -> None:
        self._model = model
        self._prompt_registry = prompt_registry
        self._fallback_resolver = fallback_resolver

    def _get_prompt(self) -> str:
        """Retrieve the current requirement analysis prompt.

        Returns:
            `str`: The prompt template string.
        """
        if self._prompt_registry is not None:
            custom = self._prompt_registry.get("requirement.analysis")
            if custom:
                return custom
        return REQUIREMENT_ANALYSIS_PROMPT

    async def _call_model(self, prompt: str) -> Any:
        """Call the LLM model with proper format.

        Handles different model types (OpenAIChatModel async __call__,
        or models with a sync/async ``reply`` method).

        For requirement analysis, streaming is disabled to get a single
        complete response for reliable JSON parsing.

        Args:
            prompt (`str`):
                The prompt string to send to the model.

        Returns:
            Model response object.
        """
        # OpenAIChatModel uses async __call__ with list[dict]
        if hasattr(self._model, "__call__") and not hasattr(
            self._model, "reply",
        ):
            messages = [{"role": "user", "content": prompt}]
            # Temporarily disable streaming for reliable JSON parsing
            original_stream = getattr(self._model, "stream", False)
            self._model.stream = False
            try:
                return await self._model(messages)
            finally:
                self._model.stream = original_stream

        # Models with async reply method
        if hasattr(self._model, "reply"):
            from agentscope.message import Msg

            msg = Msg(name="user", role="user", content=prompt)
            result = self._model.reply(msg)
            if hasattr(result, "__await__"):
                return await result
            return result

        raise AttributeError("Model has no reply or __call__ method")

    @staticmethod
    def _extract_text_content(response: Any) -> str:
        """Extract text content from a model response.

        Handles ChatResponse, dict, Msg, or plain string.

        Args:
            response: Model response in any supported format.

        Returns:
            `str`: Extracted text content.
        """
        if response is None:
            return ""
        if isinstance(response, str):
            return response

        content = getattr(response, "content", None)
        if content is None and isinstance(response, dict):
            content = response.get("content")

        if content is None:
            return str(response)

        if isinstance(content, str):
            return content

        # Handle list of TextBlock / dicts
        if isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if hasattr(block, "text"):
                    parts.append(block.text)
                elif isinstance(block, dict) and "text" in block:
                    parts.append(block["text"])
                elif isinstance(block, str):
                    parts.append(block)
            return "\n".join(parts)

        return str(content)

    async def resolve(self, utterance: str) -> "dict[str, Requirement]":
        """Resolve requirements from utterance using LLM.

        Args:
            utterance (`str`):
                Raw user input describing what they want to build.

        Returns:
            `dict[str, Requirement]`:
                Mapping of requirement IDs to Requirement objects.
        """
        from ..aa._types import Requirement

        prompt = self._get_prompt().format(utterance=utterance)

        try:
            response = await self._call_model(prompt)
            content = self._extract_text_content(response)

            parsed = self._parse_llm_output(content)
            if parsed is not None:
                return self._build_requirements(parsed)

        except Exception as exc:
            logger.warning("LLM requirement resolution failed: %s", exc)

        # Fallback to rule-based resolver
        if self._fallback_resolver is not None:
            logger.info("Falling back to rule-based requirement resolver")
            return self._fallback_resolver(utterance)

        # Last resort: return a single generic requirement
        return {
            "req-1": Requirement(
                tags=set(),
                domains=set(),
                notes=utterance,
            ),
        }

    def resolve_sync(self, utterance: str) -> "dict[str, Requirement]":
        """Synchronous wrapper for ``resolve``.

        Maintains compatibility with the ``RequirementResolver`` type alias:
        ``Callable[[str], dict[str, Requirement]]``

        Args:
            utterance (`str`):
                Raw user input.

        Returns:
            `dict[str, Requirement]`:
                Mapping of requirement IDs to Requirement objects.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop is not None and loop.is_running():
            # Already inside an event loop — schedule as a task
            import concurrent.futures

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(asyncio.run, self.resolve(utterance))
                return future.result()
        else:
            return asyncio.run(self.resolve(utterance))

    @staticmethod
    def _parse_llm_output(content: str) -> dict[str, Any] | None:
        """Parse LLM output as JSON, with json_repair fallback.

        Args:
            content (`str`):
                Raw LLM response text.

        Returns:
            `dict[str, Any] | None`:
                Parsed JSON dict, or ``None`` if parsing fails.
        """
        if not content:
            return None

        # Try to extract JSON from markdown code block
        text = content
        if "```json" in text:
            start = text.index("```json") + len("```json")
            end = text.index("```", start) if "```" in text[start:] else len(text)
            if "```" in text[start:]:
                end = text.index("```", start)
            text = text[start:end].strip()
        elif "```" in text:
            start = text.index("```") + 3
            # Skip optional language tag on same line
            newline = text.find("\n", start)
            if newline != -1:
                start = newline + 1
            end_marker = text.find("```", start)
            if end_marker != -1:
                text = text[start:end_marker].strip()

        # Attempt standard JSON parse
        try:
            result = json.loads(text)
            if isinstance(result, dict):
                return result
        except (json.JSONDecodeError, ValueError):
            pass

        # Fallback: use json_repair
        try:
            from json_repair import repair_json

            repaired = repair_json(text, return_objects=True)
            if isinstance(repaired, dict):
                return repaired
        except Exception:
            pass

        return None

    @staticmethod
    def _build_requirements(
        parsed: dict[str, Any],
    ) -> "dict[str, Requirement]":
        """Convert parsed LLM output to Requirement objects.

        Args:
            parsed (`dict[str, Any]`):
                Parsed JSON from LLM output.

        Returns:
            `dict[str, Requirement]`:
                Mapping of requirement IDs to Requirement objects.
        """
        from ..aa._types import Requirement

        requirements: dict[str, Requirement] = {}

        raw_reqs = parsed.get("requirements", [])
        if not isinstance(raw_reqs, list):
            return requirements

        for item in raw_reqs:
            if not isinstance(item, dict):
                continue
            rid = item.get("id", f"req-{len(requirements) + 1}")
            tags = set(item.get("tags", []))
            tools = set(item.get("tools", []))
            domains = set(item.get("domains", []))
            languages = set(item.get("languages", []))
            notes = item.get("notes") or item.get("description") or ""
            title = item.get("title", "")
            if title and notes:
                notes = f"{title}: {notes}"
            elif title:
                notes = title

            requirements[rid] = Requirement(
                tags=tags,
                tools=tools,
                domains=domains,
                languages=languages,
                notes=notes,
            )

        return requirements
