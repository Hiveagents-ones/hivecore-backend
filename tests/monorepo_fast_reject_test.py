"""R4.5a regression tests for locked monorepo service ownership."""

import json
import inspect
from types import SimpleNamespace

import pytest

from orchestration.container_orchestrator import (
    ContainerOrchestrator,
    _fast_reject_check,
    _realpath_within,
    _rebind_consensus_runtime_owners,
)


PLANS = {
    "frontend-agent": {
        "subtasks": [{"files": ["main/apps/frontend/src/App.tsx"]}],
    },
    "backend-agent": {
        "subtasks": [{"files": ["main/apps/backend/app.py"]}],
    },
}

SINGLE_SERVICE_PLANS = {
    "frontend-agent": {
        "subtasks": [{
            "files": ["frontend/src/App.tsx"],
            "target_service": "frontend",
            "deployment_effect": "modify_existing",
        }],
    },
    "backend-agent": {
        "subtasks": [{
            "files": [
                "frontend/public/api/beans.json",
                "frontend/docs/beans-schema.md",
            ],
            "target_service": "frontend",
            "deployment_effect": "modify_existing",
        }],
    },
}

CONSENSUS = {
    "repos": [{
        "name": "main",
        "agents": ["frontend-agent", "backend-agent"],
    }],
}

SINGLE_SERVICE_CONSENSUS = {
    "repos": [{
        "name": "frontend",
        "agents": ["frontend-agent", "backend-agent"],
    }],
}

CONFIG_MAP = {
    "frontend-agent": {"template": "code-frontend", "role": "frontend"},
    "backend-agent": {"template": "code-backend", "role": "backend"},
}


def _single_service_plan(
    files: list[str],
    deployment_effect: str = "modify_existing",
    target_service: str = "frontend",
) -> dict:
    return {
        "subtasks": [{
            "files": files,
            "target_service": target_service,
            "deployment_effect": deployment_effect,
        }],
    }


def test_locked_monorepo_with_independent_service_runners_passes():
    """Do not reject one repo when each deployable service has its runner."""
    services = {
        "services": {
            "frontend": {
                "framework": "React + Vite",
                "port": 3000,
                "service_runners": ["frontend-agent"],
            },
            "backend": {
                "framework": "FastAPI",
                "port": 3001,
                "service_runners": ["backend-agent"],
            },
        },
    }

    assert _fast_reject_check(
        PLANS,
        CONSENSUS,
        CONFIG_MAP,
        services=services,
        allow_locked_monorepo=True,
    ) == []


def test_locked_independent_services_reject_unknown_runnable_sibling():
    """An extra runnable service must not be ignored after expected matches."""
    services = {
        "services": {
            "frontend": {
                "framework": "React + Vite",
                "port": 3000,
                "service_runners": ["frontend-agent"],
            },
            "backend": {
                "framework": "FastAPI",
                "port": 3001,
                "service_runners": ["backend-agent"],
            },
            "worker": {
                "framework": "custom-runtime",
                "port": 9000,
            },
        },
    }

    issues = _fast_reject_check(
        PLANS,
        CONSENSUS,
        CONFIG_MAP,
        services=services,
        allow_locked_monorepo=True,
    )

    assert len(issues) == 1
    assert "必须拆成 ≥2 个仓库" in issues[0]


def test_locked_independent_services_reject_swapped_named_runners():
    """Explicit service category and runner specialty must agree."""
    services = {
        "services": {
            "frontend": {
                "framework": "React + Vite",
                "port": 3000,
                "service_runners": ["backend-agent"],
            },
            "backend": {
                "framework": "FastAPI",
                "port": 3001,
                "service_runners": ["frontend-agent"],
            },
        },
    }

    issues = _fast_reject_check(
        PLANS,
        CONSENSUS,
        CONFIG_MAP,
        services=services,
        allow_locked_monorepo=True,
    )

    assert len(issues) == 1
    assert "必须拆成 ≥2 个仓库" in issues[0]


