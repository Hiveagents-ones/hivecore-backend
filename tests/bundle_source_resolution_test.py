from pathlib import Path


def test_push_code_discovers_the_production_hive_runtime_checkout():
    script = (
        Path(__file__).resolve().parents[1]
        / "deploy"
        / "orchestrator"
        / "push_code.sh"
    ).read_text()

    assert "../hive_runtime/agent/agent_server" in script
    assert "../hive_runtime/orchestrator/agent-config" in script
