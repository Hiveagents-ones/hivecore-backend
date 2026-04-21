"""v113-A: ux_validation_protocol skill files structure & content."""
import os
import stat
from pathlib import Path

_SKILL_DIR = Path(__file__).parent.parent / "deploy" / "skills" / "ux_validation_protocol"


def test_skill_dir_exists():
    assert _SKILL_DIR.is_dir(), "skill dir must exist at deploy/skills/ux_validation_protocol"


def test_skill_md_has_frontmatter_and_phases():
    skill_md = _SKILL_DIR / "SKILL.md"
    assert skill_md.is_file()
    text = skill_md.read_text(encoding="utf-8")
    assert "name: ux_validation_protocol" in text
    assert "description:" in text
    assert "tags:" in text
    # 3 phases
    assert "Phase 1" in text
    assert "Phase 2" in text
    assert "Phase 3" in text
    # MCP tool references
    assert "browser_click" in text
    assert "browser_network_requests" in text
    assert "browser_fill_form" in text
    # self-check invocation
    assert "check-ux-coverage.sh" in text


def test_default_flows_json_valid():
    import json
    flows_json = _SKILL_DIR / "required-flows-default.json"
    assert flows_json.is_file()
    data = json.loads(flows_json.read_text())
    assert "flows" in data
    assert isinstance(data["flows"], list)
    assert len(data["flows"]) >= 5
    for flow in data["flows"]:
        assert "id" in flow and "description" in flow and "tool_sequence" in flow


def test_check_coverage_script_executable():
    script = _SKILL_DIR / "scripts" / "check-ux-coverage.sh"
    assert script.is_file()
    mode = script.stat().st_mode
    assert mode & stat.S_IXUSR, "check-ux-coverage.sh must be executable"


def test_parse_transcript_script_has_main():
    script = _SKILL_DIR / "scripts" / "parse-transcript.py"
    assert script.is_file()
    text = script.read_text(encoding="utf-8")
    assert "--min-clicks" in text
    assert "--min-network" in text
    assert "--min-fill" in text
    assert "browser_click" in text
    assert "browser_network_requests" in text


def test_ux_runner_mounts_skill():
    """_run_ux_validation 必须在 prompt 里引用 skill 路径或名称。"""
    import inspect
    from orchestration import _acceptance
    src = inspect.getsource(_acceptance)
    # skill reference — either abs path or skill name
    assert "/opt/skills/ux_validation_protocol" in src or \
           "ux_validation_protocol" in src, (
        "v113-A Task 2: ux-validation prompt must reference skill"
    )
    # runner prompt location: search back from phase="ux-validation"
    pos = src.find('phase="ux-validation"')
    assert pos > 0
    chunk = src[max(0, pos - 4000):pos + 100]
    assert "ux_validation_protocol" in chunk, (
        "v113-A Task 2: skill must be referenced in prompt near ux-validation runner"
    )