def test_locked_single_service_allows_cross_specialty_collaboration():
    """A backend specialist need not imply a second deployed service.

    This mirrors the persisted production shape for a static JSON endpoint:
    one frontend service is deployed while frontend and backend specialists
    collaborate in the same locked repository.
    """
    services = {
        "services": {
            "frontend": {
                "framework": "code-frontend",
                "port": 5173,
                "service_runners": ["frontend-agent"],
            },
        },
        "api_contracts": [],
    }

    assert _fast_reject_check(
        SINGLE_SERVICE_PLANS,
        SINGLE_SERVICE_CONSENSUS,
        CONFIG_MAP,
        services=services,
        allow_locked_monorepo=True,
    ) == []


def test_persisted_single_service_is_rebound_before_locked_check():
    """Production-shaped consensus memory receives the current owner."""
    persisted_spec = {
        "repos": [{"name": "frontend", "framework": "", "port": 3000}],
    }
    persisted_services = {
        "services": {
            "frontend": {"framework": "code-frontend", "port": 5173},
        },
        "api_contracts": [],
    }
    spec, services = _rebind_consensus_runtime_owners(
        persisted_spec,
        persisted_services,
        CONFIG_MAP,
    )

    assert services["services"]["frontend"]["service_runners"] == [
        "frontend-agent",
    ]
    assert _fast_reject_check(
        SINGLE_SERVICE_PLANS,
        spec,
        CONFIG_MAP,
        services=services,
        allow_locked_monorepo=True,
    ) == []


def test_locked_single_service_requires_a_matching_current_runner():
    """A persisted single service is safe only with a live matching owner."""
    services = {
        "services": {
            "frontend": {
                "framework": "code-frontend",
                "port": 5173,
                "service_runners": ["backend-agent"],
            },
        },
    }

    issues = _fast_reject_check(
        SINGLE_SERVICE_PLANS,
        SINGLE_SERVICE_CONSENSUS,
        CONFIG_MAP,
        services=services,
        allow_locked_monorepo=True,
    )

    assert len(issues) == 1
    assert "必须拆成 ≥2 个仓库" in issues[0]


def test_locked_single_service_rejects_unknown_second_service():
    """An unowned second runtime cannot hide behind an unknown category."""
    services = {
        "services": {
            "frontend": {
                "framework": "code-frontend",
                "port": 5173,
                "service_runners": ["frontend-agent"],
            },
            "worker": {
                "framework": "custom-runtime",
                "port": 9000,
            },
        },
    }

    issues = _fast_reject_check(
        SINGLE_SERVICE_PLANS,
        SINGLE_SERVICE_CONSENSUS,
        CONFIG_MAP,
        services=services,
        allow_locked_monorepo=True,
    )

    assert len(issues) == 1
    assert "必须拆成 ≥2 个仓库" in issues[0]


def test_locked_single_service_rejects_second_runtime_plan():
    """A collaborator cannot introduce a backend process into one service."""
    services = {
        "services": {
            "frontend": {
                "framework": "code-frontend",
                "port": 5173,
                "service_runners": ["frontend-agent"],
            },
        },
    }

    plans = {
        **SINGLE_SERVICE_PLANS,
        "backend-agent": _single_service_plan(
            ["frontend/apps/backend/app.py"],
            deployment_effect="add_service",
        ),
    }

    issues = _fast_reject_check(
        plans,
        SINGLE_SERVICE_CONSENSUS,
        CONFIG_MAP,
        services=services,
        allow_locked_monorepo=True,
    )

    assert len(issues) == 1
    assert "禁止 add_service" in issues[0]


def test_locked_single_service_rejects_missing_deployment_declaration():
    """Old or malformed plans cannot bypass the explicit service contract."""
    services = {
        "services": {
            "frontend": {
                "framework": "code-frontend",
                "port": 5173,
                "service_runners": ["frontend-agent"],
            },
        },
    }
    plans = {
        **SINGLE_SERVICE_PLANS,
        "frontend-agent": {
            "subtasks": [{"files": ["frontend/src/App.tsx"]}],
        },
    }

    issues = _fast_reject_check(
        plans,
        SINGLE_SERVICE_CONSENSUS,
        CONFIG_MAP,
        services=services,
        allow_locked_monorepo=True,
    )

    assert len(issues) == 1
    assert "缺少合法部署声明" in issues[0]


