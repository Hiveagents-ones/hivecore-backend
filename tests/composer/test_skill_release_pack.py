from __future__ import annotations
import hashlib
import io
import tarfile
from pathlib import Path

from orchestration.composer.skill_registry import pack_skill_bundle


def test_pack_skill_bundle_contains_all_files(tmp_path: Path):
    bundle = tmp_path / "demo"
    (bundle / "references").mkdir(parents=True)
    (bundle / "SKILL.md").write_text("---\nname: demo\n---\nbody\n")
    (bundle / "references" / "r1.md").write_text("ref1")

    blob, sha = pack_skill_bundle(str(bundle))

    assert sha == hashlib.sha256(blob).hexdigest()
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as t:
        names = sorted(m.name for m in t.getmembers() if m.isfile())
    assert names == ["SKILL.md", "references/r1.md"]


def test_pack_skill_bundle_deterministic_for_same_input(tmp_path: Path):
    bundle = tmp_path / "demo"
    bundle.mkdir()
    (bundle / "SKILL.md").write_text("x")

    blob1, sha1 = pack_skill_bundle(str(bundle))
    blob2, sha2 = pack_skill_bundle(str(bundle))
    # gzip embeds mtime by default — must be normalized
    assert sha1 == sha2
