# -*- coding: utf-8 -*-
"""Metaso (秘塔) search provider implementation.

Wraps the Metaso Search API (``/api/v1/search``) and Metaso Reader API
(``/api/v1/reader``) behind the :class:`SearchProvider` interface.

Requires the ``METASO_API_KEY`` environment variable.
"""

from __future__ import annotations

import logging
import os

from ._base import SearchItem, SearchProvider, SearchResult

logger = logging.getLogger(__name__)


class MetasoSearchProvider(SearchProvider):
    """Metaso AI search provider.

    See https://metaso.cn for API documentation.
    """

    BASE_URL = "https://metaso.cn/api/v1"
    TIMEOUT = 30  # seconds per request

    def __init__(self) -> None:
        self.api_key = os.environ.get("METASO_API_KEY", "")
        if not self.api_key:
            logger.info("No METASO_API_KEY — Metaso provider will skip all requests")

    def _auth_headers(self, accept: str = "application/json") -> dict[str, str]:
        """Build common request headers."""
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": accept,
        }

    async def search(self, query: str) -> SearchResult:
        """Search Metaso for domain knowledge.

        Args:
            query (`str`):
                Free-text search query.

        Returns:
            `SearchResult`:
                Summary and list of web page items.
        """
        if not self.api_key:
            return SearchResult()

        import httpx

        async with httpx.AsyncClient(timeout=self.TIMEOUT) as client:
            resp = await client.post(
                f"{self.BASE_URL}/search",
                headers=self._auth_headers(),
                json={
                    "q": query,
                    "scope": "webpage",
                    "includeSummary": True,
                    "size": "10",
                },
            )
            resp.raise_for_status()
            data = resp.json()

        items = [
            SearchItem(title=item.get("title", ""), url=item.get("url", ""))
            for item in data.get("webpageList", [])
        ]
        return SearchResult(
            summary=data.get("summary", ""),
            items=items,
        )

    async def read(self, url: str) -> str:
        """Fetch full-text content via Metaso reader.

        Args:
            url (`str`):
                The URL to extract content from.

        Returns:
            `str`:
                Extracted full-text content.
        """
        if not self.api_key:
            return ""

        import httpx

        async with httpx.AsyncClient(timeout=self.TIMEOUT) as client:
            resp = await client.post(
                f"{self.BASE_URL}/reader",
                headers=self._auth_headers(accept="text/plain"),
                json={"url": url},
            )
            resp.raise_for_status()
            return resp.text