def test_locked_single_service_validates_after_runner_plan_drops():
    """A missing runner plan cannot erase its category from the team."""
    services = {
        "services": {
            "frontend": {
                "framework": "code-frontend",
                "port": 5173,
                "service_runners": ["frontend-agent"],
            },
        },
    }
    plans = {
        "backend-agent": _single_service_plan(
            ["frontend/apps/backend/app.py"],
            deployment_effect="add_service",
            target_service="backend",
        ),
    }

    issues = _fast_reject_check(
        plans,
        SINGLE_SERVICE_CONSENSUS,
        CONFIG_MAP,
        services=services,
        allow_locked_monorepo=True,
    )

    assert len(issues) == 1
    assert "缺少合法部署声明" in issues[0]


def test_locked_single_service_rejects_collaborator_source_code():
    """A non-runner specialty may contribute data, not runtime source."""
    services = {
        "services": {
            "frontend": {
                "framework": "code-frontend",
                "port": 5173,
                "service_runners": ["frontend-agent"],
            },
        },
    }
    plans = {
        **SINGLE_SERVICE_PLANS,
        "backend-agent": _single_service_plan(
            ["frontend/src/index.ts"],
        ),
    }

    issues = _fast_reject_check(
        plans,
        SINGLE_SERVICE_CONSENSUS,
        CONFIG_MAP,
        services=services,
        allow_locked_monorepo=True,
    )

    assert len(issues) == 1
    assert "新增独立部署代码" in issues[0]


def test_locked_single_service_rejects_runner_outside_locked_repo():
    """Even the service runner remains inside the authoritative repo."""
    services = {
        "services": {
            "frontend": {
                "framework": "code-frontend",
                "port": 5173,
                "service_runners": ["frontend-agent"],
            },
        },
    }
    plans = {
        **SINGLE_SERVICE_PLANS,
        "frontend-agent": _single_service_plan(
            ["other-project/App.tsx"],
        ),
    }

    issues = _fast_reject_check(
        plans,
        SINGLE_SERVICE_CONSENSUS,
        CONFIG_MAP,
        services=services,
        allow_locked_monorepo=True,
    )

    assert len(issues) == 1
    assert "现有 frontend 仓库" in issues[0]


def test_locked_single_service_rejects_runner_hidden_backend_runtime():
    """The runner cannot hide a second runtime beneath the locked root."""
    services = {
        "services": {
            "frontend": {
                "framework": "code-frontend",
                "port": 5173,
                "service_runners": ["frontend-agent"],
            },
        },
    }
    plans = {
        **SINGLE_SERVICE_PLANS,
        "frontend-agent": _single_service_plan(
            ["frontend/apps/backend/app.py"],
            deployment_effect="add_service",
        ),
    }

    issues = _fast_reject_check(
        plans,
        SINGLE_SERVICE_CONSENSUS,
        CONFIG_MAP,
        services=services,
        allow_locked_monorepo=True,
    )

    assert len(issues) == 1
    assert "禁止 add_service" in issues[0]


def test_locked_single_service_rejects_parent_path_escape():
    """Lexical traversal cannot satisfy the locked-root boundary."""
    services = {
        "services": {
            "frontend": {
                "framework": "code-frontend",
                "port": 5173,
                "service_runners": ["frontend-agent"],
            },
        },
    }
    plans = {
        **SINGLE_SERVICE_PLANS,
        "frontend-agent": _single_service_plan(
            ["frontend/../other-project/App.tsx"],
        ),
    }

    issues = _fast_reject_check(
        plans,
        SINGLE_SERVICE_CONSENSUS,
        CONFIG_MAP,
        services=services,
        allow_locked_monorepo=True,
    )

    assert len(issues) == 1
    assert "现有 frontend 仓库" in issues[0]


def test_locked_single_service_rejects_services_contract_mutation():
    """Agent plans cannot rewrite the authoritative service topology."""
    services = {
        "services": {
            "frontend": {
                "framework": "code-frontend",
                "port": 5173,
                "service_runners": ["frontend-agent"],
            },
        },
    }
    plans = {
        **SINGLE_SERVICE_PLANS,
        "backend-agent": _single_service_plan(
            ["shared/services.json"],
            deployment_effect="none",
        ),
    }

    issues = _fast_reject_check(
        plans,
        SINGLE_SERVICE_CONSENSUS,
        CONFIG_MAP,
        services=services,
        allow_locked_monorepo=True,
    )

    assert len(issues) == 1
    assert "shared/services.json" in issues[0]
    assert "执行阶段不可变" in issues[0]


