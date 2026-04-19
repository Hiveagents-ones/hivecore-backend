# -*- coding: utf-8 -*-
"""v103 #6: sanitize Java repo names so mvn compile doesn't blow up."""


def test_ascii_slug_pure_ascii_unchanged():
    from orchestration.container_orchestrator import _ascii_slug
    assert _ascii_slug("loan-app-backend") == "loan-app-backend"
    assert _ascii_slug("backend_v2") == "backend_v2"


def test_ascii_slug_replaces_space_with_underscore():
    from orchestration.container_orchestrator import _ascii_slug
    assert _ascii_slug("loan app backend") == "loan_app_backend"


def test_ascii_slug_replaces_chinese_with_short_hash():
    from orchestration.container_orchestrator import _ascii_slug
    out = _ascii_slug("loan 超市")
    assert out.isascii(), f"{out!r} must be ASCII-only"
    assert " " not in out
    assert out.startswith("loan_"), f"{out!r} should keep ASCII prefix"
    assert all(
        c.isalnum() or c in "_-" for c in out
    ), f"{out!r} contains non-identifier chars"


def test_ascii_slug_different_chinese_produce_different_slugs():
    """Collision safety: '超市' and '商店' must not slugify identically."""
    from orchestration.container_orchestrator import _ascii_slug
    a = _ascii_slug("loan 超市")
    b = _ascii_slug("loan 商店")
    assert a != b


def test_ascii_slug_empty_returns_fallback():
    from orchestration.container_orchestrator import _ascii_slug
    out = _ascii_slug("")
    assert out == "svc" or out == "_"
    assert out.isascii()


def test_consensus_auto_partition_slugs_java_repo_names():
    """
    Java repo framework → name gets slugified.  Non-Java repo → unchanged.
    """
    from orchestration.container_orchestrator import (
        _sanitize_repos_for_java,
    )
    repos = [
        {"name": "loan 超市-backend", "framework": "SpringBoot",
         "port": 8000, "agents": ["agent-2"]},
        {"name": "loan 超市-frontend", "framework": "Vite",
         "port": 3000, "agents": ["agent-1"]},
    ]
    sanitized = _sanitize_repos_for_java(repos)
    assert sanitized[0]["name"].isascii()
    assert "超市" not in sanitized[0]["name"]
    # Frontend (Vite) → untouched (not Java)
    assert sanitized[1]["name"] == "loan 超市-frontend"


def test_sanitize_does_not_mutate_input():
    from orchestration.container_orchestrator import (
        _sanitize_repos_for_java,
    )
    repos = [
        {"name": "loan 超市-backend", "framework": "Java",
         "port": 8000, "agents": []},
    ]
    original_name = repos[0]["name"]
    _sanitize_repos_for_java(repos)
    assert repos[0]["name"] == original_name, (
        "input list should not be mutated"
    )


def test_sanitize_recognizes_lowercase_framework_variants():
    from orchestration.container_orchestrator import (
        _sanitize_repos_for_java,
    )
    for fw in ["java", "Java", "SPRING", "kotlin", "maven", "Gradle"]:
        repos = [{"name": "x 超市", "framework": fw, "port": 1, "agents": []}]
        out = _sanitize_repos_for_java(repos)
        assert out[0]["name"].isascii(), (
            f"framework={fw} not recognized as Java-like"
        )
