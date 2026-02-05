# -*- coding: utf-8 -*-
"""Design context provider for hierarchical design context.

This module provides classes to extract hierarchical structure from
design files (EPGZ format), enabling LLM to understand parent-child
relationships between design elements.

Supports two modes:
1. EPGZContextProvider: Parse local EPGZ files (primary)
2. infer_hierarchy_from_state: Infer from flat state (fallback)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)


@dataclass
class HierarchicalContext:
    """Hierarchical context data structure for design elements.

    This class represents the tree structure of a design, showing
    which elements are containers and which are children.

    Attributes:
        screens: List of screen/page dictionaries with nested children.
        source: Data source indicator ('mcp' or 'inferred').

    Example:
        >>> ctx = HierarchicalContext(
        ...     screens=[{
        ...         "id": "p1",
        ...         "name": "Login Page",
        ...         "type": "frame",
        ...         "width": 1440,
        ...         "height": 900,
        ...         "children": [
        ...             {"id": "card", "type": "frame", "name": "Login Card", ...}
        ...         ]
        ...     }],
        ...     source="mcp"
        ... )
        >>> print(ctx.to_prompt_text())
    """

    screens: list[dict[str, Any]] = field(default_factory=list)
    source: str = "inferred"  # 'mcp' | 'inferred'

    def to_prompt_text(self) -> str:
        """Convert to LLM prompt-friendly text format.

        Returns:
            str: Tree-formatted text representation of the hierarchy.
        """
        if not self.screens:
            return "(无层次结构信息)"

        lines = []
        for screen in self.screens:
            name = screen.get('name') or screen.get('id', 'Unnamed')
            width = screen.get('width') or screen.get('w', 1440)
            height = screen.get('height') or screen.get('h', 900)
            lines.append(f"页面: {name} ({width}x{height})")
            lines.extend(self._format_children(screen.get('children', []), indent=0))

        return "\n".join(lines)

    def _format_children(self, children: list, indent: int) -> list[str]:
        """Recursively format child elements.

        Args:
            children: List of child element dictionaries.
            indent: Current indentation level.

        Returns:
            list[str]: Formatted lines for the children.
        """
        lines = []
        prefix = "│   " * indent

        for i, child in enumerate(children):
            is_last = i == len(children) - 1
            connector = "└── " if is_last else "├── "

            # Format element info
            elem_type = child.get('type', 'unknown')
            elem_name = (
                child.get('name')
                or child.get('text')
                or child.get('content')
                or child.get('id', '')
            )

            # Build bounds string
            bounds = self._format_bounds(child)

            lines.append(f"{prefix}{connector}{elem_name} [{elem_type}]{bounds}")

            # Recursively process children
            if child.get('children'):
                child_indent = indent + 1
                lines.extend(self._format_children(child['children'], child_indent))

        return lines

    def _format_bounds(self, elem: dict) -> str:
        """Format element bounds as a string.

        Args:
            elem: Element dictionary.

        Returns:
            str: Formatted bounds string like " (x:100, y:200, w:300, h:400)".
        """
        parts = []

        x = elem.get('x')
        y = elem.get('y')
        if x is not None and y is not None:
            parts.append(f"x:{x}, y:{y}")

        w = elem.get('w') or elem.get('width')
        h = elem.get('h') or elem.get('height')
        if w is not None and h is not None:
            parts.append(f"w:{w}, h:{h}")

        if parts:
            return f" ({', '.join(parts)})"
        return ""

    def get_container_bounds(self, container_id: str) -> dict | None:
        """Get the bounds of a container element by ID.

        Useful for determining where new elements should be placed.

        Args:
            container_id: The ID of the container element.

        Returns:
            dict | None: Bounds dict with x, y, w, h, or None if not found.
        """
        for screen in self.screens:
            result = self._find_element_bounds(screen, container_id)
            if result:
                return result
        return None

    def _find_element_bounds(self, node: dict, target_id: str) -> dict | None:
        """Recursively find element bounds by ID.

        Args:
            node: Current node to search.
            target_id: Target element ID.

        Returns:
            dict | None: Bounds if found.
        """
        if node.get('id') == target_id:
            return {
                'x': node.get('x', 0),
                'y': node.get('y', 0),
                'w': node.get('w') or node.get('width', 0),
                'h': node.get('h') or node.get('height', 0),
            }

        for child in node.get('children', []):
            result = self._find_element_bounds(child, target_id)
            if result:
                return result

        return None


class EPGZContextProvider:
    """Provider for hierarchical design context from local EPGZ files.

    This class parses EPGZ files (Pencil's native format) to extract
    the hierarchical structure for LLM consumption. No external services
    required - works entirely locally.

    Example:
        >>> provider = EPGZContextProvider()
        >>> context = provider.get_hierarchical_context(
        ...     epgz_cache_path="/var/cache/hivecore/designs/t1/p1/s1.epgz"
        ... )
        >>> print(context.to_prompt_text())
    """

    def __init__(self):
        """Initialize the context provider."""
        pass

    def get_hierarchical_context(
        self,
        epgz_cache_path: str,
    ) -> HierarchicalContext:
        """Get hierarchical context from a cached EPGZ file.

        Args:
            epgz_cache_path: Local path to the cached EPGZ file.

        Returns:
            HierarchicalContext: The hierarchical context, or empty if failed.
        """
        from pathlib import Path

        cache_path = Path(epgz_cache_path)
        if not cache_path.exists():
            logger.warning(f"EPGZ cache file not found: {epgz_cache_path}")
            return HierarchicalContext()

        try:
            epgz_bytes = cache_path.read_bytes()
            return self._parse_epgz(epgz_bytes)
        except Exception as e:
            logger.error(f"Failed to parse EPGZ file: {e}")
            return HierarchicalContext()

    def _parse_epgz(self, epgz_bytes: bytes) -> HierarchicalContext:
        """Parse EPGZ bytes and extract hierarchy.

        Args:
            epgz_bytes: EPGZ file content.

        Returns:
            HierarchicalContext: Parsed hierarchical context.
        """
        from .pencil_generator import EPGZParser

        parser = EPGZParser()
        screens = parser.parse_epgz(epgz_bytes)

        if screens:
            return HierarchicalContext(screens=screens, source="epgz")
        return HierarchicalContext()


# Backward compatibility alias
PencilContextProvider = EPGZContextProvider


def infer_hierarchy_from_state(state: dict) -> HierarchicalContext:
    """Infer hierarchy from flat design state.

    This is a fallback when MCP is not available. It attempts to
    group elements by their positions (elements inside container bounds).

    Args:
        state: Design state dict with "pages" and "elements".

    Returns:
        HierarchicalContext: Inferred hierarchy based on positions.
    """
    screens = []

    for page in state.get("pages", []):
        screen = {
            'id': page.get('id', ''),
            'name': page.get('name', 'Unnamed Page'),
            'type': 'frame',
            'width': page.get('width', 1440),
            'height': page.get('height', 900),
            'children': [],
        }

        # Collect elements for this page
        page_elements = []
        for elem_id, elem in state.get("elements", {}).items():
            if elem.get("pageId") == page.get("id"):
                page_elements.append({**elem, "id": elem_id})

        # Sort by area (larger = potential containers)
        page_elements.sort(
            key=lambda e: (e.get('w', 0) * e.get('h', 0)),
            reverse=True
        )

        # Simple containment check
        used_ids = set()
        containers = []

        for elem in page_elements:
            if elem['id'] in used_ids:
                continue

            elem_node = _convert_element_to_node(elem)

            # Check if this element contains others
            children = []
            for other in page_elements:
                if other['id'] != elem['id'] and other['id'] not in used_ids:
                    if _is_contained(other, elem):
                        children.append(_convert_element_to_node(other))
                        used_ids.add(other['id'])

            if children:
                elem_node['children'] = children

            containers.append(elem_node)
            used_ids.add(elem['id'])

        screen['children'] = containers
        screens.append(screen)

    return HierarchicalContext(screens=screens, source="inferred")


def _convert_element_to_node(elem: dict) -> dict:
    """Convert a flat element to a node dict.

    Args:
        elem: Element dictionary.

    Returns:
        dict: Node dictionary.
    """
    node = {
        'id': elem.get('id', ''),
        'type': elem.get('type', 'unknown'),
        'name': elem.get('text') or elem.get('placeholder') or elem.get('id', ''),
    }

    for key in ['x', 'y', 'w', 'h', 'text']:
        if key in elem:
            node[key] = elem[key]

    return node


def _is_contained(inner: dict, outer: dict) -> bool:
    """Check if inner element is contained within outer element.

    Args:
        inner: Potential child element.
        outer: Potential parent element.

    Returns:
        bool: True if inner is within outer's bounds.
    """
    ix, iy = inner.get('x', 0), inner.get('y', 0)
    iw, ih = inner.get('w', 0), inner.get('h', 0)
    ox, oy = outer.get('x', 0), outer.get('y', 0)
    ow, oh = outer.get('w', 0), outer.get('h', 0)

    # Inner must be fully within outer
    return (
        ix >= ox
        and iy >= oy
        and (ix + iw) <= (ox + ow)
        and (iy + ih) <= (oy + oh)
    )
