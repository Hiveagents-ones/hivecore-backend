# -*- coding: utf-8 -*-
"""Async memory tasks: fact extraction and session summarization.

These tasks run after chat_stream_task publishes the 'done' event,
so they have zero impact on TTFT (time to first token).
"""
import json
import logging

from celery import shared_task

logger = logging.getLogger(__name__)

# ── Shared LLM helper ──────────────────────────────────────────────

_MAX_FACTS_PER_CALL = 5
_MIN_MESSAGE_LENGTH = 20


def _call_llm_simple(system_prompt: str, user_prompt: str) -> str:
    """Call LLM with a simple system+user message pair.

    Returns the text response, or empty string on failure.

    Args:
        system_prompt (`str`):
            System prompt.
        user_prompt (`str`):
            User prompt.

    Returns:
        `str`:
            LLM text response.
    """
    from agentscope.scripts._llm_config import get_agent_llm_config

    cfg = get_agent_llm_config()
    provider = cfg["provider"]
    api_key = cfg["api_key"]
    base_url = cfg["base_url"]
    model = cfg["model"]

    if not api_key:
        logger.warning("[memory_task] LLM API key not configured, skipping")
        return ""

    messages = [
        {"role": "user", "content": user_prompt},
    ]

    if provider in ("zhipu-anthropic", "minimax", "anthropic", "siliconflow", "dashscope"):
        from anthropic import Anthropic

        if provider == "minimax":
            client = Anthropic(auth_token=api_key, base_url=base_url)
        else:
            client = Anthropic(api_key=api_key, base_url=base_url)

        resp = client.messages.create(
            model=model,
            max_tokens=1024,
            system=system_prompt,
            messages=messages,
            thinking={"type": "disabled"},
        )
        return next((b.text for b in resp.content if b.type == "text"), "")

    elif provider in ("openai",):
        from openai import OpenAI

        client = OpenAI(api_key=api_key, base_url=base_url)
        resp = client.chat.completions.create(
            model=model,
            max_tokens=1024,
            messages=[{"role": "system", "content": system_prompt}] + messages,
        )
        return resp.choices[0].message.content or ""

    logger.warning("[memory_task] Unsupported provider: %s", provider)
    return ""


# ── Phase 2: Fact extraction ───────────────────────────────────────

_FACT_EXTRACTION_SYSTEM = """你是一个事实提取器。从用户与助手的对话中提取用户的关键偏好、背景信息和重要事实。

规则：
1. 只提取**用户相关**的事实（偏好、职业、技术栈、项目背景等）
2. 不要提取对话本身的内容（比如"用户问了XX"）
3. 每条事实简洁，不超过50字
4. 最多提取5条，没有值得提取的就返回空数组
5. 只返回 JSON 数组，不要其他内容

示例输出：
["用户是前端开发者，主要使用React", "用户偏好暗色主题", "项目目标是电商平台"]"""


@shared_task(
    bind=True,
    ignore_result=True,
    soft_time_limit=30,
    max_retries=1,
    acks_late=True,
)
def extract_facts_task(
    self,
    conversation_id: int,
    user_id: str,
    user_content: str,
    assistant_content: str,
):
    """Extract user facts from a conversation turn and persist them.

    Args:
        self:
            Celery task instance (bound).
        conversation_id (`int`):
            Conversation PK (for logging and session_id).
        user_id (`str`):
            User PK as string.
        user_content (`str`):
            The user's message text.
        assistant_content (`str`):
            The assistant's response text.
    """
    # Skip short messages — unlikely to contain useful facts
    if len(user_content) < _MIN_MESSAGE_LENGTH:
        logger.debug(
            "[memory_task] Skipping fact extraction: message too short (%d chars)",
            len(user_content),
        )
        return

    try:
        user_prompt = (
            f"用户消息：\n{user_content}\n\n"
            f"助手回复：\n{assistant_content[:500]}"
        )
        result = _call_llm_simple(_FACT_EXTRACTION_SYSTEM, user_prompt)
        if not result:
            return

        # Parse JSON array from LLM response
        # Strip markdown code blocks if present
        result = result.strip()
        if result.startswith("```"):
            result = result.split("\n", 1)[-1].rsplit("```", 1)[0].strip()

        facts = json.loads(result)
        if not isinstance(facts, list):
            logger.warning("[memory_task] LLM returned non-list: %s", type(facts))
            return

        facts = facts[:_MAX_FACTS_PER_CALL]

        if not facts:
            return

        from api.services import DBAAMemoryStore
        from api.models import Conversation

        conversation = Conversation.objects.get(pk=conversation_id)
        project_id = conversation.project_id if hasattr(conversation, 'project_id') else None
        session_id = f"conv_{conversation_id}"
        store = DBAAMemoryStore(session_id=session_id, project_id=project_id)

        saved = 0
        for fact in facts:
            if isinstance(fact, str) and fact.strip():
                store.add_knowledge(user_id, fact.strip())
                saved += 1

        logger.info(
            "[memory_task] Extracted %d facts for conv=%d, user=%s",
            saved, conversation_id, user_id,
        )
    except Exception:
        logger.warning(
            "[memory_task] Fact extraction failed for conv=%d",
            conversation_id,
            exc_info=True,
        )


