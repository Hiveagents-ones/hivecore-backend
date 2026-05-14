from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from execution.models import SkillRelease
from orchestration.composer.skill_creator.creator import (
    CreatorMetadata,
    Material,
)
from orchestration.composer.skill_creator.publish import (
    create_and_publish_skill,
)


@pytest.mark.django_db
def test_create_and_publish_skill_full_flow(tmp_path: Path):
    # Mock SkillsCreator to write a fake bundle
    def _fake_create_bundle(*, materials, metadata, output_root):
        bundle = Path(output_root) / metadata.name
        bundle.mkdir(parents=True)
        (bundle / "SKILL.md").write_text(f"name: {metadata.name}\n")
        return str(bundle)

    fake_creator = MagicMock()
    fake_creator.create_bundle.side_effect = _fake_create_bundle

    # Use correct Material field names: filename + content
    materials = [Material(filename="m.md", content="content")]
    metadata = CreatorMetadata(
        name="my-skill",
        description_hint="test",
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
        intended_templates=["code-frontend", "code-backend"],
    )

    with patch(
        "orchestration.composer.skill_registry.upload_object",
        return_value=True,
    ):
        rel = create_and_publish_skill(
            creator=fake_creator,
            materials=materials,
            metadata=metadata,
            version="2026-05-14-001",
            workdir=str(tmp_path),
        )

    fake_creator.create_bundle.assert_called_once()
    assert rel.name == "my-skill"
    assert rel.version == "2026-05-14-001"
    assert rel.oss_key == "skills/my-skill/2026-05-14-001.tar.gz"
    assert rel.sha256 != ""
    assert len(rel.sha256) == 64
    assert all(c in "0123456789abcdef" for c in rel.sha256)
    assert rel.for_templates == metadata.intended_templates
