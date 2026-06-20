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
    assert "page_content" in p
    assert '"type":"html"' in p or '"type": "html"' in p
