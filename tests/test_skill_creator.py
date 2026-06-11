# -*- coding: utf-8 -*-
"""Tests for orchestration.composer.skill_creator.creator.

P-G.2 Task 3 — LLM-driven distillation of user-uploaded markdown
materials into a Claude-conformant skill bundle (SKILL.md +
optional references/, scripts/, templates/).
"""
from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from orchestration.composer.skill_creator.creator import (
    CreatorMetadata,
    Material,
    SkillsCreator,
    build_prompt,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def sample_metadata() -> CreatorMetadata:
    return CreatorMetadata(
        name="fastapi-async-patterns",
        description_hint="async background tasks in FastAPI",
        intended_templates=["code-backend"],
        hivecore_type="knowledge",
        hivecore_tier="workshop",
    )


@pytest.fixture
def sample_materials() -> list[Material]:
    return [
        Material(filename="fastapi-async.md",
                 content="# FastAPI async\n\nUse BackgroundTasks for fire-and-forget."),
        Material(filename="example.py",
                 content="```python\nfrom fastapi import BackgroundTasks\n\n@app.post('/')\nasync def f(bg: BackgroundTasks): bg.add_task(work)\n```"),
    ]


def _stub_tool_response(input_dict: dict) -> MagicMock:
    """Build a fake Anthropic Messages response carrying a tool_use block."""
    block = MagicMock()
    block.type = "tool_use"
    block.input = input_dict
    resp = MagicMock()
    resp.content = [block]
    resp.usage = MagicMock(input_tokens=100, output_tokens=200)
    return resp


# ---------------------------------------------------------------------------
# Prompt construction
# ---------------------------------------------------------------------------


class TestBuildPrompt:
    def test_includes_metadata_name(self, sample_metadata, sample_materials):
        prompt = build_prompt(sample_materials, sample_metadata)
        assert "fastapi-async-patterns" in prompt

    def test_includes_description_hint(self, sample_metadata, sample_materials):
        prompt = build_prompt(sample_materials, sample_metadata)
        assert "async background tasks in FastAPI" in prompt

    def test_includes_intended_templates(self, sample_metadata, sample_materials):
        prompt = build_prompt(sample_materials, sample_metadata)
        assert "code-backend" in prompt

    def test_includes_hivecore_type_and_tier(self, sample_metadata, sample_materials):
        prompt = build_prompt(sample_materials, sample_metadata)
        assert "knowledge" in prompt
        assert "workshop" in prompt

    def test_includes_all_material_filenames(self, sample_metadata, sample_materials):
        prompt = build_prompt(sample_materials, sample_metadata)
        assert "fastapi-async.md" in prompt
        assert "example.py" in prompt

    def test_includes_all_material_contents(self, sample_metadata, sample_materials):
        prompt = build_prompt(sample_materials, sample_metadata)
        assert "BackgroundTasks for fire-and-forget" in prompt
        assert "@app.post('/')" in prompt

    def test_empty_materials_still_produces_prompt(self, sample_metadata):
        """Edge: user provides only metadata (rare but possible)."""
        prompt = build_prompt([], sample_metadata)
        assert "fastapi-async-patterns" in prompt
        # Should mention 0 materials so LLM knows to rely on description only
        assert "0" in prompt or "no material" in prompt.lower() or "none" in prompt.lower()


# ---------------------------------------------------------------------------
# SkillsCreator.create_bundle — happy path
# ---------------------------------------------------------------------------


class TestCreateBundle:
    def _make_creator(self, mock_input: dict) -> SkillsCreator:
        """Build SkillsCreator with a stubbed LLM client returning ``mock_input``."""
        client = MagicMock()
        client.messages.create.return_value = _stub_tool_response(mock_input)
        return SkillsCreator(client=client, model="qwen3.5-plus")

    def test_writes_skill_md_with_frontmatter(
        self, tmp_path, sample_metadata, sample_materials,
    ):
        creator = self._make_creator({
            "description": "Use when building async background tasks in FastAPI",
            "skill_md_body": "# FastAPI Async\n\nUse BackgroundTasks for fire-and-forget.",
            "references": [],
            "scripts": [],
            "templates": [],
        })
        bundle_dir = creator.create_bundle(
            materials=sample_materials,
            metadata=sample_metadata,
            output_root=str(tmp_path),
        )

        skill_md = Path(bundle_dir) / "SKILL.md"
        assert skill_md.exists()
        text = skill_md.read_text()
        # Frontmatter sits before body
        assert text.startswith("---\n")
        assert "name: fastapi-async-patterns" in text
        assert "description: Use when building async background tasks in FastAPI" in text
        # HiveCore tags in frontmatter
        assert "hivecore_type: knowledge" in text
        assert "hivecore_tier: workshop" in text
        assert "for_templates:" in text
        assert "- code-backend" in text
        # Body present
        assert "# FastAPI Async" in text

    def test_writes_references_subdir(
        self, tmp_path, sample_metadata, sample_materials,
    ):
        creator = self._make_creator({
            "description": "Use when ...",
            "skill_md_body": "body",
            "references": [
                {"filename": "fastapi-docs.md", "content": "# FastAPI Reference\n..."},
            ],
            "scripts": [],
            "templates": [],
        })
        bundle_dir = creator.create_bundle(
            materials=sample_materials,
            metadata=sample_metadata,
            output_root=str(tmp_path),
        )
        ref = Path(bundle_dir) / "references" / "fastapi-docs.md"
        assert ref.exists()
        assert "# FastAPI Reference" in ref.read_text()

    def test_writes_scripts_subdir(
        self, tmp_path, sample_metadata, sample_materials,
    ):
        creator = self._make_creator({
            "description": "Use when ...",
            "skill_md_body": "body",
            "references": [],
            "scripts": [
                {"filename": "run-async.py",
                 "content": "import asyncio\nasync def main(): pass"},
            ],
            "templates": [],
        })
        bundle_dir = creator.create_bundle(
            materials=sample_materials,
            metadata=sample_metadata,
            output_root=str(tmp_path),
        )
        script = Path(bundle_dir) / "scripts" / "run-async.py"
        assert script.exists()
        assert "import asyncio" in script.read_text()

    def test_writes_templates_subdir(
        self, tmp_path, sample_metadata, sample_materials,
    ):
        creator = self._make_creator({
            "description": "Use when ...",
            "skill_md_body": "body",
            "references": [],
            "scripts": [],
            "templates": [
                {"filename": "main.py.tmpl",
                 "content": "from fastapi import FastAPI\napp = FastAPI()"},
            ],
        })
        bundle_dir = creator.create_bundle(
            materials=sample_materials,
            metadata=sample_metadata,
            output_root=str(tmp_path),
        )
        tmpl = Path(bundle_dir) / "templates" / "main.py.tmpl"
        assert tmpl.exists()
        assert "from fastapi import FastAPI" in tmpl.read_text()

    def test_empty_subdirs_not_created(
        self, tmp_path, sample_metadata, sample_materials,
    ):
        """If LLM returns no references/scripts/templates, don't create
        the empty directories (cleaner bundle)."""
        creator = self._make_creator({
            "description": "Use when ...",
            "skill_md_body": "body",
            "references": [],
            "scripts": [],
            "templates": [],
        })
        bundle_dir = creator.create_bundle(
            materials=sample_materials,
            metadata=sample_metadata,
            output_root=str(tmp_path),
        )
        assert not (Path(bundle_dir) / "references").exists()
        assert not (Path(bundle_dir) / "scripts").exists()
        assert not (Path(bundle_dir) / "templates").exists()

    def test_bundle_dir_named_after_skill(
        self, tmp_path, sample_metadata, sample_materials,
    ):
        creator = self._make_creator({
            "description": "Use when ...",
            "skill_md_body": "body",
            "references": [],
            "scripts": [],
            "templates": [],
        })
        bundle_dir = creator.create_bundle(
            materials=sample_materials,
            metadata=sample_metadata,
            output_root=str(tmp_path),
        )
        assert Path(bundle_dir).name == "fastapi-async-patterns"
        assert Path(bundle_dir).parent == tmp_path


# ---------------------------------------------------------------------------
# LLM contract
# ---------------------------------------------------------------------------


class TestLLMContract:
    def test_calls_with_tool_choice_and_thinking_disabled(
        self, tmp_path, sample_metadata, sample_materials,
    ):
        """v121-B SDK bug — qwen models hang past 60s if thinking is on
        and tool_choice is set.  We MUST pass thinking=disabled."""
        client = MagicMock()
        client.messages.create.return_value = _stub_tool_response({
            "description": "x", "skill_md_body": "x",
            "references": [], "scripts": [], "templates": [],
        })
        creator = SkillsCreator(client=client, model="qwen3.5-plus")
        creator.create_bundle(
            materials=sample_materials,
            metadata=sample_metadata,
            output_root=str(tmp_path),
        )
        kwargs = client.messages.create.call_args.kwargs
        # tool_choice forces structured output
        assert kwargs.get("tool_choice", {}).get("type") == "tool"
        assert kwargs.get("tool_choice", {}).get("name") == "emit_skill_bundle"
        # thinking disabled (DashScope quirk)
        assert kwargs.get("thinking", {}).get("type") == "disabled"
        # tools list contains our schema
        assert len(kwargs.get("tools", [])) == 1
        assert kwargs["tools"][0]["name"] == "emit_skill_bundle"

    def test_raises_when_no_tool_use_block(
        self, tmp_path, sample_metadata, sample_materials,
    ):
        """If LLM returns text only (no tool_use), surface a clear error."""
        client = MagicMock()
        text_block = MagicMock()
        text_block.type = "text"
        resp = MagicMock()
        resp.content = [text_block]
        resp.usage = MagicMock(input_tokens=10, output_tokens=20)
        client.messages.create.return_value = resp
        creator = SkillsCreator(client=client, model="qwen3.5-plus")
        with pytest.raises(RuntimeError, match="tool_use"):
            creator.create_bundle(
                materials=sample_materials,
                metadata=sample_metadata,
                output_root=str(tmp_path),
            )

    def test_retries_once_when_tool_use_corrupt_then_succeeds(
        self, tmp_path, sample_metadata, sample_materials,
    ):
        """First call returns XML-residue garbage; second returns clean
        payload — should recover and write the bundle."""
        client = MagicMock()
        bad = _stub_tool_response({
            "description": "Use when X </arg_value><arg_key>skill_md_body</arg_key><arg_value>real body",
            "skill_md_body": "",
        })
        good = _stub_tool_response({
            "description": "Use when X happens.",
            "skill_md_body": "## Header\nclean body content",
        })
        client.messages.create.side_effect = [bad, good]
        creator = SkillsCreator(client=client, model="qwen3.5-plus")
        bundle_dir = creator.create_bundle(
            materials=sample_materials,
            metadata=sample_metadata,
            output_root=str(tmp_path),
        )
        assert client.messages.create.call_count == 2
        skill_md = Path(bundle_dir, "SKILL.md").read_text()
        assert "clean body content" in skill_md
        assert "<arg_key>" not in skill_md

    def test_raises_after_two_corrupt_attempts(
        self, tmp_path, sample_metadata, sample_materials,
    ):
        """Both attempts corrupt → raise with a clear reason."""
        client = MagicMock()
        bad = _stub_tool_response({
            "description": "ok",
            "skill_md_body": "",
        })
        client.messages.create.side_effect = [bad, bad]
        creator = SkillsCreator(client=client, model="qwen3.5-plus")
        with pytest.raises(RuntimeError, match="corrupt after retry"):
            creator.create_bundle(
                materials=sample_materials,
                metadata=sample_metadata,
                output_root=str(tmp_path),
            )
        assert client.messages.create.call_count == 2


# ---------------------------------------------------------------------------
# Filename safety — must not escape bundle dir
# ---------------------------------------------------------------------------


class TestFilenameSafety:
    def test_rejects_path_traversal_in_reference(
        self, tmp_path, sample_metadata, sample_materials,
    ):
        """LLM hallucinations like '../../etc/passwd' must be sanitised
        or rejected — never write outside the bundle."""
        client = MagicMock()
        client.messages.create.return_value = _stub_tool_response({
            "description": "x",
            "skill_md_body": "x",
            "references": [
                {"filename": "../../etc/passwd", "content": "evil"},
            ],
            "scripts": [],
            "templates": [],
        })
        creator = SkillsCreator(client=client, model="qwen3.5-plus")
        bundle_dir = creator.create_bundle(
            materials=sample_materials,
            metadata=sample_metadata,
            output_root=str(tmp_path),
        )
        # Either the file was skipped or was placed safely within
        # bundle_dir — in no case is /etc/passwd touched.
        assert not os.path.exists("/etc/passwd_evil_written_by_test")
        # The path traversal name should not have escaped the bundle
        traversed = Path(bundle_dir).parent / "etc" / "passwd"
        assert not traversed.exists()
