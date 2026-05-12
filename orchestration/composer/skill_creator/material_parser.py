# -*- coding: utf-8 -*-
"""Convert user-uploaded materials to markdown.

P-G.2 Task 2 — the Skills Creator pipeline ingests heterogeneous user
uploads (PDF / docx / csv / json / py / js / sh / txt / md / …) and
distils them into a SKILL.md.  Before the LLM sees them they must all
be normalised to markdown so the prompt is uniform.

Public entry point: :func:`parse`.  Per-format helpers are exposed
individually for unit testing and for callers who need fine-grained
control.

Design choices
--------------
* **No raise on bad input.**  A corrupt PDF, an empty CSV, an
  unreadable file — none of these should crash the Creator pipeline.
  We return an empty string or a best-effort fenced raw dump.  The
  Creator can then decide whether to skip the material or ask the
  user.
* **Markdown idiomatic.**  Tabular data → markdown table.  Source code
  → fenced block with a language tag.  Free-form documents → plain
  prose.  No HTML, no JSON-in-JSON.
* **Format detection by extension.**  Cheap and predictable.  When
  the Creator wants to override (e.g. user uploads ``schema`` with no
  extension), it can call the right helper directly.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import os

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Per-format parsers
# ---------------------------------------------------------------------------


def parse_text(path: str) -> str:
    """Read a UTF-8 text file and trim outer whitespace.

    Args:
        path (`str`):
            Filesystem path to the text file.

    Returns:
        `str`:
            The file contents.  Empty string if the file is missing
            or unreadable.
    """
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except (OSError, UnicodeDecodeError) as exc:
        logger.debug("parse_text failed for %s: %s", path, exc)
        return ""


def parse_csv(path: str) -> str:
    """Convert a CSV file to a GitHub-flavoured markdown table.

    First row is treated as the header.  Cell values are not escaped
    beyond what ``csv`` already does; if cells contain ``|`` the user
    is expected to pre-clean (the Creator can prompt for this).
    """
    try:
        with open(path, encoding="utf-8", newline="") as f:
            rows = list(csv.reader(f))
    except (OSError, UnicodeDecodeError) as exc:
        logger.debug("parse_csv failed for %s: %s", path, exc)
        return ""
    if not rows:
        return ""
    header, body = rows[0], rows[1:]
    out = ["| " + " | ".join(header) + " |"]
    out.append("| " + " | ".join("---" for _ in header) + " |")
    for row in body:
        # Pad short rows so the table stays rectangular.
        row = list(row) + [""] * (len(header) - len(row))
        out.append("| " + " | ".join(row[: len(header)]) + " |")
    return "\n".join(out)


def parse_json(path: str) -> str:
    """Render JSON inside a ``json`` fenced block, pretty-printed.

    Invalid JSON falls back to a fenced raw dump (the Creator may
    still find it useful as reference material).
    """
    try:
        with open(path, encoding="utf-8") as f:
            raw = f.read()
    except (OSError, UnicodeDecodeError) as exc:
        logger.debug("parse_json read failed for %s: %s", path, exc)
        return ""
    try:
        parsed = json.loads(raw)
        body = json.dumps(parsed, ensure_ascii=False, indent=2)
        return f"```json\n{body}\n```"
    except json.JSONDecodeError:
        # Fall back to raw fenced text so the LLM still sees the bytes.
        return f"```\n{raw.rstrip()}\n```"


_CODE_LANG_BY_EXT: dict[str, str] = {
    ".py": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".jsx": "jsx",
    ".sh": "bash",
    ".bash": "bash",
    ".zsh": "bash",
    ".sql": "sql",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".go": "go",
    ".rs": "rust",
    ".rb": "ruby",
    ".java": "java",
    ".kt": "kotlin",
    ".swift": "swift",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".hpp": "cpp",
    ".cs": "csharp",
    ".php": "php",
    ".html": "html",
    ".htm": "html",
    ".css": "css",
    ".scss": "scss",
    ".dockerfile": "dockerfile",
}


def parse_code(path: str) -> str:
    """Render a source file as a fenced code block tagged by language.

    Language tag is inferred from the file extension via
    :data:`_CODE_LANG_BY_EXT`.  Unknown extensions yield an untagged
    fence so the LLM still gets the body.
    """
    try:
        with open(path, encoding="utf-8") as f:
            body = f.read().rstrip()
    except (OSError, UnicodeDecodeError) as exc:
        logger.debug("parse_code failed for %s: %s", path, exc)
        return ""
    ext = os.path.splitext(path)[1].lower()
    lang = _CODE_LANG_BY_EXT.get(ext, "")
    fence_open = f"```{lang}" if lang else "```"
    return f"{fence_open}\n{body}\n```"


def parse_pdf(path: str) -> str:
    """Extract page-by-page text from a PDF.

    Uses :mod:`pypdf` (already in ``pyproject.toml``).  Multi-page PDFs
    are concatenated with double-newline separators so the LLM treats
    page boundaries as paragraph breaks.

    Returns empty string on parse failure (encrypted PDF, corrupted
    bytes, etc.) — caller can fall back to ask the user.
    """
    try:
        from pypdf import PdfReader  # lazy import
    except ImportError:
        logger.warning("pypdf not installed — cannot parse PDF %s", path)
        return ""
    try:
        reader = PdfReader(path)
    except Exception as exc:
        logger.debug("PdfReader failed for %s: %s", path, exc)
        return ""
    chunks: list[str] = []
    for page in reader.pages:
        try:
            text = page.extract_text() or ""
        except Exception:
            text = ""
        text = text.strip()
        if text:
            chunks.append(text)
    return "\n\n".join(chunks)


def parse_docx(path: str) -> str:
    """Extract paragraphs from a .docx file.

    Uses :mod:`python-docx`.  Tables / images / inline shapes are
    ignored — the Creator can decide if it needs richer extraction
    later (Word's revision marks would otherwise leak into the
    distilled SKILL.md).

    Returns paragraphs joined by ``\\n\\n``; empty string on failure.
    """
    try:
        from docx import Document  # lazy import
    except ImportError:
        logger.warning("python-docx not installed — cannot parse %s", path)
        return ""
    try:
        doc = Document(path)
    except Exception as exc:
        logger.debug("python-docx open failed for %s: %s", path, exc)
        return ""
    paragraphs = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
    return "\n\n".join(paragraphs)


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------


_EXTENSION_DISPATCH: dict[str, callable] = {
    ".pdf": parse_pdf,
    ".docx": parse_docx,
    ".csv": parse_csv,
    ".json": parse_json,
    ".txt": parse_text,
    ".md": parse_text,
    ".markdown": parse_text,
    # Everything else falls through to parse_code below if it has a
    # recognised code extension, else parse_text.
}


def parse(path: str) -> str:
    """Convert one file to markdown.

    Dispatches by extension:

    * ``.pdf`` → :func:`parse_pdf`
    * ``.docx`` → :func:`parse_docx`
    * ``.csv`` → :func:`parse_csv`
    * ``.json`` → :func:`parse_json`
    * ``.txt`` / ``.md`` / ``.markdown`` → :func:`parse_text` (no fence)
    * known code extensions (.py, .js, .ts, .sh, …) → :func:`parse_code`
    * otherwise → :func:`parse_text` (last-resort raw read)

    Args:
        path (`str`):
            Path to the file the user uploaded.

    Returns:
        `str`:
            The markdown body.  Empty string if the file is missing or
            unreadable — callers should treat ``""`` as "skip this
            material".
    """
    if not os.path.isfile(path):
        logger.debug("parse: %s is not a regular file", path)
        return ""

    ext = os.path.splitext(path)[1].lower()
    handler = _EXTENSION_DISPATCH.get(ext)
    if handler is not None:
        return handler(path)
    if ext in _CODE_LANG_BY_EXT:
        return parse_code(path)
    # Unknown extension: try as text — if it's truly binary, parse_text
    # will fail UTF-8 decode and return "".
    return parse_text(path)
