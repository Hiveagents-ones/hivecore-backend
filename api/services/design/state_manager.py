# -*- coding: utf-8 -*-
"""Design state manager for Pencil prototype generation.

Manages the design state JSON structure and applies operations
from the streaming LLM output.

State structure:
{
    "pages": [
        {"id": "p1", "name": "登录页", "width": 1440, "height": 900}
    ],
    "elements": {
        "e1": {
            "type": "rect",
            "pageId": "p1",
            "x": 100,
            "y": 100,
            "w": 200,
            "h": 100,
            "fill": "#FFFFFF",
            "stroke": "#000000",
            "strokeWidth": 1,
            "cornerRadius": 0
        }
    }
}

Operation format (JSON Lines from LLM):
{"event":"page_start","page":{"id":"p1","name":"登录页","width":1440,"height":900}}
{"event":"element","op":"add","element":{"id":"e1","type":"rect",...}}
{"event":"element","op":"update","elementId":"e1","changes":{"fill":"#FF0000"}}
{"event":"element","op":"delete","elementId":"e2"}
{"event":"page_end","pageId":"p1"}
{"event":"done"}
"""

from __future__ import annotations

import copy
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

logger = logging.getLogger(__name__)


@dataclass
class OperationResult:
    """Result of applying an operation.

    Attributes:
        success: Whether the operation was applied successfully.
        error: Error message if the operation failed.
        inverse_op: The inverse operation for undo support.
    """

    success: bool
    error: str = ""
    inverse_op: dict[str, Any] | None = None
    extra_ops: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class DesignState:
    """In-memory representation of design state.

    Attributes:
        pages: List of page definitions.
        elements: Dictionary of element ID to element data.
    """

    pages: list[dict[str, Any]] = field(default_factory=list)
    elements: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for JSON serialization.

        Returns:
            dict: The state as a dictionary.
        """
        return {
            "pages": self.pages,
            "elements": self.elements,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DesignState":
        """Create from dictionary.

        Args:
            data: Dictionary containing pages and elements.

        Returns:
            DesignState: The loaded state.
        """
        return cls(
            pages=data.get("pages", []),
            elements=data.get("elements", {}),
        )


class DesignStateManager:
    """Manages design state and applies operations.

    This class provides methods to:
    - Apply streaming operations from LLM output
    - Track operation history for undo support
    - Save state to database
    - Generate element IDs

    Example:
        >>> from api.models import DesignSession
        >>> session = DesignSession.objects.get(id="...")
        >>> manager = DesignStateManager(session)
        >>> result = manager.apply_operation({
        ...     "event": "element",
        ...     "op": "add",
        ...     "element": {"id": "e1", "type": "rect", ...}
        ... })
        >>> if result.success:
        ...     manager.save()
    """

    def __init__(self, session: Any):
        """Initialize the state manager.

        Args:
            session: DesignSession model instance.
        """
        self.session = session
        self.state = DesignState.from_dict(session.current_state or {})
        self.operation_history: list[dict[str, Any]] = []
        self._current_page_id: str | None = None

    def apply_operation(self, op: dict[str, Any]) -> OperationResult:
        """Apply a single operation to the state.

        Args:
            op: Operation dictionary from LLM output.

        Returns:
            OperationResult: Result indicating success/failure and inverse op.
        """
        event = op.get("event")

        if event == "page_start":
            return self._apply_page_start(op)
        elif event == "page_end":
            return self._apply_page_end(op)
        elif event == "element":
            return self._apply_element_operation(op)
        elif event == "page_content":
            return self._apply_page_content(op)
        elif event == "done":
            return OperationResult(success=True)
        else:
            return OperationResult(
                success=False,
                error=f"Unknown event type: {event}",
            )

    def _apply_page_start(self, op: dict[str, Any]) -> OperationResult:
        """Apply page_start operation.

        Args:
            op: Operation with page definition.

        Returns:
            OperationResult: Result of the operation.
        """
        page = op.get("page", {})
        page_id = page.get("id")

        if not page_id:
            page_id = self._generate_id("p")
            page["id"] = page_id

        # Check if page already exists
        existing_idx = None
        for idx, p in enumerate(self.state.pages):
            if p.get("id") == page_id:
                existing_idx = idx
                break

        if existing_idx is not None:
            # Update existing page
            old_page = copy.deepcopy(self.state.pages[existing_idx])
            self.state.pages[existing_idx].update(page)
            inverse_op = {
                "event": "page_start",
                "page": old_page,
            }
        else:
            # Add new page
            self.state.pages.append(page)
            inverse_op = {
                "event": "_page_delete",
                "pageId": page_id,
            }

        self._current_page_id = page_id
        self.operation_history.append(op)

        return OperationResult(success=True, inverse_op=inverse_op)

    def _apply_page_end(self, op: dict[str, Any]) -> OperationResult:
        """Apply page_end operation.

        Auto-expands page height to fit all elements with padding.
        This ensures long pages (e.g. landing pages, dashboards) are never
        clipped, regardless of the initial height the LLM specified.

        Args:
            op: Operation with pageId.

        Returns:
            OperationResult: Result of the operation.
        """
        page_id = op.get("pageId") or self._current_page_id

        # Final safety net: scan all elements in case incremental expand missed any
        if page_id:
            _BOTTOM_PADDING = 80
            page = None
            for p in self.state.pages:
                if p.get("id") == page_id:
                    page = p
                    break
            if page:
                max_bottom = max(
                    (self._element_bottom(el)
                     for el in self.state.elements.values()
                     if el.get("pageId") == page_id),
                    default=0,
                )
                needed = int(max_bottom + _BOTTOM_PADDING)
                if needed > page.get("height", 900):
                    page["height"] = needed

        self._current_page_id = None
        self.operation_history.append(op)
        return OperationResult(success=True)

    def _apply_page_content(self, op: dict[str, Any]) -> OperationResult:
        """Append streamed HTML content to an html-type page.

        Args:
            op: Operation with pageId, op="append" and html chunk.

        Returns:
            OperationResult: Result of the operation.
        """
        page_id = op.get("pageId") or self._current_page_id
        if not page_id:
            return OperationResult(
                success=False,
                error="pageId is required for page_content operation",
            )

        page = None
        for p in self.state.pages:
            if p.get("id") == page_id:
                page = p
                break
        if page is None:
            return OperationResult(
                success=False,
                error=f"Page with ID {page_id} not found",
            )

        if op.get("op", "append") == "replace":
            # Reset accumulated html (new document boundary) — prevents two
            # full documents from being concatenated into one broken page.
            page["html"] = op.get("html") or ""
        else:
            page["html"] = (page.get("html") or "") + (op.get("html") or "")

        self.operation_history.append(op)
        return OperationResult(success=True)

    def _element_bottom(self, el: dict[str, Any]) -> float:
        """Calculate the bottom edge Y coordinate of an element.

        Args:
            el: Element dictionary.

        Returns:
            `float`: The bottom Y coordinate.
        """
        el_type = el.get("type", "")
        if el_type == "line":
            return max(el.get("y1", 0), el.get("y2", 0))
        elif el_type == "circle":
            return el.get("cy", 0) + el.get("r", 0)
        else:
            y = el.get("y", 0)
            h = el.get("h", 0)
            if not h and el_type == "text":
                h = el.get("fontSize", 16)
            return y + h

    def _maybe_expand_for_element(
        self, element: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Expand page height if a single element extends beyond bounds.

        Called after each element add during streaming. Returns a
        page_start update op so the frontend can resize in real-time.

        Args:
            element: The just-added element.

        Returns:
            `list[dict]`: Extra ops to publish (empty or one page_start).
        """
        _BOTTOM_PADDING = 80

        page_id = element.get("pageId") or self._current_page_id
        if not page_id:
            return []

        page = None
        for p in self.state.pages:
            if p.get("id") == page_id:
                page = p
                break
        if not page:
            return []

        el_bottom = self._element_bottom(element)
        needed = int(el_bottom + _BOTTOM_PADDING)
        current_height = page.get("height", 900)

        if needed > current_height:
            page["height"] = needed
            # Return a page_start op so the frontend updates the canvas size
            return [{
                "event": "page_start",
                "page": {"id": page_id, "height": needed},
            }]

        return []

    def _apply_element_operation(self, op: dict[str, Any]) -> OperationResult:
        """Apply element operation (add/update/delete).

        Args:
            op: Operation with op type and element data.

        Returns:
            OperationResult: Result of the operation.
        """
        operation = op.get("op")

        # Infer op when LLM omits it (common with some models)
        if not operation:
            if op.get("element"):
                operation = "add"
                op["op"] = "add"
            elif op.get("changes") and op.get("elementId"):
                operation = "update"
                op["op"] = "update"
            elif op.get("elementId") and not op.get("element") and not op.get("changes"):
                operation = "delete"
                op["op"] = "delete"

        if operation == "add":
            return self._apply_element_add(op)
        elif operation == "update":
            return self._apply_element_update(op)
        elif operation == "delete":
            return self._apply_element_delete(op)
        else:
            return OperationResult(
                success=False,
                error=f"Unknown element operation: {operation}, keys: {list(op.keys())}",
            )

    def _apply_element_add(self, op: dict[str, Any]) -> OperationResult:
        """Add a new element.

        Args:
            op: Operation with element data.

        Returns:
            OperationResult: Result of the operation.
        """
        element = op.get("element", {})
        element_id = element.get("id")

        if not element_id:
            element_id = self._generate_id("e")
            element["id"] = element_id

        # Set default pageId if not specified
        if not element.get("pageId") and self._current_page_id:
            element["pageId"] = self._current_page_id

        # Check for duplicate
        if element_id in self.state.elements:
            return OperationResult(
                success=False,
                error=f"Element with ID {element_id} already exists",
            )

        self.state.elements[element_id] = element
        self.operation_history.append(op)

        inverse_op = {
            "event": "element",
            "op": "delete",
            "elementId": element_id,
        }

        # Auto-expand page height if this element extends beyond bounds
        extra_ops = self._maybe_expand_for_element(element)

        return OperationResult(
            success=True, inverse_op=inverse_op, extra_ops=extra_ops,
        )

    def _apply_element_update(self, op: dict[str, Any]) -> OperationResult:
        """Update an existing element.

        Args:
            op: Operation with elementId and changes.

        Returns:
            OperationResult: Result of the operation.
        """
        element_id = op.get("elementId")
        changes = op.get("changes", {})

        if not element_id:
            return OperationResult(
                success=False,
                error="elementId is required for update operation",
            )

        if element_id not in self.state.elements:
            return OperationResult(
                success=False,
                error=f"Element with ID {element_id} not found",
            )

        # Store old values for inverse operation
        old_values = {}
        for key in changes:
            if key in self.state.elements[element_id]:
                old_values[key] = self.state.elements[element_id][key]

        # Apply changes (filter out None values to avoid overwriting valid properties)
        filtered_changes = {k: v for k, v in changes.items() if v is not None}
        self.state.elements[element_id].update(filtered_changes)
        self.operation_history.append(op)

        inverse_op = {
            "event": "element",
            "op": "update",
            "elementId": element_id,
            "changes": old_values,
        }

        return OperationResult(success=True, inverse_op=inverse_op)

    def _apply_element_delete(self, op: dict[str, Any]) -> OperationResult:
        """Delete an element.

        Args:
            op: Operation with elementId.

        Returns:
            OperationResult: Result of the operation.
        """
        element_id = op.get("elementId")

        if not element_id:
            return OperationResult(
                success=False,
                error="elementId is required for delete operation",
            )

        if element_id not in self.state.elements:
            return OperationResult(
                success=False,
                error=f"Element with ID {element_id} not found",
            )

        # Store element for inverse operation
        deleted_element = copy.deepcopy(self.state.elements[element_id])
        del self.state.elements[element_id]

        # Clean up references from group children
        for elem in self.state.elements.values():
            if elem.get("type") == "group" and element_id in (elem.get("children") or []):
                elem["children"] = [c for c in elem["children"] if c != element_id]

        self.operation_history.append(op)

        inverse_op = {
            "event": "element",
            "op": "add",
            "element": deleted_element,
        }

        return OperationResult(success=True, inverse_op=inverse_op)

    def _generate_id(self, prefix: str) -> str:
        """Generate a unique ID with the given prefix.

        Args:
            prefix: ID prefix (e.g., 'p' for pages, 'e' for elements).

        Returns:
            str: Generated ID.
        """
        return f"{prefix}_{uuid.uuid4().hex[:8]}"

    def save(self) -> None:
        """Save the current state to the database.

        Note: version is expected to be incremented externally (e.g. per-operation
        in tools.py) before calling save. This method only persists the current
        version value.
        """
        self.session.current_state = self.state.to_dict()
        self.session.save(update_fields=["current_state", "version", "updated_at"])

    def get_state(self) -> dict[str, Any]:
        """Get the current state as a dictionary.

        Returns:
            dict: The current design state.
        """
        return self.state.to_dict()

    def get_element(self, element_id: str) -> dict[str, Any] | None:
        """Get an element by ID.

        Args:
            element_id: The element ID.

        Returns:
            dict | None: The element data or None if not found.
        """
        return self.state.elements.get(element_id)

    def get_page(self, page_id: str) -> dict[str, Any] | None:
        """Get a page by ID.

        Args:
            page_id: The page ID.

        Returns:
            dict | None: The page data or None if not found.
        """
        for page in self.state.pages:
            if page.get("id") == page_id:
                return page
        return None

    def get_elements_by_page(self, page_id: str) -> list[dict[str, Any]]:
        """Get all elements on a specific page.

        Args:
            page_id: The page ID.

        Returns:
            list: List of elements on the page.
        """
        return [
            elem
            for elem in self.state.elements.values()
            if elem.get("pageId") == page_id
        ]

    def clear(self) -> None:
        """Clear the entire design state."""
        self.state = DesignState()
        self.operation_history.clear()
        self._current_page_id = None