# ── Phase 3: Session summarization ────────────────────────────────

_SUMMARY_SYSTEM = """你是一个对话摘要生成器。为一段多轮对话生成简洁的摘要。

规则：
1. 摘要应包含：对话主题、用户的核心需求、达成的结论
2. 长度控制在150-300字之间
3. 使用第三方视角描述（"用户希望..."、"讨论了..."）
4. 只返回摘要文本，不要标题或格式标记"""

_SUMMARY_MAX_CHARS = 300


@shared_task(
    bind=True,
    ignore_result=True,
    soft_time_limit=30,
    max_retries=1,
    acks_late=True,
)
def summarize_session_task(
    self,
    conversation_id: int,
    user_id: str,
):
    """Summarize a conversation session when it has enough turns.

    Args:
        self:
            Celery task instance (bound).
        conversation_id (`int`):
            Conversation PK.
        user_id (`str`):
            User PK as string.
    """
    try:
        from api.models import AssistantMemoryEntry, Conversation
        from api.services import DBAAMemoryStore

        conversation = Conversation.objects.get(pk=conversation_id)
        project_id = conversation.project_id if hasattr(conversation, 'project_id') else None
        session_id = f"conv_{conversation_id}"
        store = DBAAMemoryStore(session_id=session_id, project_id=project_id)

        assistant = store._get_or_create_assistant(user_id)

        # Check turn count — only summarize if >= 5 user messages
        user_msg_count = AssistantMemoryEntry.objects.filter(
            user_assistant=assistant,
            session_id=session_id,
            entry_type=AssistantMemoryEntry.EntryType.CONVERSATION,
            role='user',
        ).count()

        if user_msg_count < 5:
            logger.debug(
                "[memory_task] Skipping summary: only %d user messages (conv=%d)",
                user_msg_count, conversation_id,
            )
            return

        # Idempotent: skip if summary already exists for this session
        existing_summary = AssistantMemoryEntry.objects.filter(
            user_assistant=assistant,
            session_id=session_id,
            entry_type=AssistantMemoryEntry.EntryType.SUMMARY,
        ).exists()

        if existing_summary:
            logger.debug(
                "[memory_task] Summary already exists for conv=%d, skipping",
                conversation_id,
            )
            return

        # Gather conversation messages for summarization
        messages_qs = AssistantMemoryEntry.objects.filter(
            user_assistant=assistant,
            session_id=session_id,
            entry_type=AssistantMemoryEntry.EntryType.CONVERSATION,
        ).order_by('created_at')[:30]  # Cap to prevent prompt explosion

        conversation_text = ""
        for msg in messages_qs:
            role_label = "用户" if msg.role == "user" else "助手"
            # Truncate individual messages to keep prompt reasonable
            content = msg.content[:200]
            conversation_text += f"{role_label}: {content}\n"

        if not conversation_text:
            return

        result = _call_llm_simple(_SUMMARY_SYSTEM, conversation_text)
        if not result:
            return

        # Truncate to max length
        summary = result.strip()[:_SUMMARY_MAX_CHARS]

        store.add_summary(user_id, summary)

        logger.info(
            "[memory_task] Generated summary for conv=%d (%d chars)",
            conversation_id, len(summary),
        )
    except Exception:
        logger.warning(
            "[memory_task] Session summarization failed for conv=%d",
            conversation_id,
            exc_info=True,
        )
