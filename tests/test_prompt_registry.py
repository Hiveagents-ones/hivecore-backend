# -*- coding: utf-8 -*-
"""Tests for the prompt version registry."""
import json
import threading

import pytest

from agentscope.ones._prompt_registry import (
    PromptRegistry,
    PromptVersion,
    get_prompt_registry,
)


class TestPromptVersion:
    """Tests for the PromptVersion dataclass."""

    def test_defaults(self) -> None:
        pv = PromptVersion(template="hello {name}", version=1)
        assert pv.source == "default"
        assert pv.score is None
        assert pv.metadata == {}
        assert pv.created_at > 0

    def test_custom_fields(self) -> None:
        pv = PromptVersion(
            template="v2",
            version=2,
            source="apo",
            score=0.95,
            metadata={"run_id": "abc"},
        )
        assert pv.source == "apo"
        assert pv.score == 0.95
        assert pv.metadata["run_id"] == "abc"


class TestPromptRegistry:
    """Tests for the PromptRegistry class."""

    def test_register_and_get(self) -> None:
        registry = PromptRegistry()
        registry.register("test.prompt", "Hello {name}")
        assert registry.get("test.prompt") == "Hello {name}"

    def test_get_nonexistent_returns_default(self) -> None:
        registry = PromptRegistry()
        assert registry.get("missing") is None
        assert registry.get("missing", "fallback") == "fallback"

    def test_register_returns_prompt_version(self) -> None:
        registry = PromptRegistry()
        pv = registry.register("p", "tmpl", source="manual", score=0.8)
        assert isinstance(pv, PromptVersion)
        assert pv.version == 1
        assert pv.source == "manual"
        assert pv.score == 0.8

    def test_multiple_versions(self) -> None:
        registry = PromptRegistry()
        registry.register("p", "v1", source="default")
        registry.register("p", "v2", source="apo")
        # Active should be the latest
        assert registry.get("p") == "v2"

    def test_set_active_switches_version(self) -> None:
        registry = PromptRegistry()
        registry.register("p", "v1")
        registry.register("p", "v2")
        registry.register("p", "v3")
        # Switch to version 1
        registry.set_active("p", 1)
        assert registry.get("p") == "v1"
        # Switch to version 2
        registry.set_active("p", 2)
        assert registry.get("p") == "v2"

    def test_set_active_invalid_name(self) -> None:
        registry = PromptRegistry()
        with pytest.raises(KeyError):
            registry.set_active("nonexistent", 1)

    def test_set_active_invalid_version(self) -> None:
        registry = PromptRegistry()
        registry.register("p", "v1")
        with pytest.raises(IndexError):
            registry.set_active("p", 0)
        with pytest.raises(IndexError):
            registry.set_active("p", 2)

    def test_history(self) -> None:
        registry = PromptRegistry()
        registry.register("p", "v1", source="default")
        registry.register("p", "v2", source="apo", score=0.9)
        history = registry.history("p")
        assert len(history) == 2
        assert history[0].template == "v1"
        assert history[1].template == "v2"
        assert history[1].score == 0.9

    def test_history_empty(self) -> None:
        registry = PromptRegistry()
        assert registry.history("missing") == []

    def test_names(self) -> None:
        registry = PromptRegistry()
        registry.register("b.prompt", "b")
        registry.register("a.prompt", "a")
        assert registry.names() == ["a.prompt", "b.prompt"]

    def test_get_version(self) -> None:
        registry = PromptRegistry()
        registry.register("p", "v1")
        pv = registry.get_version("p")
        assert pv is not None
        assert pv.template == "v1"
        assert pv.version == 1

    def test_get_version_nonexistent(self) -> None:
        registry = PromptRegistry()
        assert registry.get_version("missing") is None


class TestPersistence:
    """Tests for save/load functionality."""

    def test_save_and_load(self, tmp_path) -> None:
        registry = PromptRegistry()
        registry.register("a", "template_a", source="default")
        registry.register("a", "template_a_v2", source="apo", score=0.9)
        registry.register("b", "template_b")

        path = tmp_path / "prompts.json"
        registry.save(path)

        # Verify JSON is valid
        data = json.loads(path.read_text())
        assert "a" in data
        assert "b" in data
        assert len(data["a"]["versions"]) == 2

        # Load into new registry
        registry2 = PromptRegistry()
        registry2.load(path)
        assert registry2.get("a") == "template_a_v2"
        assert registry2.get("b") == "template_b"
        assert len(registry2.history("a")) == 2

    def test_save_creates_parent_dirs(self, tmp_path) -> None:
        registry = PromptRegistry()
        registry.register("p", "t")
        path = tmp_path / "sub" / "dir" / "prompts.json"
        registry.save(path)
        assert path.exists()

    def test_load_nonexistent_raises(self, tmp_path) -> None:
        registry = PromptRegistry()
        with pytest.raises(FileNotFoundError):
            registry.load(tmp_path / "nonexistent.json")

    def test_load_replaces_existing(self, tmp_path) -> None:
        r1 = PromptRegistry()
        r1.register("old", "old_template")

        r2 = PromptRegistry()
        r2.register("new", "new_template")
        path = tmp_path / "r2.json"
        r2.save(path)

        r1.load(path)
        assert r1.get("old") is None
        assert r1.get("new") == "new_template"


class TestThreadSafety:
    """Tests for concurrent access."""

    def test_concurrent_register(self) -> None:
        registry = PromptRegistry()
        errors: list[Exception] = []

        def register_many(prefix: str) -> None:
            try:
                for i in range(50):
                    registry.register(f"{prefix}.{i}", f"template_{prefix}_{i}")
            except Exception as exc:
                errors.append(exc)

        threads = [
            threading.Thread(target=register_many, args=(f"t{t}",))
            for t in range(4)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors
        # Each thread registered 50 prompts
        assert len(registry.names()) == 200


class TestGlobalSingleton:
    """Tests for get_prompt_registry."""

    def test_returns_same_instance(self) -> None:
        r1 = get_prompt_registry()
        r2 = get_prompt_registry()
        assert r1 is r2

    def test_has_default_prompts(self) -> None:
        r = get_prompt_registry()
        names = r.names()
        assert "acceptance.validation_strategy" in names
        assert "acceptance.result_analysis" in names
        assert "requirement.analysis" in names
