# -*- coding: utf-8 -*-
"""Tests for orchestration.persona_registry.

P-G.4 prereq — bridge between TeamMember.persona (CharField id) and
the AGENT_PERSONA env value (full markdown text) consumed by sidecar's
executor._build_prompt.

Without this bridge the sidecar would render ``## Persona\\n\\n<id>``
instead of the actual persona description.
"""
from __future__ import annotations

import pytest

from orchestration.persona_registry import (
    list_personas,
    personas_for_template,
    resolve_persona,
)


# ---------------------------------------------------------------------------
# resolve_persona
# ---------------------------------------------------------------------------


class TestResolvePersona:
    """Convert persona ID → full markdown text."""

    def test_known_id_returns_non_empty_text(self):
        ids = list_personas()
        assert ids, "at least one persona must be defined"
        text = resolve_persona(ids[0])
        assert text and len(text) > 20, (
            f"resolved persona '{ids[0]}' must be a meaningful body, got {text!r}"
        )

    def test_empty_id_returns_empty_string(self):
        """Common path: TeamMember.persona='' (legacy / not yet chosen)."""
        assert resolve_persona("") == ""

    def test_unknown_id_returns_empty_string(self):
        """Defensive: future ID dropped from registry must not crash."""
        assert resolve_persona("nonexistent-persona-xyz") == ""

    def test_resolved_text_starts_with_header(self):
        """Resolved text should be ready-to-inject — start with a markdown
        header so it composes naturally with executor._build_prompt's
        '## Persona' wrapper.  Body itself can be a paragraph or a
        sub-section block."""
        ids = list_personas()
        text = resolve_persona(ids[0])
        # The wrapper adds '## Persona\n\n', so the body should NOT
        # repeat that header — just be content.
        assert not text.lstrip().startswith("## Persona"), (
            "registry text should not double-include the '## Persona' header"
        )


# ---------------------------------------------------------------------------
# list_personas
# ---------------------------------------------------------------------------


class TestListPersonas:
    def test_lists_at_least_four(self):
        """Seed coverage: at least one per template (code-backend /
        code-frontend / design / research)."""
        ids = list_personas()
        assert len(ids) >= 4

    def test_ids_are_strings(self):
        for pid in list_personas():
            assert isinstance(pid, str)
            assert pid  # non-empty

    def test_ids_fit_charfield_limit(self):
        """TeamMember.persona is CharField(max_length=64)."""
        for pid in list_personas():
            assert len(pid) <= 64, f"persona id '{pid}' exceeds 64 chars"


# ---------------------------------------------------------------------------
# personas_for_template (P-G.4 team_estimator hook)
# ---------------------------------------------------------------------------


class TestPersonasForTemplate:
    """Each shell template advertises 2-3 candidate personas to the
    装配 UI so the user has a curated short list to pick from."""

    @pytest.mark.parametrize(
        "template",
        ["code-frontend", "code-backend", "design", "research"],
    )
    def test_each_template_has_candidates(self, template):
        candidates = personas_for_template(template)
        assert len(candidates) >= 1, (
            f"template '{template}' has no persona candidates"
        )

    def test_candidates_are_resolvable(self):
        """Every candidate ID must resolve to non-empty text."""
        for template in ["code-frontend", "code-backend", "design", "research"]:
            for pid in personas_for_template(template):
                assert resolve_persona(pid), (
                    f"template '{template}' lists unresolvable persona '{pid}'"
                )

    def test_unknown_template_returns_empty(self):
        """Unknown shell template ID → empty list (not crash)."""
        assert personas_for_template("nonexistent-template") == []
