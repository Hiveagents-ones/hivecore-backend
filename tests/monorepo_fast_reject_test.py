"""R4.5a regression tests for locked monorepo service ownership."""

from orchestration.container_orchestrator import _fast_reject_check


PLANS = {
    "frontend-agent": {
        "subtasks": [{"files": ["main/apps/frontend/src/App.tsx"]}],
    },
    "backend-agent": {
        "subtasks": [{"files": ["main/apps/backend/app.py"]}],
    },
}

CONSENSUS = {
    "repos": [{
        "name": "main",
        "agents": ["frontend-agent", "backend-agent"],
    }],
}

CONFIG_MAP = {
    "frontend-agent": {"template": "code-frontend", "role": "frontend"},
    "backend-agent": {"template": "code-backend", "role": "backend"},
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
