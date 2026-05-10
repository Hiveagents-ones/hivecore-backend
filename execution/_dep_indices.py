# -*- coding: utf-8 -*-
"""Helper for computing parent-requirement indices.

Extracted from the now-deleted ``execution/suggest_agents_stream.py``
because ``execution/tasks.py:suggest_agents_task`` (also deleted in this
plan) was the only consumer; isolating the function lets us delete
``suggest_agents_stream.py`` without breaking imports if any other
caller is added in the future.
"""

from typing import Any


def _compute_parent_requirement_indices(
    assigned_requirements: list[str | int],
    requirements: list[dict[str, Any]],
) -> list[int]:
    """Compute parent requirement node indices for a role.

    Supports multiple formats for assigned_requirements:
    - Integer indices (1-based, as returned by LLM): [1, 2, 3]
    - String indices: ["1", "2", "3"]
    - ID strings: ["req-123", "req-456"]
    - Content text: ["需求内容"]

    Args:
        assigned_requirements: LLM-returned assigned requirements.
        requirements: Original requirement list.

    Returns:
        List of requirement indices (0-based).
    """
    if not assigned_requirements:
        # No assignment info, return all requirement indices
        return list(range(len(requirements)))

    total_reqs = len(requirements)
    indices = []

    for item in assigned_requirements:
        matched_idx = None

        # Try 1: Direct integer (1-based index from LLM)
        if isinstance(item, int):
            # Convert 1-based to 0-based
            zero_based = item - 1
            if 0 <= zero_based < total_reqs:
                matched_idx = zero_based

        # Try 2: String that looks like a number (1-based)
        elif isinstance(item, str):
            item_str = item.strip()

            # Check if it's a pure number string
            if item_str.isdigit():
                one_based = int(item_str)
                zero_based = one_based - 1
                if 0 <= zero_based < total_reqs:
                    matched_idx = zero_based

            # Try ID match or content match
            if matched_idx is None:
                for idx, req in enumerate(requirements):
                    # ID match
                    if str(req.get("id", "")) == item_str:
                        matched_idx = idx
                        break
                    # Exact content match
                    content = req.get("content", "")
                    if content == item_str:
                        matched_idx = idx
                        break
                    # Contains match (only if item is long enough to be meaningful)
                    if len(item_str) >= 4 and (item_str in content or content in item_str):
                        matched_idx = idx
                        break

        if matched_idx is not None:
            indices.append(matched_idx)

    # Deduplicate and sort; fallback to all indices if no matches
    return sorted(set(indices)) if indices else list(range(len(requirements)))
