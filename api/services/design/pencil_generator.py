# -*- coding: utf-8 -*-
"""Pencil EPGZ file generator.

Generates Pencil-compatible .epgz files from design state.
EPGZ format is a gzip-compressed XML file.

Pencil file structure:
- content.xml: Main design content
- Document structure follows Pencil's XML schema
"""

from __future__ import annotations

import gzip
import io
import logging
import uuid
import xml.etree.ElementTree as ET
from typing import Any

logger = logging.getLogger(__name__)

# Pencil XML namespaces
PENCIL_NS = "http://www.evolus.vn/Namespace/Pencil"
XLINK_NS = "http://www.w3.org/1999/xlink"
P_NS = "http://www.evolus.vn/Namespace/p"

# Default canvas colors
DEFAULT_CANVAS_COLOR = "#FFFFFF"
DEFAULT_STROKE_COLOR = "#000000"


class PencilGenerator:
    """Generator for Pencil EPGZ files.

    Converts design state JSON to Pencil-compatible XML format
    and compresses it as EPGZ.

    Example:
        >>> generator = PencilGenerator()
        >>> state = {
        ...     "pages": [{"id": "p1", "name": "Page 1", "width": 800, "height": 600}],
        ...     "elements": {"e1": {"type": "rect", "x": 0, "y": 0, "w": 100, "h": 50}}
        ... }
        >>> epgz_bytes = generator.generate_epgz(state)
    """

    def __init__(self):
        """Initialize the generator."""
        self.doc_id = str(uuid.uuid4())

    def generate_epgz(self, state: dict[str, Any]) -> bytes:
        """Generate EPGZ file from design state.

        Args:
            state: Design state with pages and elements.

        Returns:
            bytes: Gzip-compressed XML content.
        """
        # Create XML document
        xml_content = self._generate_xml(state)

        # Compress with gzip
        buffer = io.BytesIO()
        with gzip.GzipFile(fileobj=buffer, mode="wb") as gz:
            gz.write(xml_content.encode("utf-8"))

        return buffer.getvalue()

    def _generate_xml(self, state: dict[str, Any]) -> str:
        """Generate Pencil XML content.

        Args:
            state: Design state with pages and elements.

        Returns:
            str: XML content string.
        """
        # Register namespaces
        ET.register_namespace("", PENCIL_NS)
        ET.register_namespace("xlink", XLINK_NS)
        ET.register_namespace("p", P_NS)

        # Create root document element
        root = ET.Element(
            "Document",
            {
                "xmlns": PENCIL_NS,
                "xmlns:xlink": XLINK_NS,
                "xmlns:p": P_NS,
                "version": "3",
                "id": self.doc_id,
            },
        )

        # Add properties
        props = ET.SubElement(root, "Properties")
        self._add_property(props, "fileName", "design.epgz")
        self._add_property(props, "activePageIndex", "0")

        # Add pages
        pages = state.get("pages", [])
        elements = state.get("elements", {})

        if not pages:
            # Create default page if none exists
            pages = [{"id": "p1", "name": "Page 1", "width": 1440, "height": 900}]

        for idx, page in enumerate(pages):
            self._add_page(root, page, elements, idx)

        # Convert to string
        return ET.tostring(root, encoding="unicode", xml_declaration=True)

    def _add_property(self, parent: ET.Element, name: str, value: str) -> None:
        """Add a property element.

        Args:
            parent: Parent element.
            name: Property name.
            value: Property value.
        """
        prop = ET.SubElement(parent, "Property", {"name": name})
        prop.text = value

    def _add_page(
        self,
        parent: ET.Element,
        page: dict[str, Any],
        elements: dict[str, dict[str, Any]],
        index: int,
    ) -> None:
        """Add a page element with its contents.

        Args:
            parent: Parent document element.
            page: Page definition.
            elements: All elements dictionary.
            index: Page index.
        """
        page_id = page.get("id", f"page_{index}")
        page_name = page.get("name", f"Page {index + 1}")
        width = page.get("width", 1440)
        height = page.get("height", 900)

        page_elem = ET.SubElement(
            parent,
            "Page",
            {
                "id": page_id,
                "name": page_name,
            },
        )

        # Add page properties
        props = ET.SubElement(page_elem, "Properties")
        self._add_property(props, "width", str(width))
        self._add_property(props, "height", str(height))
        self._add_property(props, "background", DEFAULT_CANVAS_COLOR)

        # Add content
        content = ET.SubElement(page_elem, "Content")

        # Filter elements for this page
        page_elements = {
            eid: elem
            for eid, elem in elements.items()
            if elem.get("pageId") == page_id or not elem.get("pageId")
        }

        for elem_id, elem in page_elements.items():
            self._add_element(content, elem_id, elem)

    def _add_element(
        self,
        parent: ET.Element,
        elem_id: str,
        elem: dict[str, Any],
    ) -> None:
        """Add an element to the content.

        Args:
            parent: Parent content element.
            elem_id: Element ID.
            elem: Element definition.
        """
        elem_type = elem.get("type", "rect")

        # Create shape element
        shape = ET.SubElement(
            parent,
            "Shape",
            {
                "id": elem_id,
                "type": self._map_element_type(elem_type),
            },
        )

        # Add transform (position)
        x = elem.get("x", 0)
        y = elem.get("y", 0)
        transform = ET.SubElement(shape, "Transform")
        transform.text = f"translate({x}, {y})"

        # Add properties based on type
        props = ET.SubElement(shape, "Properties")

        if elem_type == "rect":
            self._add_rect_properties(props, elem)
        elif elem_type == "text":
            self._add_text_properties(props, elem)
        elif elem_type == "button":
            self._add_button_properties(props, elem)
        elif elem_type == "input":
            self._add_input_properties(props, elem)
        elif elem_type == "image":
            self._add_image_properties(props, elem)
        elif elem_type == "circle":
            self._add_circle_properties(props, elem)
        elif elem_type == "line":
            self._add_line_properties(props, elem)
        else:
            # Default to rect properties
            self._add_rect_properties(props, elem)

    def _map_element_type(self, elem_type: str) -> str:
        """Map internal element type to Pencil shape type.

        Args:
            elem_type: Internal element type.

        Returns:
            str: Pencil shape type.
        """
        type_map = {
            "rect": "Pencil:Rectangle",
            "text": "Pencil:PlainText",
            "button": "Pencil:Button",
            "input": "Pencil:TextBox",
            "image": "Pencil:Image",
            "circle": "Pencil:Circle",
            "line": "Pencil:Line",
            "icon": "Pencil:Icon",
            "group": "Pencil:Group",
        }
        return type_map.get(elem_type, "Pencil:Rectangle")

    def _add_rect_properties(
        self, parent: ET.Element, elem: dict[str, Any]
    ) -> None:
        """Add rectangle properties.

        Args:
            parent: Properties element.
            elem: Element definition.
        """
        self._add_property(parent, "box", self._format_box(elem))
        self._add_property(parent, "fillColor", elem.get("fill", DEFAULT_CANVAS_COLOR))
        self._add_property(
            parent, "strokeColor", elem.get("stroke", DEFAULT_STROKE_COLOR)
        )
        self._add_property(parent, "strokeWidth", str(elem.get("strokeWidth", 1)))
        self._add_property(parent, "cornerRadius", str(elem.get("cornerRadius", 0)))
        self._add_property(parent, "opacity", str(elem.get("opacity", 1)))

    def _add_text_properties(
        self, parent: ET.Element, elem: dict[str, Any]
    ) -> None:
        """Add text properties.

        Args:
            parent: Properties element.
            elem: Element definition.
        """
        self._add_property(parent, "text", elem.get("text", ""))
        self._add_property(parent, "fontSize", str(elem.get("fontSize", 14)))
        self._add_property(parent, "fontFamily", elem.get("fontFamily", "Arial"))
        self._add_property(parent, "fontWeight", elem.get("fontWeight", "normal"))
        self._add_property(parent, "fillColor", elem.get("fill", "#000000"))
        self._add_property(parent, "textAlign", elem.get("textAlign", "left"))

    def _add_button_properties(
        self, parent: ET.Element, elem: dict[str, Any]
    ) -> None:
        """Add button properties.

        Args:
            parent: Properties element.
            elem: Element definition.
        """
        self._add_property(parent, "box", self._format_box(elem))
        self._add_property(parent, "text", elem.get("text", "Button"))
        self._add_property(parent, "fillColor", elem.get("fill", "#007AFF"))
        self._add_property(parent, "textColor", elem.get("textColor", "#FFFFFF"))
        self._add_property(parent, "cornerRadius", str(elem.get("cornerRadius", 4)))
        self._add_property(parent, "fontSize", str(elem.get("fontSize", 14)))

    def _add_input_properties(
        self, parent: ET.Element, elem: dict[str, Any]
    ) -> None:
        """Add input field properties.

        Args:
            parent: Properties element.
            elem: Element definition.
        """
        self._add_property(parent, "box", self._format_box(elem))
        self._add_property(parent, "placeholder", elem.get("placeholder", ""))
        self._add_property(
            parent, "borderColor", elem.get("borderColor", "#CCCCCC")
        )
        self._add_property(parent, "borderWidth", str(elem.get("borderWidth", 1)))
        self._add_property(parent, "cornerRadius", str(elem.get("cornerRadius", 4)))
        self._add_property(parent, "fontSize", str(elem.get("fontSize", 14)))

    def _add_image_properties(
        self, parent: ET.Element, elem: dict[str, Any]
    ) -> None:
        """Add image placeholder properties.

        Args:
            parent: Properties element.
            elem: Element definition.
        """
        self._add_property(parent, "box", self._format_box(elem))
        self._add_property(parent, "placeholder", elem.get("placeholder", "Image"))
        self._add_property(
            parent, "borderColor", elem.get("borderColor", "#E0E0E0")
        )

    def _add_circle_properties(
        self, parent: ET.Element, elem: dict[str, Any]
    ) -> None:
        """Add circle properties.

        Args:
            parent: Properties element.
            elem: Element definition.
        """
        cx = elem.get("cx", 0)
        cy = elem.get("cy", 0)
        r = elem.get("r", 50)

        self._add_property(parent, "cx", str(cx))
        self._add_property(parent, "cy", str(cy))
        self._add_property(parent, "r", str(r))
        self._add_property(parent, "fillColor", elem.get("fill", DEFAULT_CANVAS_COLOR))
        self._add_property(
            parent, "strokeColor", elem.get("stroke", DEFAULT_STROKE_COLOR)
        )
        self._add_property(parent, "strokeWidth", str(elem.get("strokeWidth", 1)))

    def _add_line_properties(
        self, parent: ET.Element, elem: dict[str, Any]
    ) -> None:
        """Add line properties.

        Args:
            parent: Properties element.
            elem: Element definition.
        """
        x1 = elem.get("x1", 0)
        y1 = elem.get("y1", 0)
        x2 = elem.get("x2", 100)
        y2 = elem.get("y2", 0)

        self._add_property(parent, "x1", str(x1))
        self._add_property(parent, "y1", str(y1))
        self._add_property(parent, "x2", str(x2))
        self._add_property(parent, "y2", str(y2))
        self._add_property(
            parent, "strokeColor", elem.get("stroke", DEFAULT_STROKE_COLOR)
        )
        self._add_property(parent, "strokeWidth", str(elem.get("strokeWidth", 1)))

    def _format_box(self, elem: dict[str, Any]) -> str:
        """Format element dimensions as box property.

        Args:
            elem: Element definition.

        Returns:
            str: Box property value (width,height).
        """
        w = elem.get("w", 100)
        h = elem.get("h", 50)
        return f"{w},{h}"


