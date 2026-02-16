# -*- coding: utf-8 -*-
"""Prompt version registry for APO-optimizable prompt management.

This module provides a centralized registry for managing versioned prompt
templates. Prompts can be registered, retrieved, hot-swapped, and persisted.
APO (Automatic Prompt Optimization) can update prompts at runtime through
the registry without restarting the system.

Key features:
- Version tracking with source attribution (default/apo/manual)
- Thread-safe operations for concurrent access
- JSON persistence for prompt history
- Global singleton pattern for system-wide access
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class PromptVersion:
    """A versioned prompt template with metadata.

    Args:
        template (`str`):
            The prompt template string (may contain format placeholders).
        version (`int`):
            Monotonically increasing version number.
        source (`str`):
            Origin of this version: "default", "apo", or "manual".
        score (`float | None`, optional):
            Quality score assigned by APO evaluation.
        metadata (`dict[str, Any]`):
            Arbitrary metadata (e.g. training run ID, timestamp).
        created_at (`float`):
            Unix timestamp when this version was created.
    """

    template: str
    version: int
    source: str = "default"
    score: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)


class PromptRegistry:
    """Thread-safe prompt version registry.

    Stores named prompt templates with full version history.
    Each prompt name maps to an ordered list of ``PromptVersion``
    entries and an active version pointer.

    Example:
        >>> registry = PromptRegistry()
        >>> registry.register("my.prompt", "Hello {name}", source="default")
        >>> registry.get("my.prompt")
        'Hello {name}'
        >>> registry.register("my.prompt", "Hi {name}!", source="apo", score=0.95)
        >>> registry.get("my.prompt")
        'Hi {name}!'
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # name -> list of PromptVersion (ordered by version)
        self._versions: dict[str, list[PromptVersion]] = {}
        # name -> active version index
        self._active: dict[str, int] = {}

    def register(
        self,
        name: str,
        template: str,
        *,
        source: str = "default",
        score: float | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> PromptVersion:
        """Register a new prompt version.

        The new version automatically becomes the active version.

        Args:
            name (`str`):
                Prompt name (e.g. "acceptance.validation_strategy").
            template (`str`):
                The prompt template string.
            source (`str`):
                Origin: "default", "apo", or "manual".
            score (`float | None`, optional):
                Quality score from APO evaluation.
            metadata (`dict[str, Any] | None`, optional):
                Extra metadata to attach.

        Returns:
            `PromptVersion`:
                The newly created version entry.
        """
        with self._lock:
            versions = self._versions.setdefault(name, [])
            version_num = len(versions) + 1
            pv = PromptVersion(
                template=template,
                version=version_num,
                source=source,
                score=score,
                metadata=metadata or {},
            )
            versions.append(pv)
            self._active[name] = len(versions) - 1
            return pv

    def get(self, name: str, default: str | None = None) -> str | None:
        """Get the active prompt template by name.

        Args:
            name (`str`):
                Prompt name to look up.
            default (`str | None`, optional):
                Fallback value if name is not registered.

        Returns:
            `str | None`:
                The active template string, or *default* if not found.
        """
        with self._lock:
            versions = self._versions.get(name)
            if not versions:
                return default
            idx = self._active.get(name, len(versions) - 1)
            return versions[idx].template

    def get_version(self, name: str) -> PromptVersion | None:
        """Get the active PromptVersion object.

        Args:
            name (`str`):
                Prompt name to look up.

        Returns:
            `PromptVersion | None`:
                The active version entry, or ``None`` if not found.
        """
        with self._lock:
            versions = self._versions.get(name)
            if not versions:
                return None
            idx = self._active.get(name, len(versions) - 1)
            return versions[idx]

    def set_active(self, name: str, version: int) -> None:
        """Set the active version for a prompt by version number.

        Args:
            name (`str`):
                Prompt name.
            version (`int`):
                1-based version number to activate.

        Raises:
            KeyError: If *name* is not registered.
            IndexError: If *version* is out of range.
        """
        with self._lock:
            versions = self._versions.get(name)
            if not versions:
                raise KeyError(f"Prompt '{name}' not registered")
            if version < 1 or version > len(versions):
                raise IndexError(
                    f"Version {version} out of range [1, {len(versions)}]",
                )
            self._active[name] = version - 1

    def history(self, name: str) -> list[PromptVersion]:
        """Get full version history for a prompt.

        Args:
            name (`str`):
                Prompt name.

        Returns:
            `list[PromptVersion]`:
                All versions in chronological order. Empty list if not found.
        """
        with self._lock:
            return list(self._versions.get(name, []))

    def names(self) -> list[str]:
        """List all registered prompt names.

        Returns:
            `list[str]`:
                Sorted list of prompt names.
        """
        with self._lock:
            return sorted(self._versions.keys())

    def save(self, path: str | Path) -> None:
        """Persist registry state to a JSON file.

        Args:
            path (`str | Path`):
                File path for the JSON output.
        """
        path = Path(path)
        with self._lock:
            data: dict[str, Any] = {}
            for name, versions in self._versions.items():
                data[name] = {
                    "active_version": self._active.get(name, 0) + 1,
                    "versions": [asdict(v) for v in versions],
                }
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2))

    def load(self, path: str | Path) -> None:
        """Load registry state from a JSON file.

        Existing entries are **replaced** by loaded data.

        Args:
            path (`str | Path`):
                File path to load from.

        Raises:
            FileNotFoundError: If *path* does not exist.
        """
        path = Path(path)
        raw = json.loads(path.read_text())
        with self._lock:
            self._versions.clear()
            self._active.clear()
            for name, entry in raw.items():
                versions: list[PromptVersion] = []
                for vd in entry.get("versions", []):
                    versions.append(
                        PromptVersion(
                            template=vd["template"],
                            version=vd["version"],
                            source=vd.get("source", "default"),
                            score=vd.get("score"),
                            metadata=vd.get("metadata", {}),
                            created_at=vd.get("created_at", 0.0),
                        ),
                    )
                self._versions[name] = versions
                active_ver = entry.get("active_version", len(versions))
                self._active[name] = max(0, active_ver - 1)


