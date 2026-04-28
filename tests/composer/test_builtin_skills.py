from __future__ import annotations

import pytest

from orchestration.composer.builtin_skills import (
    BUILTIN_SKILLS, BUILTIN_PRESETS,
)
from orchestration.composer.models import BodyTier


@pytest.mark.parametrize("preset_name", [
    "code-frontend", "code-backend", "design", "research",
])
def test_legacy_template_has_preset(preset_name: str):
    preset_cfg = BUILTIN_PRESETS[preset_name]
    assert preset_cfg["body_tier"] == BodyTier.WORKSHOP
    skill_ids = preset_cfg["skill_ids"]
    assert len(skill_ids) >= 3
    for sid in skill_ids:
        assert sid in BUILTIN_SKILLS, f"{sid} missing"


def test_skill_types_present():
    types = {s.skill_type for s in BUILTIN_SKILLS.values()}
    assert {"persona", "workflow", "knowledge"}.issubset(types)


def test_no_skill_id_collision():
    seen: set[str] = set()
    for sid in BUILTIN_SKILLS:
        assert sid not in seen, f"duplicate {sid}"
        seen.add(sid)
