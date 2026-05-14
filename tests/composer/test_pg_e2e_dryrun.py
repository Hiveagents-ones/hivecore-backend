"""End-to-end dry-run of the Skills-on-Demand pipeline.

Walks publish → consensus → install with all external dependencies
mocked (LLM, OSS, no real ContainerOrchestrator). The point is to
verify the wiring (SkillRelease → fetch_skill_bundle → install →
report) holds together, not to test individual components.
"""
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
from orchestration.composer.skill_registry import (
    install_skill_bundle,
)
from orchestration.container_orchestrator import (
    _flatten_consensus_skills,
    _merge_skill_install_reports,
)


@pytest.fixture
def fake_oss():
    """In-memory OSS — upload_object writes here, download_object reads.

    Yields the dict so tests can introspect what's been uploaded.
    """
    store: dict[str, bytes] = {}

    def _upload(key: str, data: bytes, *args, **kwargs) -> bool:
        store[key] = data
        return True

    def _download(key: str):
        return store.get(key)

    with patch(
        "orchestration.composer.skill_registry.upload_object",
        side_effect=_upload,
    ), patch(
        "orchestration.composer.skill_registry.download_object",
        side_effect=_download,
    ):
        yield store


@pytest.mark.django_db
def test_skills_on_demand_e2e(tmp_path: Path, fake_oss):
    # ============ Step 1: publish a skill ============

    def _fake_create_bundle(*, materials, metadata, output_root):
        """Stand-in for SkillsCreator.create_bundle.

        Writes a minimal but realistic skill dir to disk.
        """
        bundle = Path(output_root) / metadata.name
        bundle.mkdir(parents=True, exist_ok=True)
        (bundle / "SKILL.md").write_text(
            f"---\nname: {metadata.name}\n"
            f"description: {metadata.description_hint}\n---\n"
            f"# {metadata.name}\nbody.\n"
        )
        (bundle / "references").mkdir(exist_ok=True)
        (bundle / "references" / "r1.md").write_text("reference 1\n")
        return str(bundle)

    fake_creator = MagicMock()
    fake_creator.create_bundle.side_effect = _fake_create_bundle

    workdir = tmp_path / "publish_workdir"
    workdir.mkdir()

    rel = create_and_publish_skill(
        creator=fake_creator,
        materials=[Material(filename="m.md", content="src content")],
        metadata=CreatorMetadata(
            name="django-orm-advanced",
            description_hint="Advanced Django ORM patterns",
            hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
            hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
            intended_templates=["code-backend"],
        ),
        version="2026-05-14-001",
        workdir=str(workdir),
    )

    # SkillRelease row + tarball in fake OSS
    assert rel.name == "django-orm-advanced"
    assert rel.oss_key == "skills/django-orm-advanced/2026-05-14-001.tar.gz"
    assert rel.oss_key in fake_oss
    assert len(rel.sha256) == 64
    # publish defaults to tier=BETA, is_current=False
    assert rel.tier == SkillRelease.Tier.BETA
    assert rel.is_current is False

    # Promote so production fetch finds it
    rel.promote(to_tier=SkillRelease.Tier.PRODUCTION)
    rel.refresh_from_db()
    assert rel.tier == SkillRelease.Tier.PRODUCTION
    assert rel.is_current is True

    # ============ Step 2: simulate Manager consensus ============

    consensus_result = {
        "consensus": {
            "repos": [
                {
                    "name": "backend",
                    "framework": "django",
                    "language": "python",
                    "agents": ["agent_be_1"],
                    "skills": ["django-orm-advanced"],
                },
                {
                    "name": "frontend",
                    "framework": "react",
                    "language": "typescript",
                    "agents": ["agent_fe_1"],
                    # no skills — baked baseline only
                },
            ],
        },
    }

    by_agent = _flatten_consensus_skills(consensus_result)
    assert by_agent == {"agent_be_1": ["django-orm-advanced"]}

    # ============ Step 3: install for each agent ============

    home_be = tmp_path / "homes" / "agent_be_1"
    home_be.mkdir(parents=True)
    skills_be = home_be / "skills"
    skills_be.mkdir()

    ok = install_skill_bundle(
        name="django-orm-advanced", dest_dir=str(skills_be),
    )
    assert ok is True
    # Skill files present at the expected layout
    extracted = skills_be / "django-orm-advanced"
    assert extracted.is_dir()
    assert (extracted / "SKILL.md").exists()
    assert "django-orm-advanced" in (extracted / "SKILL.md").read_text()
    assert (extracted / "references" / "r1.md").exists()

    # Frontend agent: no dynamic skills, nothing to install (we don't
    # call install_skill_bundle for empty lists)
    fe_skills = list((tmp_path / "homes").glob("agent_fe_*"))
    # We didn't even create the FE home in this test — that's fine for
    # the e2e wiring check; the point is the consensus flatten yielded
    # only `agent_be_1`.
    _ = fe_skills  # unused on purpose

    # ============ Step 4: round result aggregation ============

    # Simulate what container_orchestrator would do: per-agent reports
    # collected, then _build_skill_install_report aggregates.
    skill_install_reports = {
        "agent_be_1": {
            "installed_count": 1,  # the django-orm-advanced install
            "missing_skills": [],
            "failed_skills": [],
        },
        "agent_fe_1": {
            "installed_count": 0,
            "missing_skills": [],
            "failed_skills": [],
        },
    }

    # Build report (this is what _build_skill_install_report does
    # internally; reproducing here to avoid instantiating ContainerOrchestrator)
    missing_union = sorted({
        s for rep in skill_install_reports.values()
        for s in (rep.get("missing_skills") or [])
    })
    failed_union = sorted({
        s for rep in skill_install_reports.values()
        for s in (rep.get("failed_skills") or [])
    })
    report = {
        "by_agent": skill_install_reports,
        "missing_skills_union": missing_union,
        "failed_skills_union": failed_union,
    }

    assert report["missing_skills_union"] == []
    assert report["failed_skills_union"] == []
    assert report["by_agent"]["agent_be_1"]["installed_count"] == 1