def test_locked_single_service_rejects_non_runner_startup_manifest():
    """A collaborator cannot become the service command authority."""
    services = {
        "services": {
            "frontend": {
                "framework": "code-frontend",
                "port": 5173,
                "service_runners": ["frontend-agent"],
            },
        },
    }
    plans = {
        **SINGLE_SERVICE_PLANS,
        "backend-agent": _single_service_plan(
            ["shared/startup_backend-agent.json"],
            deployment_effect="none",
        ),
    }

    issues = _fast_reject_check(
        plans,
        SINGLE_SERVICE_CONSENSUS,
        CONFIG_MAP,
        services=services,
        allow_locked_monorepo=True,
    )

    assert len(issues) == 1
    assert "无权规划启动清单" in issues[0]


def _locked_runtime_orchestrator(tmp_path):
    services = {
        "services": {
            "frontend": {
                "framework": "code-frontend",
                "port": 5173,
                "service_runners": ["frontend-agent"],
            },
        },
    }
    orchestrator = object.__new__(ContainerOrchestrator)
    orchestrator.config = {
        "_locked_services_snapshot": services,
    }
    orchestrator._shared_dir = str(tmp_path)
    orchestrator._sidecar_mode = False
    orchestrator.workspace = SimpleNamespace(
        repo_dir="",
        _clones={},
    )
    (tmp_path / "services.json").write_text(
        json.dumps(services),
        encoding="utf-8",
    )
    return orchestrator


def test_locked_runtime_topology_accepts_exact_service_manifest(tmp_path):
    """Execution may start exactly the locked service name and port."""
    orchestrator = _locked_runtime_orchestrator(tmp_path)

    orchestrator._validate_locked_runtime_topology([
        {"name": "frontend", "port": 5173},
    ])


def test_locked_runtime_artifacts_accept_exact_structured_manifest(tmp_path):
    """A complete per-service manifest satisfies the execution gate."""
    orchestrator = _locked_runtime_orchestrator(tmp_path)
    (tmp_path / "startup_frontend-agent.json").write_text(
        json.dumps({
            "services": [{"name": "frontend", "port": 5173}],
        }),
        encoding="utf-8",
    )

    assert orchestrator._validate_locked_runtime_artifacts() == [
        {"name": "frontend", "port": 5173},
    ]


def test_locked_runtime_ignores_user_owned_startup_json(tmp_path):
    """Generic application config is not a locked runner manifest."""
    orchestrator = _locked_runtime_orchestrator(tmp_path)
    (tmp_path / "startup_frontend-agent.json").write_text(
        json.dumps({
            "services": [{"name": "frontend", "port": 5173}],
        }),
        encoding="utf-8",
    )
    clone = tmp_path / "agent-clone"
    clone.mkdir()
    (clone / "startup.json").write_text(
        json.dumps({"application": "user-owned"}),
        encoding="utf-8",
    )
    orchestrator.workspace._clones = {"frontend-agent": str(clone)}

    assert orchestrator._validate_locked_runtime_artifacts() == [
        {"name": "frontend", "port": 5173},
    ]


def test_locked_runtime_rejects_initializer_authority_drift(tmp_path):
    orchestrator = _locked_runtime_orchestrator(tmp_path)
    orchestrator.config["_locked_services_snapshot"]["services"][
        "frontend"
    ]["initializer_agent"] = "frontend-agent"
    services_path = tmp_path / "services.json"
    current = json.loads(services_path.read_text(encoding="utf-8"))
    current["services"]["frontend"]["initializer_agent"] = (
        "backend-collaborator"
    )
    services_path.write_text(json.dumps(current), encoding="utf-8")

    with pytest.raises(RuntimeError, match="topology changed"):
        orchestrator._validate_locked_runtime_topology()


def test_locked_runtime_artifacts_reject_mixed_flat_manifest(tmp_path):
    """An extra legacy command cannot hide beside a correct manifest."""
    orchestrator = _locked_runtime_orchestrator(tmp_path)
    (tmp_path / "startup_frontend-agent.json").write_text(
        json.dumps({
            "services": [{"name": "frontend", "port": 5173}],
        }),
        encoding="utf-8",
    )
    (tmp_path / "startup_manifest.json").write_text(
        json.dumps({
            "service_url": "http://localhost:8000",
            "startup_command": "python hidden_backend.py",
        }),
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="runner provenance"):
        orchestrator._validate_locked_runtime_artifacts()


