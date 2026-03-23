# -*- coding: utf-8 -*-
"""AI search provider factory.

Select the active search provider at runtime via the ``SEARCH_PROVIDER``
environment variable.  Defaults to ``"metaso"``.

Usage::

    from orchestration.search_providers import get_search_provider

    provider = get_search_provider()
    result = await provider.search("React best practices")
    content = await provider.read("https://example.com/article")
"""

from __future__ import annotations

import os

from ._base import SearchItem, SearchProvider, SearchResult

__all__ = [
    "SearchItem",
    "SearchProvider",
    "SearchResult",
    "get_search_provider",
]


def get_search_provider() -> SearchProvider:
    """Get the configured search provider instance.

    Reads the ``SEARCH_PROVIDER`` environment variable to determine
    which implementation to use.  Falls back to ``"metaso"`` when the
    variable is unset.

    Returns:
        `SearchProvider`:
            A ready-to-use provider instance.

    Raises:
        ValueError: If the provider name is not recognised.
    """
    provider_name = os.environ.get("SEARCH_PROVIDER", "metaso").lower()

    if provider_name == "metaso":
        from ._metaso import MetasoSearchProvider

        return MetasoSearchProvider()

    raise ValueError(
        f"Unknown search provider: {provider_name!r}. "
        f"Available: metaso"
    )
