"""Tests for reference-material archive expansion (Phase A-0).

``_safe_extract_archive`` expands user-uploaded archives into the
shared references directory so agents see member files instead of an
opaque archive name. It must reject path traversal, truncate on the
entry/byte bomb guards, and never raise (corrupt input → ``[]``).

The ``machine_readable`` label helpers are covered too — the
acceptance layer parses the ``— machine_readable: yes/no`` manifest
suffix verbatim, so the yes/no mapping is pinned here.
"""

import os
import tarfile
import zipfile

from orchestration.container_orchestrator import (
    _archive_base_name,
    _archive_kind,
    _machine_readable_label,
    _safe_extract_archive,
)


def _make_zip(path, entries):
    """Create a zip file at ``path`` from ``{name: bytes}`` entries."""
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


# ---------------------------------------------------------------------------
# _safe_extract_archive — zip happy path
# ---------------------------------------------------------------------------

def test_zip_extracts_nested_members(tmp_path):
    archive = str(tmp_path / "assets.zip")
    _make_zip(archive, {
        "a.txt": b"hello",
        "img/logo.png": b"\x89PNG",
    })
    dest = str(tmp_path / "out")

    result = _safe_extract_archive(archive, dest)

    assert sorted(result) == ["a.txt", "img/logo.png"]
    with open(os.path.join(dest, "a.txt"), "rb") as f:
        assert f.read() == b"hello"
    with open(os.path.join(dest, "img", "logo.png"), "rb") as f:
        assert f.read() == b"\x89PNG"


def test_tar_gz_extracts_members(tmp_path):
    archive = str(tmp_path / "assets.tar.gz")
    src = tmp_path / "src.bin"
    src.write_bytes(b"data")
    with tarfile.open(archive, "w:gz") as tf:
        tf.add(str(src), arcname="inner/data.bin")
    dest = str(tmp_path / "out")

    result = _safe_extract_archive(archive, dest)

    assert result == ["inner/data.bin"]
    with open(os.path.join(dest, "inner", "data.bin"), "rb") as f:
        assert f.read() == b"data"


# ---------------------------------------------------------------------------
# _safe_extract_archive — safety constraints
# ---------------------------------------------------------------------------

def test_zip_path_traversal_members_are_skipped(tmp_path):
    archive = str(tmp_path / "evil.zip")
    _make_zip(archive, {
        "../escape.txt": b"evil",
        "/abs.txt": b"evil",
        "safe.txt": b"ok",
    })
    dest = str(tmp_path / "out")

    result = _safe_extract_archive(archive, dest)

    assert result == ["safe.txt"]
    assert not (tmp_path / "escape.txt").exists()
    assert not os.path.exists(os.path.join(dest, "escape.txt"))


def test_zip_truncates_at_max_entries(tmp_path):
    archive = str(tmp_path / "many.zip")
    _make_zip(archive, {f"f{i}.txt": b"x" for i in range(10)})
    dest = str(tmp_path / "out")

    result = _safe_extract_archive(archive, dest, max_entries=3)

    assert len(result) == 3


def test_zip_truncates_at_max_bytes(tmp_path):
    archive = str(tmp_path / "big.zip")
    _make_zip(archive, {"a.bin": b"x" * 100, "b.bin": b"y" * 100})
    dest = str(tmp_path / "out")

    result = _safe_extract_archive(archive, dest, max_bytes=150)

    assert result == ["a.bin"]


def test_corrupt_zip_returns_empty(tmp_path):
    archive = str(tmp_path / "broken.zip")
    with open(archive, "wb") as f:
        f.write(b"this is not a zip file")
    dest = str(tmp_path / "out")

    assert _safe_extract_archive(archive, dest) == []


def test_unsupported_extension_returns_empty(tmp_path):
    archive = str(tmp_path / "notes.rar")
    with open(archive, "wb") as f:
        f.write(b"whatever")

    assert _safe_extract_archive(archive, str(tmp_path / "out")) == []


def test_missing_file_returns_empty(tmp_path):
    missing = str(tmp_path / "nope.zip")

    assert _safe_extract_archive(missing, str(tmp_path / "out")) == []


# ---------------------------------------------------------------------------
# helpers: _archive_kind / _archive_base_name / _machine_readable_label
# ---------------------------------------------------------------------------

def test_archive_kind_classification():
    assert _archive_kind("a.zip") == "zip"
    assert _archive_kind("a.ZIP") == "zip"
    assert _archive_kind("a.tar") == "tar"
    assert _archive_kind("a.tar.gz") == "tar"
    assert _archive_kind("a.tgz") == "tar"
    assert _archive_kind("a.rar") == ""
    assert _archive_kind("a.txt") == ""


def test_archive_base_name_strips_compound_suffix():
    assert _archive_base_name("assets.zip") == "assets"
    assert _archive_base_name("assets.tar.gz") == "assets"
    assert _archive_base_name("assets.tgz") == "assets"
    assert _archive_base_name("assets.tar") == "assets"


def test_machine_readable_label_mapping():
    for name in (
        "a.png", "a.jpg", "a.jpeg", "a.gif", "a.webp", "a.svg",
        "a.txt", "a.md", "a.csv", "a.json", "a.xml", "a.yaml",
        "a.html", "sub/dir/b.PNG",
    ):
        assert _machine_readable_label(name) == "yes", name
    for name in ("a.zip", "a.psd", "a.bin", "a.docx", "noext"):
        assert _machine_readable_label(name) == "no", name