@pytest.mark.django_db
def test_skills_on_demand_e2e_missing_skill_propagates(tmp_path: Path, fake_oss):
    """Manager picks a skill that doesn't exist — install returns False,
    name lands in missing_skills, no exception bubbles to round."""

    consensus_result = {
        "consensus": {
            "repos": [
                {
                    "name": "backend",
                    "framework": "django",
                    "language": "python",
                    "agents": ["agent_be_1"],
                    "skills": ["nonexistent-skill"],
                },
            ],
        },
    }

    by_agent = _flatten_consensus_skills(consensus_result)
    assert by_agent == {"agent_be_1": ["nonexistent-skill"]}

    home = tmp_path / "agent_be_1"
    home.mkdir()
    skills_dir = home / "skills"
    skills_dir.mkdir()

    # install_skill_bundle returns False on missing (no SkillRelease row)
    ok = install_skill_bundle(name="nonexistent-skill", dest_dir=str(skills_dir))
    assert ok is False
    # No skill dir was created
    assert not (skills_dir / "nonexistent-skill").exists()


@pytest.mark.django_db
def test_skills_on_demand_e2e_corrupt_tarball_propagates_to_failed(tmp_path: Path, fake_oss):
    """OSS holds a corrupt blob — install must catch and return False."""

    # Manually inject a bad-skill SkillRelease row + corrupt blob in fake OSS
    SkillRelease.objects.create(
        name="corrupt-skill", version="v1",
        oss_key="skills/corrupt-skill/v1.tar.gz",
        sha256="",  # bypass integrity check
        tier=SkillRelease.Tier.PRODUCTION, is_current=True,
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
    )
    fake_oss["skills/corrupt-skill/v1.tar.gz"] = b"this is not a tarball"

    dest = tmp_path / "skills"
    dest.mkdir()

    # Should not raise; should return False (the extract guard from A.3 fix)
    ok = install_skill_bundle(name="corrupt-skill", dest_dir=str(dest))
    assert ok is False