def generate_epgz_from_state(state: dict[str, Any]) -> bytes:
    """Convenience function to generate EPGZ from state.

    Args:
        state: Design state with pages and elements.

    Returns:
        bytes: Gzip-compressed XML content.
    """
    generator = PencilGenerator()
    return generator.generate_epgz(state)


class EPGZParser:
    """Parser for Pencil EPGZ files.

    Extracts hierarchical structure from EPGZ files for LLM context.

    Example:
        >>> parser = EPGZParser()
        >>> hierarchy = parser.parse_epgz(epgz_bytes)
        >>> print(hierarchy)
        [{'id': 'p1', 'name': 'Page 1', 'children': [...]}]
    """

    # Reverse mapping from Pencil types to internal types
    TYPE_REVERSE_MAP = {
        "Pencil:Rectangle": "rect",
        "Pencil:PlainText": "text",
        "Pencil:Button": "button",
        "Pencil:TextBox": "input",
        "Pencil:Image": "image",
        "Pencil:Circle": "circle",
        "Pencil:Line": "line",
        "Pencil:Icon": "icon",
        "Pencil:Group": "group",
    }

    def parse_epgz(self, epgz_bytes: bytes) -> list[dict[str, Any]]:
        """Parse EPGZ file and extract hierarchical structure.

        Args:
            epgz_bytes: Gzip-compressed EPGZ content.

        Returns:
            list[dict]: List of page dictionaries with nested elements.
        """
        try:
            # Decompress gzip
            buffer = io.BytesIO(epgz_bytes)
            with gzip.GzipFile(fileobj=buffer, mode="rb") as gz:
                xml_content = gz.read().decode("utf-8")

            # Parse XML
            root = ET.fromstring(xml_content)

            # Extract pages
            pages = []
            for page_elem in root.findall(".//{%s}Page" % PENCIL_NS):
                page = self._parse_page(page_elem)
                if page:
                    pages.append(page)

            # If no pages found with namespace, try without
            if not pages:
                for page_elem in root.findall(".//Page"):
                    page = self._parse_page(page_elem)
                    if page:
                        pages.append(page)

            return pages

        except Exception as e:
            logger.warning(f"Failed to parse EPGZ: {e}")
            return []

    def _parse_page(self, page_elem: ET.Element) -> dict[str, Any] | None:
        """Parse a page element.

        Args:
            page_elem: Page XML element.

        Returns:
            dict | None: Page dictionary with elements.
        """
        page_id = page_elem.get("id", "")
        page_name = page_elem.get("name", "Unnamed Page")

        # Get page dimensions from properties
        width = 1440
        height = 900
        props_elem = page_elem.find("Properties") or page_elem.find(
            "{%s}Properties" % PENCIL_NS
        )
        if props_elem is not None:
            width = self._get_property_value(props_elem, "width", 1440)
            height = self._get_property_value(props_elem, "height", 900)

        # Parse shapes/elements
        elements = []
        content_elem = page_elem.find("Content") or page_elem.find(
            "{%s}Content" % PENCIL_NS
        )
        if content_elem is not None:
            for shape_elem in content_elem:
                if "Shape" in shape_elem.tag:
                    elem = self._parse_shape(shape_elem)
                    if elem:
                        elements.append(elem)

        # Build hierarchy based on containment
        hierarchy = self._build_hierarchy(elements)

        return {
            "id": page_id,
            "name": page_name,
            "type": "frame",
            "width": width,
            "height": height,
            "children": hierarchy,
        }

    def _parse_shape(self, shape_elem: ET.Element) -> dict[str, Any] | None:
        """Parse a shape element.

        Args:
            shape_elem: Shape XML element.

        Returns:
            dict | None: Element dictionary.
        """
        elem_id = shape_elem.get("id", "")
        pencil_type = shape_elem.get("type", "Pencil:Rectangle")
        elem_type = self.TYPE_REVERSE_MAP.get(pencil_type, "rect")

        # Parse transform for position
        x, y = 0, 0
        transform_elem = shape_elem.find("Transform") or shape_elem.find(
            "{%s}Transform" % PENCIL_NS
        )
        if transform_elem is not None and transform_elem.text:
            x, y = self._parse_transform(transform_elem.text)

        # Parse properties for size and content
        w, h = 100, 50
        name = elem_id
        props_elem = shape_elem.find("Properties") or shape_elem.find(
            "{%s}Properties" % PENCIL_NS
        )
        if props_elem is not None:
            # Get box dimensions
            box = self._get_property_text(props_elem, "box")
            if box and "," in box:
                parts = box.split(",")
                try:
                    w = int(float(parts[0]))
                    h = int(float(parts[1]))
                except (ValueError, IndexError):
                    pass

            # Get text/name
            text = self._get_property_text(props_elem, "text")
            if text:
                name = text
            placeholder = self._get_property_text(props_elem, "placeholder")
            if placeholder and not text:
                name = placeholder

        return {
            "id": elem_id,
            "type": elem_type,
            "name": name,
            "x": x,
            "y": y,
            "w": w,
            "h": h,
        }

    def _parse_transform(self, transform_str: str) -> tuple[int, int]:
        """Parse transform string to extract x, y coordinates.

        Args:
            transform_str: Transform string like "translate(100, 200)".

        Returns:
            tuple[int, int]: (x, y) coordinates.
        """
        import re

        match = re.search(r"translate\s*\(\s*(-?\d+\.?\d*)\s*,\s*(-?\d+\.?\d*)\s*\)", transform_str)
        if match:
            try:
                return int(float(match.group(1))), int(float(match.group(2)))
            except ValueError:
                pass
        return 0, 0

    def _get_property_value(
        self, props_elem: ET.Element, name: str, default: int
    ) -> int:
        """Get integer property value.

        Args:
            props_elem: Properties XML element.
            name: Property name.
            default: Default value.

        Returns:
            int: Property value.
        """
        text = self._get_property_text(props_elem, name)
        if text:
            try:
                return int(float(text))
            except ValueError:
                pass
        return default

    def _get_property_text(
        self, props_elem: ET.Element, name: str
    ) -> str | None:
        """Get property text value.

        Args:
            props_elem: Properties XML element.
            name: Property name.

        Returns:
            str | None: Property text or None.
        """
        # Try with namespace
        for prop in props_elem.findall("{%s}Property" % PENCIL_NS):
            if prop.get("name") == name:
                return prop.text
        # Try without namespace
        for prop in props_elem.findall("Property"):
            if prop.get("name") == name:
                return prop.text
        return None

    def _build_hierarchy(self, elements: list[dict]) -> list[dict]:
        """Build hierarchical structure based on element containment.

        Elements that fully contain other elements become their parents.

        Args:
            elements: Flat list of elements with x, y, w, h.

        Returns:
            list[dict]: Hierarchical structure with children.
        """
        if not elements:
            return []

        # Sort by area (larger first = potential containers)
        sorted_elements = sorted(
            elements,
            key=lambda e: e.get("w", 0) * e.get("h", 0),
            reverse=True,
        )

        # Track which elements have been assigned as children
        used_ids = set()
        result = []

        for elem in sorted_elements:
            if elem["id"] in used_ids:
                continue

            # Find children (elements contained within this one)
            children = []
            for other in sorted_elements:
                if other["id"] != elem["id"] and other["id"] not in used_ids:
                    if self._is_contained(other, elem):
                        children.append(other.copy())
                        used_ids.add(other["id"])

            # Add children recursively
            elem_copy = elem.copy()
            if children:
                elem_copy["children"] = self._build_hierarchy(children)

            result.append(elem_copy)
            used_ids.add(elem["id"])

        return result

    def _is_contained(self, inner: dict, outer: dict) -> bool:
        """Check if inner element is contained within outer element.

        Args:
            inner: Potential child element.
            outer: Potential parent element.

        Returns:
            bool: True if inner is fully within outer.
        """
        ix, iy = inner.get("x", 0), inner.get("y", 0)
        iw, ih = inner.get("w", 0), inner.get("h", 0)
        ox, oy = outer.get("x", 0), outer.get("y", 0)
        ow, oh = outer.get("w", 0), outer.get("h", 0)

        # Inner must be fully within outer (with small margin)
        margin = 2
        return (
            ix >= ox - margin
            and iy >= oy - margin
            and (ix + iw) <= (ox + ow + margin)
            and (iy + ih) <= (oy + oh + margin)
        )


def parse_epgz_hierarchy(epgz_bytes: bytes) -> list[dict[str, Any]]:
    """Convenience function to parse EPGZ and extract hierarchy.

    Args:
        epgz_bytes: Gzip-compressed EPGZ content.

    Returns:
        list[dict]: Hierarchical structure of pages and elements.
    """
    parser = EPGZParser()
    return parser.parse_epgz(epgz_bytes)
