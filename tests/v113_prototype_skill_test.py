"""v113-E: prototype_consistency skill files."""
import stat
from pathlib import Path

_SKILL_DIR = Path(__file__).parent.parent / "skills" / "prototype_consistency"


def test_skill_dir_and_files_exist():
    assert _SKILL_DIR.is_dir()
    assert (_SKILL_DIR / "SKILL.md").is_file()
    assert (_SKILL_DIR / "supplement-template.md").is_file()
    assert (_SKILL_DIR / "scripts" / "check-prototype-coverage.sh").is_file()


def test_skill_md_mandates_prototype_read():
    text = (_SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    assert "name: prototype_consistency" in text
    assert "prototypes" in text.lower()
    # Must mandate Read during R1 / consensus
    assert "R1" in text or "consensus" in text.lower() or "必读" in text
    # Supplement task mention
    assert "supplement" in text.lower()


def test_supplement_template_has_sections():
    text = (_SKILL_DIR / "supplement-template.md").read_text(encoding="utf-8")
    # Key sections
    for section in ("Layout", "Components", "Interactions", "Acceptance"):
        assert section in text, f"template missing section: {section}"


def test_check_script_executable():
    script = _SKILL_DIR / "scripts" / "check-prototype-coverage.sh"
    assert script.stat().st_mode & stat.S_IXUSR
