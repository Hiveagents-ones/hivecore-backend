"""HTML page (page-as-view) support in DesignStateManager.

Covers the new page_content append op, type preservation in text-stream
mode, and that html pages do not trigger svg auto-height expansion.
"""
from api.services.design.state_manager import DesignStateManager


class _FakeSession:
    """Minimal stand-in for DesignSession (apply_operation never hits DB)."""

    def __init__(self, state=None):
        self.current_state = state or {"pages": [], "elements": {}}
        self.version = 0

    def save(self, **kwargs):  # noqa: D401 - no-op for tests
        pass


def test_page_start_preserves_type():
    m = DesignStateManager(_FakeSession())
    m.apply_operation({
        "event": "page_start",
        "page": {"id": "h1", "name": "HTML", "type": "html",
                 "width": 1440, "height": 900},
    })
    assert m.get_page("h1")["type"] == "html"


def test_page_content_append_accumulates():
    m = DesignStateManager(_FakeSession({
        "pages": [{"id": "h1", "name": "HTML", "type": "html",
                   "width": 1440, "height": 900}],
        "elements": {},
    }))
    r1 = m.apply_operation({"event": "page_content", "pageId": "h1",
                            "op": "append", "html": "<div>"})
    r2 = m.apply_operation({"event": "page_content", "pageId": "h1",
                            "op": "append", "html": "hi</div>"})
    assert r1.success and r2.success
    assert m.get_page("h1")["html"] == "<div>hi</div>"


def test_page_content_missing_page_fails():
    m = DesignStateManager(_FakeSession())
    r = m.apply_operation({"event": "page_content", "pageId": "nope",
                           "op": "append", "html": "x"})
    assert not r.success


def test_html_page_end_does_not_expand_height():
    m = DesignStateManager(_FakeSession({
        "pages": [{"id": "h1", "type": "html", "width": 1440, "height": 900}],
        "elements": {},
    }))
    m.apply_operation({"event": "page_end", "pageId": "h1"})
    assert m.get_page("h1")["height"] == 900


def test_system_prompt_documents_html_page():
    from api.services.design.prompts import get_system_prompt

    p = get_system_prompt(use_tool_calling=False)
    assert "```html" in p
    assert '"type":"html"' in p or '"type": "html"' in p


# ---------------------------------------------------------------------------
# Dual-mode lexer (tools._stream_design_ops_text):
#   JSON Lines for SVG ops, ```html fenced raw text for HTML pages.
# ---------------------------------------------------------------------------

class _FakeLLM:
    """Yields preset text chunks as the design LLM stream."""

    def __init__(self, chunks):
        self._chunks = chunks

    async def stream(self, system, user):
        for c in self._chunks:
            yield c


def _collect_ops(chunks):
    import asyncio

    from api.services.design.tools import _stream_design_ops_text

    async def _run():
        return [
            op
            async for op in _stream_design_ops_text("sys", "usr", _FakeLLM(chunks))
        ]

    return asyncio.run(_run())


def test_html_fenced_block_streams_raw_page_content():
    ops = _collect_ops([
        '{"event":"page_start","page":{"id":"h1","type":"html","width":1440,"height":900}}\n',
        "```html h1\n",
        "<!doctype html>\n",
        '<div class="x">hi "quoted" & <b>b</b></div>\n',
        "```\n",
        '{"event":"page_end","pageId":"h1"}\n',
        '{"event":"done"}\n',
    ])
    assert [o["event"] for o in ops] == [
        "page_start", "page_content", "page_content", "page_end", "done",
    ]
    html = "".join(o["html"] for o in ops if o["event"] == "page_content")
    assert html == '<!doctype html>\n<div class="x">hi "quoted" & <b>b</b></div>\n'
    assert all(o["pageId"] == "h1" for o in ops if o["event"] == "page_content")


def test_html_fence_split_across_chunks():
    # Network packets can split anywhere; the lexer buffers until a newline,
    # so a fence marker split mid-token across chunks must still be detected.
    ops = _collect_ops([
        '{"event":"page_start","page":{"id":"h1","type":"html"}}\n```',
        "html h1\n<p>a",
        "b</p>\n``",
        '`\n{"event":"done"}\n',
    ])
    html = "".join(o["html"] for o in ops if o["event"] == "page_content")
    assert html == "<p>ab</p>\n"
    assert [o["event"] for o in ops][-1] == "done"


def test_svg_json_lines_unaffected():
    ops = _collect_ops([
        '{"event":"page_start","page":{"id":"p1","width":1440,"height":900}}\n',
        '{"event":"element","op":"add","element":{"id":"e1","type":"rect","x":0,"y":0}}\n',
        '{"event":"page_end","pageId":"p1"}\n',
        '{"event":"done"}\n',
    ])
    assert [o["event"] for o in ops] == ["page_start", "element", "page_end", "done"]


def test_page_content_replace_resets_html():
    # 'replace' op overwrites accumulated html (new document boundary)
    m = DesignStateManager(_FakeSession({
        "pages": [{"id": "h1", "type": "html", "width": 1440, "height": 900}],
        "elements": {},
    }))
    m.apply_operation({"event": "page_content", "pageId": "h1",
                       "op": "append", "html": "FIRST"})
    m.apply_operation({"event": "page_content", "pageId": "h1",
                       "op": "replace", "html": "SECOND"})
    assert m.get_page("h1")["html"] == "SECOND"


def test_html_two_documents_keeps_only_last():
    # If the model emits two <!doctype> docs in one block, the lexer must reset
    # at the second one so the two are NOT concatenated (which breaks <script>).
    ops = _collect_ops([
        '{"event":"page_start","page":{"id":"h1","type":"html"}}\n',
        "```html h1\n",
        "<!doctype html><body>FIRST</body>\n",
        "<!doctype html><body>SECOND</body>\n",
        "```\n",
        '{"event":"done"}\n',
    ])
    m = DesignStateManager(_FakeSession())
    for op in ops:
        m.apply_operation(op)
    html = m.get_page("h1")["html"]
    assert "SECOND" in html
    assert "FIRST" not in html
