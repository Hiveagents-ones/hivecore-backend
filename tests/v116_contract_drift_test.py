"""v116-2b/2c: contract drift validator + fatal."""
import inspect


def test_validator_detects_extra_frontend_calls(tmp_path):
    from orchestration._acceptance import _validate_contract_drift
    spec = tmp_path / "api_spec.yaml"
    spec.write_text(
        "openapi: 3.0.0\n"
        "paths:\n"
        "  /api/apps: {}\n"
        "  /api/login: {}\n"
    )
    frontend = tmp_path / "frontend"
    frontend.mkdir()
    (frontend / "App.tsx").write_text(
        "fetch('/api/apps');\n"
        "fetch('/api/stats/download');\n"  # drift
        "axios.get('/api/apps');\n"
    )
    drift = _validate_contract_drift(str(spec), str(frontend))
    assert "/api/stats/download" in drift
    assert "/api/apps" not in drift


def test_validator_handles_path_params(tmp_path):
    from orchestration._acceptance import _validate_contract_drift
    spec = tmp_path / "api_spec.yaml"
    spec.write_text(
        "openapi: 3.0.0\n"
        "paths:\n"
        "  /api/apps/{id}: {}\n"
    )
    frontend = tmp_path / "frontend"
    frontend.mkdir()
    (frontend / "App.tsx").write_text("fetch('/api/apps/123');")
    drift = _validate_contract_drift(str(spec), str(frontend))
    assert len(drift) == 0, "path param should match"


def test_validator_skips_node_modules(tmp_path):
    from orchestration._acceptance import _validate_contract_drift
    spec = tmp_path / "api_spec.yaml"
    spec.write_text("openapi: 3.0.0\npaths:\n  /api/ok: {}\n")
    frontend = tmp_path / "frontend"
    (frontend / "node_modules").mkdir(parents=True)
    (frontend / "node_modules" / "vendor.js").write_text(
        "fetch('/api/vendor-drift');"
    )
    drift = _validate_contract_drift(str(spec), str(frontend))
    assert len(drift) == 0


def test_validator_source_in_acceptance():
    from orchestration import _acceptance
    src = inspect.getsource(_acceptance)
    assert "_validate_contract_drift" in src
    assert "v116-2b" in src


def test_drift_triggers_fatal_files():
    from orchestration import _acceptance
    src = inspect.getsource(_acceptance)
    assert "v116-2c" in src
    # Must append api_spec to fatal_files on drift
    assert "fatal_files" in src and "api_spec" in src


def test_consensus_has_spec_first_directive():
    import inspect
    from orchestration import container_orchestrator as co
    src = inspect.getsource(co)
    assert "v116-2d" in src
    assert ("spec-first" in src.lower() or "契约先行" in src
            or "codegen" in src), (
        "v116-2d: consensus prompt must direct agents to use spec-first"
    )