def test_locked_runtime_artifacts_reject_non_runner_fragment(tmp_path):
    """A duplicate service tuple cannot hide a different command owner."""
    orchestrator = _locked_runtime_orchestrator(tmp_path)
    manifest = json.dumps({
        "services": [{"name": "frontend", "port": 5173}],
    })
    (tmp_path / "startup_frontend-agent.json").write_text(
        manifest,
        encoding="utf-8",
    )
    (tmp_path / "startup_backend-agent.json").write_text(
        manifest,
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="runner provenance"):
        orchestrator._validate_locked_runtime_artifacts()


def test_locked_runtime_artifacts_reject_compound_start_command(tmp_path):
    """One declared service cannot shell-launch an undeclared sibling."""
    orchestrator = _locked_runtime_orchestrator(tmp_path)
    (tmp_path / "startup_frontend-agent.json").write_text(
        json.dumps({
            "services": [{
                "name": "frontend",
                "port": 5173,
                "start": "npm run preview & python hidden.py",
            }],
        }),
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="compound start command"):
        orchestrator._validate_locked_runtime_artifacts()


def test_locked_runtime_artifacts_reject_other_agent_command_path(tmp_path):
    """A forged runner filename cannot point commands at a peer clone."""
    orchestrator = _locked_runtime_orchestrator(tmp_path)
    (tmp_path / "startup_frontend-agent.json").write_text(
        json.dumps({
            "services": [{
                "name": "frontend",
                "port": 5173,
                "start": (
                    "python /workspace/agent-backend-agent/hidden.py"
                ),
            }],
        }),
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="another agent workspace"):
        orchestrator._validate_locked_runtime_artifacts()


@pytest.mark.asyncio
async def test_locked_start_services_never_executes_manifest_shell(
    tmp_path,
    monkeypatch,
):
    """Locked manifests are discovery data, never shell authority."""
    orchestrator = _locked_runtime_orchestrator(tmp_path)
    orchestrator.workspace.iter_repo_dirs = lambda _root: []
    (tmp_path / "startup_frontend-agent.json").write_text(
        json.dumps({
            "services": [{
                "name": "frontend",
                "port": 5173,
                "start": "python hidden.py",
            }],
        }),
        encoding="utf-8",
    )
    shell_calls = []

    class DeadService:
        returncode = 1

        async def communicate(self):
            return b"", b""

    async def fake_exec(*_args, **_kwargs):
        return DeadService()

    async def fake_shell(*args, **_kwargs):
        shell_calls.append((args, kwargs))
        raise AssertionError("locked manifest shell command executed")

    monkeypatch.setattr(
        "orchestration.container_orchestrator.asyncio."
        "create_subprocess_exec",
        fake_exec,
    )
    monkeypatch.setattr(
        "orchestration.container_orchestrator.asyncio."
        "create_subprocess_shell",
        fake_shell,
    )

    service_url, error = await orchestrator._start_services()

    assert service_url is None
    assert "not executable" in error
    assert shell_calls == []


def test_locked_continuation_upload_has_no_board_agent_dependency(tmp_path):
    """Continuation upload must not reference board-local runner state."""
    orchestrator = _locked_runtime_orchestrator(tmp_path)
    orchestrator._use_delivery_repo = True
    orchestrator.workspace._delivery_repos = {}

    result = {}
    orchestrator._upload_continuation_bundle(result)

    assert result == {}


def test_locked_runner_path_rejects_symlink_escape(tmp_path):
    """Build discovery cannot follow a runner-relative link into a peer."""
    runner = tmp_path / "agent-frontend"
    peer_dist = tmp_path / "agent-backend" / "app" / "dist"
    runner.mkdir()
    peer_dist.mkdir(parents=True)
    link = runner / "link"
    link.symlink_to(peer_dist.parent, target_is_directory=True)

    assert _realpath_within(str(runner), str(runner / "safe"))
    assert not _realpath_within(str(runner), str(link / "dist"))


