# -*- coding: utf-8 -*-
"""Minimal agent base class for ones/ agents.

Replaces ``agentscope.agent.AgentBase`` so that ``ones/`` does not
pull in the full ``agent/`` package (and its transitive deps on
``model/``, ``tool/``, ``pipeline/``, etc.).

Only ``AASystemAgent`` and ``ArchitectAgent`` inherit from this class.
"""
from __future__ import annotations

import shortuuid


class OnesAgentBase:
    """Lightweight base class for HiveCore ones/ agents.

    Provides only the minimal contract:
    - ``self.id``: unique identifier
    - ``observe()``: abstract async method
    - ``reply()``: abstract async method
    """

    def __init__(self) -> None:
        self.id: str = shortuuid.uuid()

    async def observe(self, msg, /) -> None:  # noqa: D401
        """Observe incoming message(s). Override in subclass."""
        raise NotImplementedError

    async def reply(self, msg=None, **kwargs):
        """Generate a reply. Override in subclass."""
        raise NotImplementedError
