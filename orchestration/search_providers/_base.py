# -*- coding: utf-8 -*-
"""Abstract base class for AI search providers.

Each provider must implement two operations:
- ``search(query)`` — return a summary + list of source items
- ``read(url)`` — fetch full-text content from a single URL

Concrete implementations live in sibling modules (e.g. ``_metaso.py``).
The factory in ``__init__.py`` selects the active provider at runtime.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class SearchItem:
    """A single search result entry."""

    title: str
    url: str


@dataclass
class SearchResult:
    """Aggregated search response from a provider."""

    summary: str = ""
    items: list[SearchItem] = field(default_factory=list)


class SearchProvider(ABC):
    """AI search provider interface for agent knowledge building.

    Subclasses wrap a specific search API (Metaso, Perplexity, Tavily, etc.)
    behind a uniform ``search`` / ``read`` contract so the orchestrator can
    swap providers via environment configuration.
    """

    @abstractmethod
    async def search(self, query: str) -> SearchResult:
        """Search for domain knowledge.

        Args:
            query (`str`):
                Free-text search query.

        Returns:
            `SearchResult`:
                Summary text and ranked source items.
        """

    @abstractmethod
    async def read(self, url: str) -> str:
        """Fetch full-text content from a URL.

        Args:
            url (`str`):
                The URL to read.

        Returns:
            `str`:
                Extracted full-text content.
        """

    # ------------------------------------------------------------------
    # Convenience helpers used by the orchestrator
    # ------------------------------------------------------------------

    async def batch_search(
        self,
        agents: list[dict],
    ) -> dict[str, SearchResult]:
        """Search for each agent that has a ``search_query``.

        Args:
            agents (`list[dict]`):
                Agent dicts, each expected to contain ``agent_id``
                and optionally ``search_query``.

        Returns:
            ``dict[str, SearchResult]``:
                Mapping of ``agent_id`` to its search result.
        """
        import logging

        logger = logging.getLogger(__name__)
        results: dict[str, SearchResult] = {}
        for agent_data in agents:
            sq = agent_data.get("search_query", "")
            aid = agent_data["agent_id"]
            if not sq:
                continue
            try:
                results[aid] = await self.search(sq)
                logger.info(
                    "Search OK for %s: query=%s", aid, sq[:40],
                )
            except Exception as exc:
                logger.warning("Search failed for %s: %s", aid, exc)
        return results

    async def batch_read(
        self,
        search_results: dict[str, SearchResult],
        *,
        max_articles: int = 5,
    ) -> dict[str, list[dict]]:
        """Fetch full-text for top URLs from search results.

        Args:
            search_results (`dict[str, SearchResult]`):
                Output of ``batch_search``.
            max_articles (`int`):
                Maximum articles to read per agent.

        Returns:
            ``dict[str, list[dict]]``:
                Mapping of ``agent_id`` to list of
                ``{"title": str, "url": str, "content": str}`` dicts.
        """
        import logging

        logger = logging.getLogger(__name__)
        all_articles: dict[str, list[dict]] = {}

        for aid, sr in search_results.items():
            articles: list[dict] = []
            for item in sr.items[:max_articles]:
                if not item.url:
                    continue
                try:
                    content = await self.read(item.url)
                    articles.append({
                        "title": item.title,
                        "url": item.url,
                        "content": content,
                    })
                    logger.debug(
                        "Read OK: %s (%d chars)", item.url[:60], len(content),
                    )
                except Exception as exc:
                    logger.debug(
                        "Read failed for %s: %s", item.url[:60], exc,
                    )
            if articles:
                all_articles[aid] = articles
                logger.info(
                    "Fetched %d/%d articles for %s",
                    len(articles), len(sr.items), aid,
                )

        return all_articles