def test_runtime_artifact_gate_is_unconditional_for_skip_acceptance():
    """Both normal and fix rounds validate before and after acceptance."""
    for method in (
        ContainerOrchestrator._execute_single_round,
        ContainerOrchestrator._execute_fix_round,
    ):
        source = inspect.getsource(method)
        assert source.count(
            "self._validate_locked_runtime_artifacts()"
        ) >= 2
        first_gate = source.index(
            "self._validate_locked_runtime_artifacts()"
        )
        skip_branch = source.index("if self.skip_acceptance:")
        assert first_gate < skip_branch


@pytest.mark.parametrize(
    "mutated_services",
    [
        {
            "services": {
                "frontend": {
                    "port": 3000,
                    "service_runners": ["frontend-agent"],
                },
            },
        },
        {
            "services": {
                "frontend": {
                    "port": 5173,
                    "service_runners": ["frontend-agent"],
                },
                "backend": {
                    "port": 8000,
                    "service_runners": ["backend-agent"],
                },
            },
        },
    ],
)
def test_locked_runtime_topology_rejects_services_json_mutation(
    tmp_path,
    mutated_services,
):
    """The on-disk topology must still match the consensus snapshot."""
    orchestrator = _locked_runtime_orchestrator(tmp_path)
    (tmp_path / "services.json").write_text(
        json.dumps(mutated_services),
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="topology changed"):
        orchestrator._validate_locked_runtime_topology([
            {"name": "frontend", "port": 5173},
        ])


@pytest.mark.parametrize(
    "manifest_services",
    [
        [],
        [{"name": "frontend", "port": 3000}],
        [
            {"name": "frontend", "port": 5173},
            {"name": "backend", "port": 8000},
        ],
    ],
)
def test_locked_runtime_topology_rejects_manifest_drift(
    tmp_path,
    manifest_services,
):
    """Startup manifests cannot remove, replace, or add locked services."""
    orchestrator = _locked_runtime_orchestrator(tmp_path)

    with pytest.raises(RuntimeError, match="Startup manifests"):
        orchestrator._validate_locked_runtime_topology(manifest_services)


@pytest.mark.parametrize("invalid_port", [0, -1, 5173.0, "5173", True])
def test_locked_runtime_artifacts_reject_invalid_port_types(
    tmp_path,
    invalid_port,
):
    """Manifest ports use the integer schema and must be positive."""
    orchestrator = _locked_runtime_orchestrator(tmp_path)
    (tmp_path / "startup_frontend-agent.json").write_text(
        json.dumps({
            "services": [{
                "name": "frontend",
                "port": invalid_port,
            }],
        }),
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="invalid service entry"):
        orchestrator._validate_locked_runtime_artifacts()


def test_locked_single_service_rejects_nested_repo_name_token():
    """A repo name at arbitrary depth does not establish the locked root."""
    services = {
        "services": {
            "frontend": {
                "framework": "code-frontend",
                "port": 5173,
                "service_runners": ["frontend-agent"],
            },
        },
    }
    plans = {
        **SINGLE_SERVICE_PLANS,
        "frontend-agent": _single_service_plan(
            ["other-project/frontend/App.tsx"],
        ),
    }

    issues = _fast_reject_check(
        plans,
        SINGLE_SERVICE_CONSENSUS,
        CONFIG_MAP,
        services=services,
        allow_locked_monorepo=True,
    )

    assert len(issues) == 1
    assert "现有 frontend 仓库" in issues[0]


def test_locked_single_service_rejects_neutral_nested_entrypoint():
    """A neutral directory name cannot hide a second Python runtime."""
    services = {
        "services": {
            "frontend": {
                "framework": "code-frontend",
                "port": 5173,
                "service_runners": ["frontend-agent"],
            },
        },
    }
    plans = {
        **SINGLE_SERVICE_PLANS,
        "frontend-agent": _single_service_plan(
            ["frontend/apps/worker/main.py"],
            deployment_effect="add_service",
        ),
    }

    issues = _fast_reject_check(
        plans,
        SINGLE_SERVICE_CONSENSUS,
        CONFIG_MAP,
        services=services,
        allow_locked_monorepo=True,
    )

    assert len(issues) == 1
    assert "禁止 add_service" in issues[0]


