# -*- coding: utf-8 -*-
"""Tests for orchestration.composer.skill_creator.material_parser.

P-G.2 Task 2 — convert user-uploaded materials (pdf/docx/csv/json/code/text)
to markdown so the Skills Creator LLM can distill them into a SKILL.md.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from orchestration.composer.skill_creator.material_parser import (
    parse,
    parse_pdf,
    parse_docx,
    parse_csv,
    parse_json,
    parse_code,
    parse_text,
)


# ---------------------------------------------------------------------------
# Plain text
# ---------------------------------------------------------------------------


class TestParseText:
    def test_utf8_passthrough(self, tmp_path):
        p = tmp_path / "note.txt"
        p.write_text("Hello\n你好\nWorld\n", encoding="utf-8")
        md = parse_text(str(p))
        assert "Hello" in md and "你好" in md and "World" in md

    def test_strips_leading_trailing_whitespace_only(self, tmp_path):
        p = tmp_path / "n.md"
        p.write_text("\n\n# Heading\n\nbody\n\n", encoding="utf-8")
        md = parse_text(str(p))
        assert md.startswith("# Heading")
        assert md.rstrip().endswith("body")


# ---------------------------------------------------------------------------
# CSV → markdown table
# ---------------------------------------------------------------------------


class TestParseCSV:
    def test_simple_csv_to_markdown_table(self, tmp_path):
        p = tmp_path / "data.csv"
        p.write_text("name,age,city\nAlice,30,NYC\nBob,25,SF\n", encoding="utf-8")
        md = parse_csv(str(p))
        assert "| name | age | city |" in md
        assert "| --- | --- | --- |" in md
        assert "| Alice | 30 | NYC |" in md
        assert "| Bob | 25 | SF |" in md

    def test_csv_with_commas_in_quotes(self, tmp_path):
        p = tmp_path / "q.csv"
        p.write_text('name,desc\nAlice,"hello, world"\n', encoding="utf-8")
        md = parse_csv(str(p))
        assert "hello, world" in md

    def test_empty_csv_returns_empty(self, tmp_path):
        p = tmp_path / "e.csv"
        p.write_text("", encoding="utf-8")
        md = parse_csv(str(p))
        assert md.strip() == ""


# ---------------------------------------------------------------------------
# JSON → fenced code block
# ---------------------------------------------------------------------------


class TestParseJSON:
    def test_json_wrapped_in_fence(self, tmp_path):
        p = tmp_path / "spec.json"
        data = {"name": "fastapi", "version": "0.110"}
        p.write_text(json.dumps(data), encoding="utf-8")
        md = parse_json(str(p))
        assert md.startswith("```json")
        assert md.rstrip().endswith("```")
        assert '"name": "fastapi"' in md
        # Pretty-printed (2-space indent)
        assert '  "name"' in md

    def test_invalid_json_falls_back_to_raw_text(self, tmp_path):
        p = tmp_path / "bad.json"
        p.write_text("{not valid json", encoding="utf-8")
        md = parse_json(str(p))
        # Should not raise; falls back to fenced raw text
        assert "{not valid json" in md
        assert "```" in md


# ---------------------------------------------------------------------------
# Code → fenced block with language tag
# ---------------------------------------------------------------------------


class TestParseCode:
    @pytest.mark.parametrize("ext,lang", [
        (".py", "python"),
        (".js", "javascript"),
        (".ts", "typescript"),
        (".tsx", "tsx"),
        (".sh", "bash"),
        (".sql", "sql"),
        (".yaml", "yaml"),
        (".yml", "yaml"),
        (".go", "go"),
        (".rs", "rust"),
    ])
    def test_lang_tag_from_extension(self, tmp_path, ext, lang):
        p = tmp_path / f"src{ext}"
        p.write_text("hello", encoding="utf-8")
        md = parse_code(str(p))
        assert md.startswith(f"```{lang}")

    def test_unknown_extension_gets_text_fence(self, tmp_path):
        p = tmp_path / "src.unknown"
        p.write_text("body", encoding="utf-8")
        md = parse_code(str(p))
        # Should still wrap, just without lang or with generic
        assert "```" in md
        assert "body" in md


# ---------------------------------------------------------------------------
# Top-level parse() dispatcher
# ---------------------------------------------------------------------------


class TestParseDispatcher:
    def test_dispatches_by_extension(self, tmp_path):
        csv = tmp_path / "x.csv"
        csv.write_text("a,b\n1,2\n", encoding="utf-8")
        md = parse(str(csv))
        assert "| a | b |" in md  # CSV path taken

    def test_dispatches_json(self, tmp_path):
        j = tmp_path / "x.json"
        j.write_text('{"x":1}', encoding="utf-8")
        md = parse(str(j))
        assert "```json" in md

    def test_dispatches_code_py(self, tmp_path):
        p = tmp_path / "src.py"
        p.write_text("def f(): return 1\n", encoding="utf-8")
        md = parse(str(p))
        assert "```python" in md

    def test_dispatches_text_fallback(self, tmp_path):
        p = tmp_path / "note.txt"
        p.write_text("plain text", encoding="utf-8")
        md = parse(str(p))
        assert "plain text" in md
        assert "```" not in md  # no code fence for .txt

    def test_dispatches_md_passthrough(self, tmp_path):
        p = tmp_path / "doc.md"
        p.write_text("# Heading\n\nbody", encoding="utf-8")
        md = parse(str(p))
        assert md.startswith("# Heading")

    def test_missing_file_returns_empty(self, tmp_path):
        md = parse(str(tmp_path / "nope.txt"))
        assert md == ""


# ---------------------------------------------------------------------------
# PDF (lightweight smoke — uses pypdf which is in requirements)
# ---------------------------------------------------------------------------


class TestParsePDF:
    """Heavy lifting deferred to pypdf — we just verify the wrapper.

    A trivial in-memory PDF is built via pypdf so the test has no
    external fixture dependency.
    """

    def _make_tiny_pdf(self, dest: Path, body: str) -> None:
        from pypdf import PdfWriter

        from reportlab.pdfgen import canvas  # type: ignore[import-not-found]

        # Use reportlab to write a real text-bearing page (pypdf alone
        # can't synthesize text glyphs). reportlab is a peer of pypdf in
        # most python-docx-adjacent deployments; if missing, skip.
        c = canvas.Canvas(str(dest))
        c.drawString(72, 720, body)
        c.save()

    def test_parse_pdf_extracts_text(self, tmp_path):
        try:
            import reportlab  # noqa: F401
        except ImportError:
            pytest.skip("reportlab not installed; PDF fixture cannot be built")
        p = tmp_path / "doc.pdf"
        self._make_tiny_pdf(p, "Hello PDF World")
        md = parse_pdf(str(p))
        assert "Hello PDF World" in md


# ---------------------------------------------------------------------------
# DOCX (uses python-docx)
# ---------------------------------------------------------------------------


class TestParseDOCX:
    def _make_docx(self, dest: Path, paragraphs: list[str]) -> None:
        from docx import Document
        doc = Document()
        for p in paragraphs:
            doc.add_paragraph(p)
        doc.save(str(dest))

    def test_parse_docx_extracts_paragraphs(self, tmp_path):
        p = tmp_path / "doc.docx"
        self._make_docx(p, ["First paragraph", "Second paragraph"])
        md = parse_docx(str(p))
        assert "First paragraph" in md
        assert "Second paragraph" in md