# ---------------------------------------------------------------------------
# Global singleton
# ---------------------------------------------------------------------------

_global_registry: PromptRegistry | None = None
_global_lock = threading.Lock()


def get_prompt_registry() -> PromptRegistry:
    """Get or create the global prompt registry singleton.

    On first call, initializes the registry and pre-registers default
    prompts for acceptance validation and requirement analysis.

    Returns:
        `PromptRegistry`:
            The global registry instance.
    """
    global _global_registry
    if _global_registry is not None:
        return _global_registry
    with _global_lock:
        if _global_registry is not None:
            return _global_registry
        registry = PromptRegistry()
        _init_default_prompts(registry)
        _global_registry = registry
        return _global_registry


def _init_default_prompts(registry: PromptRegistry) -> None:
    """Pre-register default prompt templates.

    Args:
        registry (`PromptRegistry`):
            Registry instance to populate.
    """
    # Lazy import to avoid circular dependencies
    from .acceptance_agent import (
        VALIDATION_STRATEGY_PROMPT,
        RESULT_ANALYSIS_PROMPT,
    )

    registry.register(
        "acceptance.validation_strategy",
        VALIDATION_STRATEGY_PROMPT,
        source="default",
    )
    registry.register(
        "acceptance.result_analysis",
        RESULT_ANALYSIS_PROMPT,
        source="default",
    )
    # Requirement analysis prompt will be registered when the
    # LLM resolver module is first imported.  We register a placeholder
    # here so that the name exists in the registry.
    registry.register(
        "requirement.analysis",
        "",  # placeholder; overridden by _llm_requirement_resolver
        source="default",
    )