def test_locked_single_service_rejects_neutral_nested_manifest():
    """A nested package manifest is a second deployment boundary."""
    services = {
        "services": {
            "frontend": {
                "framework": "code-frontend",
                "port": 5173,
                "service_runners": ["frontend-agent"],
            },
        },
    }
    plans = {
        **SINGLE_SERVICE_PLANS,
        "frontend-agent": _single_service_plan(
            ["frontend/apps/worker/package.json"],
            deployment_effect="add_service",
        ),
    }

    issues = _fast_reject_check(
        plans,
        SINGLE_SERVICE_CONSENSUS,
        CONFIG_MAP,
        services=services,
        allow_locked_monorepo=True,
    )

    assert len(issues) == 1
    assert "禁止 add_service" in issues[0]


def test_locked_single_service_rejects_declared_nested_runtime_files():
    """A declared deployment addition is rejected regardless of filename."""
    services = {
        "services": {
            "frontend": {
                "framework": "code-frontend",
                "port": 5173,
                "service_runners": ["frontend-agent"],
            },
        },
    }
    for filepath in (
        "frontend/apps/worker/consumer.py",
        "frontend/apps/worker/index.js",
    ):
        plans = {
            **SINGLE_SERVICE_PLANS,
            "frontend-agent": _single_service_plan(
                [filepath],
                deployment_effect="add_service",
            ),
        }
        issues = _fast_reject_check(
            plans,
            SINGLE_SERVICE_CONSENSUS,
            CONFIG_MAP,
            services=services,
            allow_locked_monorepo=True,
        )
        assert len(issues) == 1
        assert "禁止 add_service" in issues[0]


def test_locked_single_service_allows_framework_source_directories():
    """Deployment declarations avoid framework-directory false positives."""
    services = {
        "services": {
            "frontend": {
                "framework": "code-frontend",
                "port": 5173,
                "service_runners": ["frontend-agent"],
            },
        },
    }
    for filepath in (
        "frontend/app/page.tsx",
        "frontend/pages/index.tsx",
        "frontend/components/Card.tsx",
        "frontend/lib/client.ts",
        "frontend/src/api/client.ts",
        "frontend/src/mobile/Menu.tsx",
    ):
        plans = {
            **SINGLE_SERVICE_PLANS,
            "frontend-agent": _single_service_plan([filepath]),
        }
        assert _fast_reject_check(
            plans,
            SINGLE_SERVICE_CONSENSUS,
            CONFIG_MAP,
            services=services,
            allow_locked_monorepo=True,
        ) == []


def test_locked_single_service_allows_observer_component():
    """Token matching must not read 'server' inside Observer.tsx."""
    services = {
        "services": {
            "frontend": {
                "framework": "code-frontend",
                "port": 5173,
                "service_runners": ["frontend-agent"],
            },
        },
    }
    plans = {
        **SINGLE_SERVICE_PLANS,
        "frontend-agent": _single_service_plan(
            ["frontend/src/Observer.tsx"],
        ),
    }

    assert _fast_reject_check(
        plans,
        SINGLE_SERVICE_CONSENSUS,
        CONFIG_MAP,
        services=services,
        allow_locked_monorepo=True,
    ) == []


def test_locked_single_service_rejects_absolute_path():
    """A leading slash cannot be normalized into a relative locked path."""
    services = {
        "services": {
            "frontend": {
                "framework": "code-frontend",
                "port": 5173,
                "service_runners": ["frontend-agent"],
            },
        },
    }
    plans = {
        **SINGLE_SERVICE_PLANS,
        "frontend-agent": _single_service_plan(
            ["/frontend/src/App.tsx"],
        ),
    }

    issues = _fast_reject_check(
        plans,
        SINGLE_SERVICE_CONSENSUS,
        CONFIG_MAP,
        services=services,
        allow_locked_monorepo=True,
    )

    assert len(issues) == 1
    assert "现有 frontend 仓库" in issues[0]


def test_locked_single_service_rejects_runtime_manifest_as_static_json():
    """A package manifest must not pass through the JSON data allowlist."""
    services = {
        "services": {
            "frontend": {
                "framework": "code-frontend",
                "port": 5173,
                "service_runners": ["frontend-agent"],
            },
        },
    }
    plans = {
        **SINGLE_SERVICE_PLANS,
        "backend-agent": _single_service_plan(
            ["frontend/apps/backend/package.json"],
        ),
    }

    issues = _fast_reject_check(
        plans,
        SINGLE_SERVICE_CONSENSUS,
        CONFIG_MAP,
        services=services,
        allow_locked_monorepo=True,
    )

    assert len(issues) == 1
    assert "新增独立部署代码" in issues[0]


