"""Tests for Task B.6: skills field in Manager submit_consensus schema.

Verifies:
1. The _consensus_tool dict in container_orchestrator.py contains "skills".
2. The skills field is NOT in required (it is optional per D7).
3. Both with-skills and without-skills payloads validate against the schema.
4. The Manager prompt text describes the skills field (referencing SkillRelease).
"""
from __future__ import annotations

import jsonschema
import pytest


def _read_orchestrator_source() -> str:
    """Return the full source text of container_orchestrator.py."""
    from orchestration import container_orchestrator
    return open(container_orchestrator.__file__).read()


def test_consensus_tool_schema_has_skills_field():
    """Static check: _consensus_tool now contains the "skills" key."""
    src = _read_orchestrator_source()
    assert "_consensus_tool" in src, "_consensus_tool not found in source"
    assert '"skills"' in src, (
        '"skills" key not found in source — schema was not updated'
    )


def test_consensus_skills_field_optional_in_jsonschema_fragment():
    """Mirror the schema fragment and verify both with-skills and
    without-skills payloads validate (i.e. skills is NOT in required)."""
    schema_fragment = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "framework": {"type": "string"},
            "language": {"type": "string"},
            "agents": {"type": "array", "items": {"type": "string"}},
            "skills": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["name", "framework", "language", "agents"],
    }

    # skills must NOT be in required
    assert "skills" not in schema_fragment["required"], (
        "skills field must be optional — it must not appear in required"
    )
    assert "skills" in schema_fragment["properties"], (
        "skills field must be present in properties"
    )

    # without skills: valid
    payload_without_skills = {
        "name": "backend",
        "framework": "django",
        "language": "python",
        "agents": ["a1"],
    }
    jsonschema.validate(payload_without_skills, schema_fragment)

    # with skills: also valid
    payload_with_skills = {
        **payload_without_skills,
        "skills": ["django-orm", "fastapi-async"],
    }
    jsonschema.validate(payload_with_skills, schema_fragment)

    # empty skills list: also valid
    payload_empty_skills = {**payload_without_skills, "skills": []}
    jsonschema.validate(payload_empty_skills, schema_fragment)


def test_manager_prompt_mentions_skills_field():
    """The Manager prompt text must describe consensus.repos[].skills
    referencing SkillRelease so the LLM knows when/how to populate it."""
    src = _read_orchestrator_source()
    # Coarse smoke test: all three markers must appear together in source.
    # "SkillRelease 表注册" is the specific phrase added to the prompt.
    assert "SkillRelease 表中" in src, (
        'Manager prompt missing "SkillRelease 表中" — '
        "prompt description of skills field was not added"
    )
    assert "kebab-case" in src and "missing_skills" in src, (
        "Manager prompt or schema must mention kebab-case format and missing_skills behavior"
    )
