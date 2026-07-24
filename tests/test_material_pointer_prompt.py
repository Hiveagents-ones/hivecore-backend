# -*- coding: utf-8 -*-
"""Regression tests for material-identity "pass-by-reference" prompt rules.

Round 3e06585f RCA: a rework round invented fictional catalog entries
because requirement decomposition lost the material identity (the entry
list was neither pointed at nor countable) and execution hand-wrote seed
data from memory. These tests pin two prompt-level defenses:

1. AA requirement decomposition (``AAChatService.SYSTEM_PROMPT``) must
   instruct acceptance criteria to carry a pointer sentence to the
   uploaded material manifest (source-of-truth pointer + item count)
   instead of inlining material content into requirement text.
2. Agent templates (``SECTION_MULTIMODAL``) must require content data to
   be programmatically imported from ``references/`` sources — never
   hand-written from memory — and archives to be unpacked first.
"""


def test_system_prompt_contains_material_pointer_rule():
    from api.chat_service import AAChatService

    prompt = AAChatService.SYSTEM_PROMPT
    # Pointer sentence: manifest as single source of truth with count.
    assert "以上传素材清单为唯一事实源" in prompt
    assert "一一对应" in prompt
    # Material content must not be inlined into requirement text.
    assert "不得内联罗列" in prompt
    # Unknown count (e.g. unparsed archive) degrades to pointer-only.
    assert "省略数量断言" in prompt


def test_multimodal_section_requires_programmatic_import():
    from orchestration.agent_templates._base import SECTION_MULTIMODAL

    assert "程序化导入" in SECTION_MULTIMODAL
    assert "禁止凭记忆手写内容数据" in SECTION_MULTIMODAL
    # Archives must be unpacked before import.
    assert "解包" in SECTION_MULTIMODAL


def test_code_templates_render_programmatic_import_rule():
    from orchestration.agent_templates import get_template

    for name in ("code-backend", "code-frontend"):
        md = get_template(name, role="测试角色")
        assert "程序化导入" in md, name
        assert "禁止凭记忆手写内容数据" in md, name
