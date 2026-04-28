from __future__ import annotations
import json
from pathlib import Path

import pytest

from orchestration.composer.skill_registry import (
    SkillEntry, SkillRegistry,
)


def test_register_and_lookup(tmp_path: Path):
    reg_path = tmp_path / "skills.json"
    reg = SkillRegistry(reg_path)
    reg.register(SkillEntry(
        skill_id="persona_dev_neutral",
        name="开发者中性人格",
        skill_type="persona",
        slot_class="persona",
        category_tags=["frontend", "backend"],
        compatible_templates=["workshop"],
    ))
    found = reg.get("persona_dev_neutral")
    assert found is not None
    assert found.name == "开发者中性人格"
    assert "workshop" in found.compatible_templates


def test_persistence_roundtrip(tmp_path: Path):
    reg_path = tmp_path / "skills.json"
    reg = SkillRegistry(reg_path)
    reg.register(SkillEntry(
        skill_id="x", name="X", skill_type="knowledge", slot_class="knowledge",
    ))
    reg.save()

    loaded = SkillRegistry.load(reg_path)
    assert loaded.get("x") is not None


def test_ephemeral_filter(tmp_path: Path):
    reg = SkillRegistry(tmp_path / "skills.json")
    reg.register(SkillEntry(
        skill_id="perm", name="P", skill_type="persona", slot_class="persona",
    ))
    reg.register(SkillEntry(
        skill_id="eph", name="E", skill_type="persona", slot_class="persona",
        ephemeral=True, project_id="proj1",
    ))
    assert {e.skill_id for e in reg.list_published()} == {"perm"}
    assert {e.skill_id for e in reg.list_ephemeral("proj1")} == {"eph"}


def test_usage_increment(tmp_path: Path):
    reg = SkillRegistry(tmp_path / "skills.json")
    reg.register(SkillEntry(
        skill_id="x", name="X", skill_type="knowledge", slot_class="knowledge",
    ))
    reg.record_usage("x", success=True)
    reg.record_usage("x", success=False)
    e = reg.get("x")
    assert e.usage_count == 2
    assert e.success_rate == pytest.approx(0.5)
