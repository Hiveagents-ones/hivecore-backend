"""
Database-backed storage for AA memory.

Provides a Django ORM-based implementation of the AAMemoryStoreProtocol interface,
allowing AA conversation history and knowledge to be stored in PostgreSQL
instead of local JSON files.

This module implements the same interface as the legacy
agentscope.ones.storage.AAMemoryStore (now inlined locally via
api.services._aa_memory_record.AAMemoryRecord), making it compatible with
AASystemAgent without requiring agentscope to be installed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

# Local AAMemoryRecord — inlined to drop the agentscope runtime dependency.
from api.services._aa_memory_record import AAMemoryRecord

if TYPE_CHECKING:
    from api.models import AssistantMemoryEntry, UserAssistant


class DBAAMemoryStore:
    """Database-backed store for AA memory records.

    Provides the same interface as AAMemoryStore but stores data in
    PostgreSQL via Django ORM instead of a local JSON file.

    Usage:
        store = DBAAMemoryStore()
        record = store.load(user_id="123")
        store.append(user_id="123", role="user", content="Hello")

    Args:
        session_id: Optional session ID for grouping messages.
        project_id: Optional project ID for context tracking.
    """

    def __init__(
        self,
        session_id: str = "",
        project_id: int | None = None,
    ) -> None:
        self.session_id = session_id
        self.project_id = project_id

    def _get_or_create_assistant(self, user_id: str) -> "UserAssistant":
        """Get or create UserAssistant for the given user ID.

        Args:
            user_id: User ID (can be Django User pk).

        Returns:
            UserAssistant instance.
        """
        from django.contrib.auth import get_user_model

        from api.models import UserAssistant

        User = get_user_model()

        try:
            user = User.objects.get(pk=user_id)
        except (User.DoesNotExist, ValueError):
            # Try by username if pk lookup fails
            user = User.objects.filter(username=user_id).first()
            if not user:
                raise ValueError(f"User not found: {user_id}")

        assistant, created = UserAssistant.objects.get_or_create(user=user)
        if created:
            assistant.knowledge_collection = assistant.get_knowledge_collection_name()
            assistant.save(update_fields=['knowledge_collection'])
        return assistant

    def _build_record_from_db(self, assistant: "UserAssistant") -> AAMemoryRecord:
        """Build AAMemoryRecord from database entries.

        Args:
            assistant: UserAssistant instance.

        Returns:
            AAMemoryRecord with data from database.
        """
        from api.models import AssistantMemoryEntry

        record = AAMemoryRecord(
            user_id=str(assistant.user_id),
            prompt=assistant.system_prompt,
            knowledge_base=[],
            conversation_log=[],
        )

        # Load conversation entries
        entries = AssistantMemoryEntry.objects.filter(
            user_assistant=assistant,
            entry_type=AssistantMemoryEntry.EntryType.CONVERSATION,
        ).order_by('created_at')

        for entry in entries:
            record.conversation_log.append({
                "role": entry.role,
                "content": entry.content,
            })

        # Load fact entries as knowledge base
        facts = AssistantMemoryEntry.objects.filter(
            user_assistant=assistant,
            entry_type=AssistantMemoryEntry.EntryType.FACT,
        ).order_by('created_at')

        for fact in facts:
            record.knowledge_base.append(fact.content)

        return record

    def load(self, user_id: str) -> AAMemoryRecord:
        """Load AA memory record for a user.

        Args:
            user_id: User ID.

        Returns:
            AAMemoryRecord with user's conversation history and knowledge.
        """
        assistant = self._get_or_create_assistant(user_id)
        return self._build_record_from_db(assistant)

    def save(self, record: AAMemoryRecord) -> None:
        """Save complete AA memory record.

        Note: This performs a full sync - existing entries are compared
        and only new entries are added. For incremental updates, use
        append(), update_prompt(), or add_knowledge() instead.

        Args:
            record: AAMemoryRecord to save.
        """
        from api.models import AssistantMemoryEntry

        assistant = self._get_or_create_assistant(record.user_id)

        # Update system prompt
        if assistant.system_prompt != record.prompt:
            assistant.system_prompt = record.prompt
            assistant.save(update_fields=['system_prompt', 'updated_at'])

        # Get existing conversation count
        existing_count = AssistantMemoryEntry.objects.filter(
            user_assistant=assistant,
            entry_type=AssistantMemoryEntry.EntryType.CONVERSATION,
        ).count()

        # Add new conversation entries
        new_entries = record.conversation_log[existing_count:]
        for msg in new_entries:
            AssistantMemoryEntry.objects.create(
                user_assistant=assistant,
                session_id=self.session_id,
                entry_type=AssistantMemoryEntry.EntryType.CONVERSATION,
                role=msg["role"],
                content=msg["content"],
                project_id=self.project_id,
            )

        # Sync knowledge base (facts)
        existing_facts = set(
            AssistantMemoryEntry.objects.filter(
                user_assistant=assistant,
                entry_type=AssistantMemoryEntry.EntryType.FACT,
            ).values_list('content', flat=True)
        )

        for entry in record.knowledge_base:
            if entry not in existing_facts:
                AssistantMemoryEntry.objects.create(
                    user_assistant=assistant,
                    session_id=self.session_id,
                    entry_type=AssistantMemoryEntry.EntryType.FACT,
                    role="system",
                    content=entry,
                    project_id=self.project_id,
                )

    def append(self, user_id: str, role: str, content: str) -> None:
        """Append a conversation message.

        Args:
            user_id: User ID.
            role: Message role (user, assistant, system).
            content: Message content.
        """
        from api.models import AssistantMemoryEntry

        assistant = self._get_or_create_assistant(user_id)

        AssistantMemoryEntry.objects.create(
            user_assistant=assistant,
            session_id=self.session_id,
            entry_type=AssistantMemoryEntry.EntryType.CONVERSATION,
            role=role,
            content=content,
            project_id=self.project_id,
        )

    def update_prompt(self, user_id: str, prompt: str) -> None:
        """Update the system prompt for a user's AA.

        Args:
            user_id: User ID.
            prompt: New system prompt.
        """
        assistant = self._get_or_create_assistant(user_id)
        assistant.system_prompt = prompt
        assistant.save(update_fields=['system_prompt', 'updated_at'])

    def add_knowledge(self, user_id: str, entry: str) -> None:
        """Add a knowledge entry for a user's AA.

        Args:
            user_id: User ID.
            entry: Knowledge entry content.
        """
        from api.models import AssistantMemoryEntry

        assistant = self._get_or_create_assistant(user_id)

        # Check if entry already exists
        exists = AssistantMemoryEntry.objects.filter(
            user_assistant=assistant,
            entry_type=AssistantMemoryEntry.EntryType.FACT,
            content=entry,
        ).exists()

        if not exists:
            AssistantMemoryEntry.objects.create(
                user_assistant=assistant,
                session_id=self.session_id,
                entry_type=AssistantMemoryEntry.EntryType.FACT,
                role="system",
                content=entry,
                project_id=self.project_id,
            )

    def get_recent_messages(
        self,
        user_id: str,
        limit: int = 50,
        session_id: str | None = None,
    ) -> list[dict[str, str]]:
        """Get recent conversation messages.

        Args:
            user_id: User ID.
            limit: Maximum number of messages to return.
            session_id: Optional session ID to filter by.

        Returns:
            List of message dictionaries with 'role' and 'content' keys.
        """
        from api.models import AssistantMemoryEntry

        assistant = self._get_or_create_assistant(user_id)

        queryset = AssistantMemoryEntry.objects.filter(
            user_assistant=assistant,
            entry_type=AssistantMemoryEntry.EntryType.CONVERSATION,
        )

        if session_id:
            queryset = queryset.filter(session_id=session_id)

        entries = queryset.order_by('-created_at')[:limit]

        # Reverse to get chronological order
        return [
            {"role": e.role, "content": e.content}
            for e in reversed(list(entries))
        ]

    def get_memory_for_context(
        self,
        user_id: str,
        session_limit: int = 10,
        exclude_session_id: str | None = None,
    ) -> dict:
        """Get user profile context from historical conversations.

        Instead of returning raw conversation messages, this method returns
        structured session summaries and user facts for a concise user profile.
        This prevents the LLM from being overwhelmed by irrelevant conversation
        details and avoids proactively referencing old topics.

        Args:
            user_id: User ID.
            session_limit: Maximum number of historical sessions to summarize.
            exclude_session_id: Session ID to exclude (typically current session).

        Returns:
            Dict with 'sessions' (topic summaries) and 'facts' (user preferences).
            Returns empty dict if no data found.
        """
        from django.db.models import Count, Max, Min

        from api.models import AssistantMemoryEntry

        assistant = self._get_or_create_assistant(user_id)

        # --- Session topic summaries ---
        conv_qs = AssistantMemoryEntry.objects.filter(
            user_assistant=assistant,
            entry_type=AssistantMemoryEntry.EntryType.CONVERSATION,
        )
        if exclude_session_id:
            conv_qs = conv_qs.exclude(session_id=exclude_session_id)

        session_stats = (
            conv_qs
            .values('session_id')
            .annotate(
                first_time=Min('created_at'),
                last_time=Max('created_at'),
                msg_count=Count('id'),
            )
            .order_by('-last_time')[:session_limit]
        )

        sessions = []
        for stat in session_stats:
            first_user_msg = (
                conv_qs
                .filter(session_id=stat['session_id'], role='user')
                .order_by('created_at')
                .first()
            )
            if first_user_msg:
                topic = first_user_msg.content[:150]
                if len(first_user_msg.content) > 150:
                    topic += "..."
                sessions.append({
                    'topic': topic,
                    'date': stat['last_time'].strftime('%Y-%m-%d'),
                    'turns': stat['msg_count'],
                })

        # --- User facts / preferences ---
        facts_qs = AssistantMemoryEntry.objects.filter(
            user_assistant=assistant,
            entry_type=AssistantMemoryEntry.EntryType.FACT,
        ).order_by('-created_at')[:20]

        facts = [e.content for e in facts_qs]

        # --- Conversation summaries ---
        summaries_qs = AssistantMemoryEntry.objects.filter(
            user_assistant=assistant,
            entry_type=AssistantMemoryEntry.EntryType.SUMMARY,
        )
        if exclude_session_id:
            summaries_qs = summaries_qs.exclude(session_id=exclude_session_id)

        summaries = [
            e.content
            for e in summaries_qs.order_by('-created_at')[:5]
        ]

        if not sessions and not facts and not summaries:
            return {}

        return {"sessions": sessions, "facts": facts, "summaries": summaries}

    def clear_session(self, user_id: str, session_id: str) -> int:
        """Clear all messages for a specific session.

        Args:
            user_id: User ID.
            session_id: Session ID to clear.

        Returns:
            Number of entries deleted.
        """
        from api.models import AssistantMemoryEntry

        assistant = self._get_or_create_assistant(user_id)

        deleted, _ = AssistantMemoryEntry.objects.filter(
            user_assistant=assistant,
            session_id=session_id,
        ).delete()

        return deleted

    def add_summary(self, user_id: str, summary: str) -> None:
        """Add a conversation summary.

        Args:
            user_id: User ID.
            summary: Summary content.
        """
        from api.models import AssistantMemoryEntry

        assistant = self._get_or_create_assistant(user_id)

        AssistantMemoryEntry.objects.create(
            user_assistant=assistant,
            session_id=self.session_id,
            entry_type=AssistantMemoryEntry.EntryType.SUMMARY,
            role="system",
            content=summary,
            project_id=self.project_id,
        )