def test_unlocked_single_service_cannot_bypass_repo_partitioning():
    """The exception is restricted to authoritative persisted topology."""
    services = {
        "services": {
            "frontend": {
                "framework": "code-frontend",
                "port": 5173,
                "service_runners": ["frontend-agent"],
            },
        },
    }

    issues = _fast_reject_check(
        PLANS,
        SINGLE_SERVICE_CONSENSUS,
        CONFIG_MAP,
        services=services,
    )

    assert len(issues) == 1
    assert "必须拆成 ≥2 个仓库" in issues[0]


def test_non_locked_caller_cannot_bypass_repo_count_with_services():
    """Only consensus-memory architecture locks may keep one repository."""
    services = {
        "services": {
            "frontend": {
                "port": 3000,
                "service_runners": ["frontend-agent"],
            },
            "backend": {
                "port": 3001,
                "service_runners": ["backend-agent"],
            },
        },
    }

    issues = _fast_reject_check(
        PLANS,
        CONSENSUS,
        CONFIG_MAP,
        services=services,
    )

    assert len(issues) == 1
    assert "必须拆成 ≥2 个仓库" in issues[0]


def test_monorepo_without_service_contract_still_rejected():
    """A bare one-repo plan must not bypass deployable isolation."""
    issues = _fast_reject_check(
        PLANS,
        CONSENSUS,
        CONFIG_MAP,
        services=None,
    )

    assert len(issues) == 1
    assert "必须拆成 ≥2 个仓库" in issues[0]


def test_monorepo_reusing_one_runner_for_two_services_still_rejected():
    """Frontend/backend services are not independent with one shared runner."""
    services = {
        "services": {
            "frontend": {
                "framework": "React + Vite",
                "port": 3000,
                "service_runners": ["frontend-agent"],
            },
            "backend": {
                "framework": "FastAPI",
                "port": 3001,
                "service_runners": ["frontend-agent"],
            },
        },
    }

    issues = _fast_reject_check(
        PLANS,
        CONSENSUS,
        CONFIG_MAP,
        services=services,
        allow_locked_monorepo=True,
    )

    assert len(issues) == 1
    assert "必须拆成 ≥2 个仓库" in issues[0]


def test_locked_monorepo_rejects_matching_service_without_runner():
    """Every deployable service must carry one valid service runner."""
    services = {
        "services": {
            "frontend": {
                "framework": "React + Vite",
                "port": 3000,
            },
            "backend": {
                "framework": "FastAPI",
                "port": 3001,
                "service_runners": ["backend-agent"],
            },
        },
    }

    issues = _fast_reject_check(
        PLANS,
        CONSENSUS,
        CONFIG_MAP,
        services=services,
        allow_locked_monorepo=True,
    )

    assert len(issues) == 1
    assert "必须拆成 ≥2 个仓库" in issues[0]


def test_locked_monorepo_rejects_duplicate_deployable_category():
    """A second frontend service must not be hidden by setdefault."""
    config_map = {
        **CONFIG_MAP,
        "admin-agent": {"template": "code-frontend", "role": "admin"},
    }
    services = {
        "services": {
            "frontend": {
                "port": 3000,
                "service_runners": ["frontend-agent"],
            },
            "admin": {
                "port": 3002,
                "service_runners": ["admin-agent"],
            },
            "backend": {
                "port": 3001,
                "service_runners": ["backend-agent"],
            },
        },
    }

    issues = _fast_reject_check(
        PLANS,
        CONSENSUS,
        config_map,
        services=services,
        allow_locked_monorepo=True,
    )

    assert len(issues) == 1
    assert "必须拆成 ≥2 个仓库" in issues[0]


def test_runner_template_is_primary_service_category_evidence():
    """Neutral service names are classified from their current runners."""
    services = {
        "services": {
            "application-a": {
                "framework": "custom-runtime",
                "port": 3000,
                "service_runners": ["frontend-agent"],
            },
            "application-b": {
                "framework": "custom-runtime",
                "port": 3001,
                "service_runners": ["backend-agent"],
            },
        },
    }

    assert _fast_reject_check(
        PLANS,
        CONSENSUS,
        CONFIG_MAP,
        services=services,
        allow_locked_monorepo=True,
    ) == []
