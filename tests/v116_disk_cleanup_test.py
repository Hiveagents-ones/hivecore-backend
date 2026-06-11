"""v116-1a: Disk cleanup at agent startup."""
import os

import pytest


def test_push_code_has_npm_cleanup():
    """Bundle start script must include npm cache cleanup hook."""
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script_path = os.path.join(repo_root, "deploy/orchestrator/push_code.sh")
    with open(script_path) as f:
        content = f.read()
    assert "npm cache clean" in content or "_cacache" in content, (
        "v116-1a: push_code.sh must include npm cache cleanup"
    )
    assert "v116-1a" in content, "tag with marker"


@pytest.mark.skip(
    reason="requires external runtime: deploy/orchestrator/agent-config/"
    "bashrc-extra.sh is not vendored into the backend repo (it lives in "
    "the sibling yiju/deploy/ git repo). backend/deploy/orchestrator/ only "
    "ships push_code.sh, so this file is absent here (FileNotFoundError)."
)
def test_bashrc_extra_has_npm_cleanup():
    """agent-config/bashrc-extra.sh must include npm cache cleanup for agent startup."""
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    bashrc_path = os.path.join(
        repo_root, "deploy/orchestrator/agent-config/bashrc-extra.sh"
    )
    with open(bashrc_path) as f:
        content = f.read()
    assert "npm cache clean" in content or "_cacache" in content, (
        "v116-1a: bashrc-extra.sh must include npm cache cleanup"
    )
    assert "v116-1a" in content, "v116-1a marker must appear in bashrc-extra.sh"
