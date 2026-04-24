"""v126 T10: regression playbook bootstrap."""
from orchestration._regression_playbook import (
    DEFAULT_PLAYBOOK,
    load_playbook,
)


def test_default_playbook_has_known_patterns():
    # Hard-coded patterns from postmortem memory
    joined = "\n".join(DEFAULT_PLAYBOOK)
    assert "Gantt" in joined or "gantt" in joined.lower()
    assert "dnd-kit" in joined.lower() or "drag" in joined.lower()
    assert "TipTap" in joined or "tiptap" in joined.lower() or "editor" in joined.lower()


def test_playbook_entries_are_short_one_liners():
    for entry in DEFAULT_PLAYBOOK:
        assert len(entry) <= 300, f"entry too long: {entry!r}"
        assert "\n" not in entry, f"entry has newline: {entry!r}"


def test_playbook_has_at_least_5_and_at_most_10_entries():
    """Keep prompt size manageable."""
    assert 5 <= len(DEFAULT_PLAYBOOK) <= 10


def test_load_playbook_returns_default_when_no_file():
    """No override file → DEFAULT_PLAYBOOK used verbatim."""
    result = load_playbook(override_path="/nonexistent/path/playbook.txt")
    assert result == DEFAULT_PLAYBOOK


def test_load_playbook_reads_override_file(tmp_path):
    override = tmp_path / "pb.txt"
    override.write_text("custom-A\ncustom-B\ncustom-C\ncustom-D\ncustom-E\n",
                        encoding="utf-8")
    result = load_playbook(override_path=str(override))
    assert result == ["custom-A", "custom-B", "custom-C", "custom-D", "custom-E"]
