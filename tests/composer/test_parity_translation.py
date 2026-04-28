from __future__ import annotations

import pytest

from orchestration.composer.models import BodyTier, Preset
from orchestration.composer.parity import preset_for_legacy_template


@pytest.mark.parametrize("template_name", [
    "code-frontend", "code-backend", "design", "research",
])
def test_each_legacy_template_translates(template_name: str):
    preset = preset_for_legacy_template(template_name, role="dev")
    assert isinstance(preset, Preset)
    assert preset.body_tier == BodyTier.WORKSHOP
    assert preset.role == "dev"
    assert len(preset.skill_ids) >= 3


def test_unknown_template_falls_back():
    preset = preset_for_legacy_template("nonexistent", role="dev")
    assert preset is None or preset.skill_ids == []
