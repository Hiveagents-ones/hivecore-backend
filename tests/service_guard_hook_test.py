"""Unit tests for v106 T1a PreToolUse service-guard hook."""

import json
import os
import subprocess

HOOK = os.path.abspath(
    os.path.join(
        os.path.dirname(__file__),
        "..", "..", "deploy", "orchestrator",
        "agent-config", "hooks", "pretool-service-guard.sh",
    ),
)


def _run(payload: dict) -> tuple[int, str]:
    r = subprocess.run(
        [HOOK],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=10,
    )
    return r.returncode, r.stderr


def test_blocks_naked_vite():
    rc, _ = _run({
        "tool_name": "Bash",
        "tool_input": {"command": "nohup npx vite --port 5173 &"},
    })
    assert rc == 2


def test_blocks_npm_run_dev():
    rc, _ = _run({
        "tool_name": "Bash",
        "tool_input": {"command": "npm run dev"},
    })
    assert rc == 2


def test_blocks_mvn_spring_boot():
    rc, _ = _run({
        "tool_name": "Bash",
        "tool_input": {"command": " mvn spring-boot:run"},
    })
    assert rc == 2


def test_blocks_uvicorn_nohup():
    rc, _ = _run({
        "tool_name": "Bash",
        "tool_input": {
            "command": "nohup uvicorn app:main --port 8000 &",
        },
    })
    assert rc == 2


def test_allows_svc_start():
    rc, _ = _run({
        "tool_name": "Bash",
        "tool_input": {
            "command": (
                "svc-start frontend $MY_SERVICE_PORT /workspace/frontend "
                "npm run dev -- --port $MY_SERVICE_PORT"
            ),
        },
    })
    assert rc == 0


def test_allows_harmless_ls():
    rc, _ = _run({
        "tool_name": "Bash",
        "tool_input": {"command": "ls /workspace"},
    })
    assert rc == 0


def test_allows_non_bash_tool():
    rc, _ = _run({
        "tool_name": "Read",
        "tool_input": {"file_path": "/some/file"},
    })
    assert rc == 0


def test_blocks_pnpm_dev():
    rc, _ = _run({
        "tool_name": "Bash",
        "tool_input": {"command": "pnpm dev"},
    })
    assert rc == 2


def test_blocks_yarn_dev():
    rc, _ = _run({
        "tool_name": "Bash",
        "tool_input": {"command": "yarn dev"},
    })
    assert rc == 2


def test_blocks_django_runserver():
    rc, _ = _run({
        "tool_name": "Bash",
        "tool_input": {
            "command": "python manage.py runserver 0.0.0.0:8000",
        },
    })
    assert rc == 2


def test_block_reason_mentions_svc_start():
    _, err = _run({
        "tool_name": "Bash",
        "tool_input": {"command": "npm run dev"},
    })
    assert "svc-start" in err


def test_malformed_input_allows():
    r = subprocess.run(
        [HOOK],
        input="not-json",
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert r.returncode == 0
