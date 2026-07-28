from orchestration.container_orchestrator import (
    _build_verify_delivery_description,
    _rebind_consensus_runtime_owners,
    _verify_delivery_repos_by_agent,
)


def test_shared_repo_only_assigns_verify_to_scaffold_agent():
    project_spec = {
        "repos": [
            {
                "name": "backend",
                "agents": ["backend-a"],
                "scaffold_agent": "backend-a",
            },
            {
                "name": "frontend",
                "agents": ["frontend-a", "ui-a"],
                "scaffold_agent": "frontend-a",
            },
        ],
    }
    config_map = {
        "backend-a": {"template": "code-backend"},
        "frontend-a": {"template": "code-frontend"},
        "ui-a": {"template": "design"},
    }

    assert _verify_delivery_repos_by_agent(
        project_spec,
        config_map,
    ) == {
        "backend-a": ["backend"],
        "frontend-a": ["frontend"],
    }


def test_verify_prompt_is_repo_scoped_and_uses_service_manager():
    prompt = _build_verify_delivery_description(
        ["frontend"], "frontend-a",
    )

    assert "你是以下仓库的唯一交付验证者：frontend" in prompt
    assert "禁止创建、修改或启动其他仓库" in prompt
    assert "svc-start" in prompt
    assert "startup_frontend-a.json" in prompt
    assert "禁止写 `startup_manifest.json`" in prompt
    assert "runner 工作区" in prompt
    assert "/workspace" in prompt
    assert "绝对路径" in prompt
    assert "fuser -k" not in prompt
    assert "nohup" not in prompt


def test_missing_repo_spec_falls_back_to_code_agents_only():
    config_map = {
        "frontend-a": {"template": "code-frontend"},
        "ui-a": {"template": "design"},
    }

    assert _verify_delivery_repos_by_agent({}, config_map) == {
        "frontend-a": ["main"],
    }


def test_missing_repo_spec_selects_exactly_one_code_verifier():
    config_map = {
        "backend-a": {"template": "code-backend"},
        "frontend-a": {"template": "code-frontend"},
        "ui-a": {"template": "design"},
    }

    assert _verify_delivery_repos_by_agent({}, config_map) == {
        "backend-a": ["main"],
    }


def test_memory_architecture_rebinds_all_runtime_agent_ids():
    memory_spec = {
        "repos": [{
            "name": "frontend",
            "framework": "react-vite",
            "port": 3000,
            "agents": ["old-frontend", "old-ui"],
            "scaffold_agent": "old-frontend",
        }],
    }
    memory_services = {
        "services": {
            "frontend": {
                "port": 3000,
                "framework": "react-vite",
                "agents": ["old-frontend", "old-ui"],
            },
        },
    }
    config_map = {
        "new-frontend": {
            "agent_id": "new-frontend",
            "template": "code-frontend",
        },
        "new-ui": {"agent_id": "new-ui", "template": "design"},
    }

    spec, services = _rebind_consensus_runtime_owners(
        memory_spec,
        memory_services,
        config_map,
    )

    repo = spec["repos"][0]
    service = services["services"]["frontend"]
    assert repo["framework"] == "react-vite"
    assert repo["port"] == 3000
    assert repo["agents"] == ["new-frontend", "new-ui"]
    assert repo["scaffold_agent"] == "new-frontend"
    assert service["agents"] == ["new-frontend", "new-ui"]
    assert service["initializer_agent"] == "new-frontend"
    assert service["service_runners"] == ["new-frontend"]


def test_monorepo_memory_rebinds_each_service_to_current_runner():
    memory_spec = {
        "repos": [{
            "name": "main",
            "framework": "React + Vite",
            "port": 3000,
        }],
    }
    memory_services = {
        "services": {
            "frontend": {"port": 3000, "framework": "React + Vite"},
            "backend": {"port": 3001, "framework": "FastAPI"},
        },
    }
    config_map = {
        "new-frontend": {"template": "code-frontend"},
        "new-backend": {"template": "code-backend"},
        "new-ui": {"template": "design"},
    }

    spec, services = _rebind_consensus_runtime_owners(
        memory_spec,
        memory_services,
        config_map,
    )

    assert spec["repos"][0]["agents"] == [
        "new-backend",
        "new-frontend",
        "new-ui",
    ]
    assert services["services"]["frontend"]["agents"] == [
        "new-frontend",
        "new-ui",
    ]
    assert services["services"]["frontend"]["service_runners"] == [
        "new-frontend",
    ]
    assert services["services"]["backend"]["agents"] == [
        "new-backend",
    ]
    assert services["services"]["backend"]["service_runners"] == [
        "new-backend",
    ]
