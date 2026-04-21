"""v116-2a: contract-codegen skill exists and is multi-language."""
import os


def test_skill_md_exists_and_multilang():
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    skill = os.path.join(repo, "deploy/skills/contract-codegen/SKILL.md")
    assert os.path.exists(skill), "v116-2a: SKILL.md missing"
    with open(skill) as f:
        content = f.read()
    # multi-language coverage
    for lang in ["TypeScript", "Python", "Go"]:
        assert lang in content, f"v116-2a: SKILL.md missing {lang} playbook"
    # runtime install (not baked into image)
    assert "npx -y" in content or "pip install" in content, (
        "v116-2a: must use runtime install"
    )


def test_check_codegen_ready_script_exists():
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script = os.path.join(
        repo, "deploy/skills/contract-codegen/scripts/check-codegen-ready.sh"
    )
    assert os.path.exists(script)
    with open(script) as f:
        c = f.read()
    assert "generated" in c.lower()
    assert "api_spec" in c.lower() or "openapi" in c.lower()
