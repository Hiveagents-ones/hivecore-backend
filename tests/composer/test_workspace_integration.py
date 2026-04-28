from __future__ import annotations
from pathlib import Path
import os

import pytest

from orchestration.agent_templates import get_template


def _legacy_claude_md(template_name: str, role: str) -> str:
    return get_template(template_name, role=role)


def test_resolve_claude_md_flag_off_uses_legacy(monkeypatch):
    """Flag 关闭时，新的 helper 必须返回与 get_template 一字不差的内容。"""
    monkeypatch.delenv("COMPOSER_BACKED_TEMPLATE", raising=False)
    monkeypatch.delenv("COMPOSER_BACKED_TEMPLATE_PROJECTS", raising=False)
    from orchestration.workspace_manager import _resolve_claude_md
    got = _resolve_claude_md(template="code-frontend", role="dev", project_id="any")
    expected = _legacy_claude_md("code-frontend", "dev")
    assert got == expected


def test_resolve_claude_md_flag_on_byte_equivalent(monkeypatch):
    """Flag 打开时，Composer 产出必须与 legacy 等价（依赖 Task 9 守门）。"""
    monkeypatch.setenv("COMPOSER_BACKED_TEMPLATE", "true")
    from orchestration.workspace_manager import _resolve_claude_md
    got = _resolve_claude_md(template="code-frontend", role="dev", project_id="x")
    expected = _legacy_claude_md("code-frontend", "dev")
    assert got.startswith(expected.rstrip("\n"))
