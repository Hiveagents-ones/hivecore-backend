# -*- coding: utf-8 -*-
"""Local AAMemoryRecord dataclass.

Inlined from the deprecated agentscope.ones.storage module so HiveCore
no longer depends on agentscope at runtime (per memory
hivecore_decoupled_from_agentscope.md). The shape mirrors the upstream
AAMemoryRecord exactly so DBAAMemoryStore consumers do not need to
change.

Field set verified against assistant_memory_store.py:
    - user_id (constructor + record.user_id read)
    - prompt (constructor + record.prompt read)
    - knowledge_base (constructor + record.knowledge_base read/append)
    - conversation_log (constructor + record.conversation_log read/append)

Mirrors hivecore_core.ones.storage.AAMemoryRecord (kept independent so
api.services has no hivecore_core import either).
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class AAMemoryRecord:
    """Representation of long-term AA memory for a single user.

    Attributes:
        user_id (`str`):
            The user identifier (typically Django User pk as string).
        prompt (`str`):
            The system prompt customized for this user's AA.
        knowledge_base (`list[str]`):
            Long-term facts/preferences extracted for this user.
        conversation_log (`list[dict[str, str]]`):
            Chronological list of {"role": ..., "content": ...} messages.
    """

    user_id: str
    prompt: str = ""
    knowledge_base: list[str] = field(default_factory=list)
    conversation_log: list[dict[str, str]] = field(default_factory=list)

    def append_message(self, role: str, content: str) -> None:
        """Append a message to the conversation log.

        Args:
            role (`str`):
                Message role (user, assistant, system).
            content (`str`):
                Message content.
        """
        self.conversation_log.append({"role": role, "content": content})

    def add_knowledge(self, entry: str) -> None:
        """Add a knowledge entry, deduplicated.

        Args:
            entry (`str`):
                Knowledge entry content.
        """
        if entry not in self.knowledge_base:
            self.knowledge_base.append(entry)
