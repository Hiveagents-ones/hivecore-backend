# -*- coding: utf-8 -*-
"""v109.1 — integration-verify template bash correctness.

Pin the v108 T1 `_INTEGRATION_VERIFY_TEMPLATES` templates to the
v109-A jq + POSIX shell + fail tracking pattern so a silent regression
to `.paths[].path` / bash-only `${rc:0:1}` / missing exit code is
caught by unit tests.
"""
from orchestration.container_orchestrator import (
    _INTEGRATION_VERIFY_TEMPLATES,
)


def _both_templates():
    return [
        ("code-frontend", _INTEGRATION_VERIFY_TEMPLATES["code-frontend"]),
        ("code-backend",  _INTEGRATION_VERIFY_TEMPLATES["code-backend"]),
    ]


def test_jq_handles_list_and_openapi_shapes():
    for name, body in _both_templates():
        assert 'type == "array"' in body, (
            f"{name} template missing jq list-shape branch"
        )
        assert '.paths // {}' in body or ".paths[].path" not in body, (
            f"{name} still using broken .paths[].path jq"
        )


def test_fail_tracking_present():
    for name, body in _both_templates():
        assert "fail=0" in body, f"{name} missing fail=0 init"
        assert "fail=1" in body, f"{name} missing fail=1 on failure"
        assert "exit 1" in body, f"{name} missing exit 1 on failure"


def test_posix_case_not_bash_substring():
    for name, body in _both_templates():
        assert "${rc:0:1}" not in body, (
            f"{name} still uses bash-only ${{rc:0:1}}"
        )
        assert 'case "$rc"' in body, f"{name} missing POSIX case"
        assert "5*)" in body, f"{name} missing 5xx branch"
        assert "404)" in body, f"{name} missing 404 branch"


def test_ascii_arrow_in_echo_line():
    # The `echo "$p -> $rc"` log line should use ASCII arrow, not full-width
    for name, body in _both_templates():
        assert "$p -> $rc" in body or "$p → $rc" not in body, (
            f"{name} echo line should prefer ASCII -> over full-width"
        )
