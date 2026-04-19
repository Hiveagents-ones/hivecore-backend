# -*- coding: utf-8 -*-
"""v104 #7-A: contract drift scanner finds frontend fetch URLs not
in consensus.api_contracts."""
import os
import tempfile
import textwrap


def _make_frontend_tree(base: str, files: dict[str, str]) -> None:
    for rel, content in files.items():
        path = os.path.join(base, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)


def test_drift_scanner_finds_fetch_not_in_contracts():
    from orchestration.container_orchestrator import _check_contract_drift
    with tempfile.TemporaryDirectory() as repo:
        _make_frontend_tree(repo, {
            "frontend/src/api.ts": textwrap.dedent("""\
                export async function getShare(id) {
                  return fetch(`/api/share/track?id=${id}`);
                }
            """),
        })
        contracts = [{"path": "/api/shares/track", "method": "GET"}]
        drift = _check_contract_drift(repo, contracts)
        assert len(drift) == 1
        assert drift[0]["type"] == "contract_drift"
        assert "/api/share/track" in drift[0]["detail"]


def test_drift_scanner_allows_declared_urls():
    from orchestration.container_orchestrator import _check_contract_drift
    with tempfile.TemporaryDirectory() as repo:
        _make_frontend_tree(repo, {
            "frontend/src/api.ts": (
                "fetch('/api/user/profile')\n"
            ),
        })
        contracts = [{"path": "/api/user/profile"}]
        assert _check_contract_drift(repo, contracts) == []


def test_drift_scanner_detects_axios_variants():
    from orchestration.container_orchestrator import _check_contract_drift
    with tempfile.TemporaryDirectory() as repo:
        _make_frontend_tree(repo, {
            "frontend/src/client.ts": textwrap.dedent("""\
                import axios from "axios";
                axios.get("/api/a/b");
                axios.post("/api/c/d", {});
                axios.delete("/api/e/f");
                axios.put("/api/g/h", {});
                axios.patch("/api/i/j", {});
            """),
        })
        contracts = [{"path": "/api/a/b"}]
        drift = _check_contract_drift(repo, contracts)
        assert len(drift) == 4
        detected = {d["detail"] for d in drift}
        for p in ["/api/c/d", "/api/e/f", "/api/g/h", "/api/i/j"]:
            assert any(p in d for d in detected)


def test_drift_scanner_ignores_non_api_urls():
    from orchestration.container_orchestrator import _check_contract_drift
    with tempfile.TemporaryDirectory() as repo:
        _make_frontend_tree(repo, {
            "frontend/src/ext.ts": textwrap.dedent("""\
                fetch("https://example.com/external");
                fetch("/static/logo.png");
                fetch("/assets/sprite.svg");
            """),
        })
        assert _check_contract_drift(repo, []) == []


def test_drift_scanner_empty_contracts_flags_all_api_calls():
    from orchestration.container_orchestrator import _check_contract_drift
    with tempfile.TemporaryDirectory() as repo:
        _make_frontend_tree(repo, {
            "frontend/src/app.ts": "fetch('/api/x');",
        })
        drift = _check_contract_drift(repo, [])
        assert len(drift) == 1
        assert "/api/x" in drift[0]["detail"]


def test_drift_scanner_handles_missing_frontend_dir():
    from orchestration.container_orchestrator import _check_contract_drift
    with tempfile.TemporaryDirectory() as repo:
        drift = _check_contract_drift(
            repo, [{"path": "/api/x"}],
        )
        assert drift == []


def test_drift_scanner_dedupes_same_url_in_multiple_files():
    from orchestration.container_orchestrator import _check_contract_drift
    with tempfile.TemporaryDirectory() as repo:
        _make_frontend_tree(repo, {
            "frontend/src/a.ts": "fetch('/api/dup');",
            "frontend/src/b.ts": "fetch('/api/dup');",
        })
        drift = _check_contract_drift(repo, [])
        assert len(drift) == 1


def test_drift_scanner_strips_query_string_for_match():
    from orchestration.container_orchestrator import _check_contract_drift
    with tempfile.TemporaryDirectory() as repo:
        _make_frontend_tree(repo, {
            "frontend/src/app.ts": (
                "fetch('/api/users?page=1&size=10');"
            ),
        })
        contracts = [{"path": "/api/users"}]
        assert _check_contract_drift(repo, contracts) == []
